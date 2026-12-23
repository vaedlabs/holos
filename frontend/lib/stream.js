// @ts-check
/**
 * The chat stream (Plan C.5, P5.1): one request's events, in order, through dropped
 * connections (Part E #34).
 *
 *   const result = await sendChat({ message, timezone }, { image, onEvent, onStatus })
 *   // {outcome: 'done' | 'error' | 'refused', code, message, keepMessage, clientRequestId}
 *   if (result.keepMessage) await sendChat(sameInput, handlers)  // Retry: a new request ID
 *   await sendChat(sameInput, { ...handlers, clientRequestId })   // after `interrupted`
 *
 * `onEvent({name, data})` gets each event once, by `seq`. `onStatus('reconnecting')`
 * when the stream goes quiet (no headers, event or ping for 20 s) or the network drops,
 * then `onStatus('live')` once it is back. A reconnect asks for the events after the last
 * `seq`, at once (R24: no wait of our own guesses when the server is back). It goes on
 * while each brings something new; a refused one, or one that brought nothing, makes the
 * answer `interrupted`, and the person's tap tries again (`retryId`). While the browser is
 * offline nothing is tried: the browser's `online` event sends the next reconnect, which
 * then counts as new (R24, owner 24 Dec 2026). A reconnect that
 * finds no request (404) means a crisis stream, which the server doesn't save: the
 * message is sent again, and the helplines come at once (Part E #59, F10).
 *
 * The message stays in the box after anything but a finished answer (`keepMessage`), so
 * Retry sends it again with a new request ID (Part E #58: `connection`). After
 * `interrupted` the server may have finished the answer, saved entries included, so
 * Retry sends the same request ID first: the server attaches it to that request instead
 * of answering, and logging, again (Part E #67). `duplicate_request` or `expired` means
 * it has no answer to give: then a new ID. Every Retry also names the first request
 * (`retry_of`, R23): if its turn was saved after all, the answer is `saved`, and the chat
 * shows that turn from the history.
 */

import { API_URL, csrfToken, errorOf, forgetSession } from './api'

export const CONTRACT_VERSION = 1 // checked against contracts/ by the tests
export const SILENCE_MS = 20_000 // clock: browser_silence
export const INTERRUPTED = 'Your answer was interrupted. Tap to try again.'
// A request the server can't attach to again: Retry sends it as new
export const NOT_ATTACHED = new Set(['duplicate_request', 'expired'])
const TERMINAL = new Set(['done', 'error'])

/**
 * @typedef {import('../types/app').ChatEvent} ChatEvent
 * @typedef {Extract<ChatEvent, { name: 'done' | 'error' }>} Terminal
 * @typedef {(fn: () => void) => () => void} Listen
 * @typedef {{ onOffline: Listen, onOnline: Listen, offline: () => boolean }} Network
 * @typedef {{ retryAfter?: number | null, keepMessage: boolean, clientRequestId: string }} ResultBase
 * @typedef {ResultBase & ({ outcome: 'done', code?: undefined, message?: undefined,
 *   done: Extract<ChatEvent, { name: 'done' }>['data'] }
 *   | { outcome: 'error' | 'refused', code: string, message: string, done?: undefined })} ChatResult
 */

/** Server-sent events as they arrive in chunks: `{name, data}`, or `{ping: true}`. */
export class EventParser {
  constructor() {
    this.buffer = ''
    /** @type {string | null} */
    this.name = null
    /** @type {string[]} */
    this.data = []
  }

  /**
   * @param {string} text
   * @returns {Array<ChatEvent | { ping: true }>}
   */
  push(text) {
    this.buffer += text
    const lines = this.buffer.split('\n')
    this.buffer = lines.pop() ?? ''
    /** @type {Array<ChatEvent | { ping: true }>} */
    const out = []
    for (const line of lines) {
      if (line === '') {
        if (this.data.length) {
          try {
            // As the contract says it is; `handle` skips what has no `seq`
            out.push(/** @type {ChatEvent} */ ({ name: this.name || 'message',
                                                data: JSON.parse(this.data.join('\n')) }))
          } catch {
            // not an event of the contract: skipped
          }
        }
        this.name = null
        this.data = []
      } else if (line.startsWith(':')) {
        out.push({ ping: true })
      } else if (line.startsWith('event:')) {
        this.name = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        this.data.push(line.slice(5).replace(/^ /, ''))
      }
      // `id:` repeats data.seq, which is what reconnects use
    }
    return out
  }
}

/**
 * @param {Record<string, unknown>} input the payload's fields (C.7) but the envelope
 * @param {{ image?: Blob | null, onEvent?: (event: ChatEvent) => void,
 *   onStatus?: (status: 'reconnecting' | 'live') => void, fetchImpl?: typeof fetch,
 *   silenceMs?: number, network?: Network, resent?: boolean,
 *   clientRequestId?: string }} [options]
 * @returns {Promise<ChatResult>}
 */
export async function sendChat(input, {
  image = null, onEvent = () => {}, onStatus = () => {}, fetchImpl = fetch,
  silenceMs = SILENCE_MS, network = browserNetwork(), resent = false,
  clientRequestId = crypto.randomUUID(),
} = {}) {
  const payload = { contract_version: CONTRACT_VERSION, ...input,
                    client_request_id: clientRequestId }
  let lastSeq = -1
  /** @type {Terminal | null} */
  let terminal = null
  /** @type {AbortController | null} */
  let current = null // the AbortController of the open connection
  const handlers = { image, onEvent, onStatus, fetchImpl, silenceMs, network }

  /** @param {ChatEvent} event */
  const handle = (event) => {
    const seq = event.data?.seq
    if (typeof seq !== 'number' || seq <= lastSeq) return
    lastSeq = seq
    onEvent(event)
    if (TERMINAL.has(event.name)) terminal = /** @type {Terminal} */ (event)
  }

  /** @param {Response} response */
  const read = async (response) => {
    if (!response.body) return
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    const parser = new EventParser()
    /** @type {ReturnType<typeof setTimeout> | undefined} */
    let timer
    const quiet = () => {
      clearTimeout(timer)
      timer = setTimeout(() => current?.abort(), silenceMs)  // clock: browser_silence
    }
    quiet()
    try {
      while (!terminal) {  // ends: a terminal event, the stream's close or browser_silence's abort
        const { done, value } = await reader.read()
        if (done) break
        quiet()
        for (const item of parser.push(decoder.decode(value, { stream: true }))) {
          if (!('ping' in item)) handle(item)
        }
      }
    } catch {
      // quiet for too long, or the connection dropped: reconnect
    } finally {
      clearTimeout(timer)
      reader.cancel().catch(() => {})
    }
  }

  /**
   * The silence limit covers the wait for the headers too (E097 #2): a server that never
   * answers is a quiet stream.
   * @param {string} url @param {RequestInit} [init]
   */
  const connect = async (url, init = {}) => {
    const controller = current = new AbortController()
    const timer = setTimeout(() => controller.abort(), silenceMs) // clock: browser_silence
    try {
      return await fetchImpl(url, { ...init, credentials: 'include', signal: controller.signal })
    } finally {
      clearTimeout(timer)
    }
  }
  const stopListening = network.onOffline(() => current?.abort())
  /** Waits for the `online` event while the browser is offline; true if it waited. */
  const backOnline = async () => {
    if (!network.offline()) return false
    onStatus('reconnecting')
    await new Promise((resolve) => {
      const stop = network.onOnline(() => { stop(); resolve(undefined) })
    })
    return true
  }

  try {
    // The request (C.5): its HTTP refusals come before any event
    let response = null
    for (let attempt = 0; attempt < 2 && response === null; attempt++) {
      try {
        const sent = await connect(`${API_URL}/agents/chat/stream`, {
          method: 'POST',
          headers: { 'X-CSRF-Token': (await csrfToken(fetchImpl)) || '',
                     'X-Contract-Version': String(CONTRACT_VERSION) },
          body: chatForm(payload, image),
        })
        if (sent.ok) {
          response = sent
          break
        }
        const error = await errorOf(sent)
        if (error.code === 'bad_csrf' && attempt === 0) {
          forgetSession() // a new tab or a new session: fetch the token and try once more
          continue
        }
        if (error.status === 401) forgetSession()
        return { outcome: 'refused', code: error.code, message: error.message,
                 retryAfter: error.retryAfter, keepMessage: true, clientRequestId }
      } catch {
        break // no answer at all: it may have started, so reconnect below
      }
    }
    if (response !== null) await read(response)

    // Reconnects (Part E #34): the same request, from the last event seen, at once. Each
    // must bring something new, so the loop ends on a count, not a time (R24); being back
    // online is new too
    let before = null
    // ends: a terminal event, or a reconnect online that brought nothing
    while (!terminal) {
      if (!(await backOnline()) && before === lastSeq) break
      before = lastSeq
      onStatus('reconnecting')
      let again
      try {
        again = await connect(
          `${API_URL}/agents/chat/stream/${clientRequestId}?after=${lastSeq}`)
      } catch {
        if (network.offline()) { // the network went: wait for it, not a count
          before = null
          continue
        }
        break
      }
      if (again.status === 404 && !resent) { // a crisis stream: never saved
        stopListening()
        return sendChat(input, { ...handlers, resent: true })
      }
      if (again.status === 410) {
        const error = await errorOf(again)
        return { outcome: 'error', code: error.code, message: error.message,
                 keepMessage: true, clientRequestId }
      }
      if (!again.ok) break
      onStatus('live')
      await read(again)
    }
  } finally {
    stopListening()
  }

  // Set inside `handle`, which the checker can't follow from here
  const end = /** @type {Terminal | null} */ (terminal)
  if (!end) {
    return { outcome: 'error', code: 'interrupted', message: INTERRUPTED, keepMessage: true,
             clientRequestId }
  }
  if (end.name === 'done') {
    return { outcome: 'done', keepMessage: false, clientRequestId, done: end.data }
  }
  return { outcome: 'error', code: end.data.code, message: end.data.message,
           retryAfter: end.data.retry_after ?? null, keepMessage: true, clientRequestId }
}

/**
 * The request ID Retry sends after a failed answer (Part E #67): after `interrupted`, the
 * same ID once, so the server's answer comes back if it finished; null for a new one.
 * The same ID interrupted again means the server's request ended there (its worker
 * stopped), and replaying it would show the same interruption at every tap.
 */
/**
 * @param {ChatResult} result
 * @param {{ requestId?: string | null } | null} [again]
 * @returns {string | null}
 */
export function retryId(result, again = null) {
  if (result.code !== 'interrupted' || again?.requestId) return null
  return result.clientRequestId
}

/**
 * The request body (C.7): the payload part, and the photo as one upload.
 * @param {Record<string, unknown>} payload
 * @param {Blob | null} image
 */
function chatForm(payload, image) {
  const form = new FormData()
  form.append('payload', JSON.stringify(payload))
  if (image) form.append('image', image, 'photo.jpg')
  return form
}

/**
 * The browser's network events; none outside a browser (tests pass their own).
 * @returns {Network}
 */
function browserNetwork() {
  /** @param {string} name @returns {Listen} */
  const listen = (name) => (fn) => {
    if (typeof window === 'undefined') return () => {}
    window.addEventListener(name, fn)
    return () => window.removeEventListener(name, fn)
  }
  return { onOffline: listen('offline'), onOnline: listen('online'),
           offline: () => typeof navigator !== 'undefined' && navigator.onLine === false }
}
