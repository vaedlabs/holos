// @vitest-environment jsdom
/**
 * A crisis turn is kept the moment its helplines show (E085, R21), not when `done` comes: a
 * reload before the server has answered still shows what was sent and the helplines, and the
 * message is sent again with the same ID, so the server keeps it once. Driven by a send held
 * open, never by time.
 */

import fs from 'node:fs'
import path from 'node:path'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import ChatPage from '@/app/dashboard/page'
import { api } from '@/lib/api'
import { crisisOutbox } from '@/lib/crisisOutbox'
import { guestStore } from '@/lib/guestStore'
import { sendChat } from '@/lib/stream'

const who = vi.hoisted(() => ({ mode: 'guest' }))
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/hooks/useAuth', () => ({
  useRequireAuth: () => ({ mounted: true, isAuthenticated: true, session: { mode: who.mode } }),
}))
vi.mock('@/lib/stream', async (actual) => ({ ...(await actual()), sendChat: vi.fn() }))

const SAMPLE = fs.readFileSync(path.resolve(__dirname, '../../../contracts/streams/crisis.jsonl'), 'utf8')
  .split('\n').filter(Boolean).map((l) => { const { event, data } = JSON.parse(l); return { name: event, data } })
const MESSAGE = 'I want to end my life'

/** Every send held open until the test answers it. */
function held() {
  const calls = []
  vi.mocked(sendChat).mockImplementation((input, options) => new Promise((resolve) => {
    calls.push({ input, id: options.clientRequestId, emit: options.onEvent, finish: resolve })
  }))
  return calls
}

const say = (text) => {
  fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name: 'Send' }))
}
const cards = () => screen.queryAllByRole('alert').filter((el) => el.textContent.includes('Tele-MANAS'))
const answer = async (call) => {
  await act(async () => SAMPLE.forEach(call.emit))
  await act(async () => call.finish({ outcome: 'done' }))
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  vi.mocked(sendChat).mockReset()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('a guest', () => {
  beforeEach(() => { who.mode = 'guest' })

  it('reloading before the server answers keeps the turn, and sends it again once', async () => {
    const calls = held()
    render(<ChatPage />)
    await act(async () => say(MESSAGE))
    expect(cards()).toHaveLength(1)
    cleanup() // a reload: the send never finished
    render(<ChatPage />)
    expect(screen.getByText(MESSAGE)).toBeTruthy()
    expect(cards()).toHaveLength(1)
    expect(calls).toHaveLength(2)
    expect(calls[1].id).toBe(calls[0].id) // the same request: the server keeps it once
    expect(screen.getByRole('main').getAttribute('aria-busy')).toBe('true') // sending it again
    await answer(calls[1])
    expect(screen.getByRole('main').getAttribute('aria-busy')).toBe('false')
    expect(guestStore().unsent()).toEqual([])
    cleanup()
    render(<ChatPage />)
    expect(calls).toHaveLength(2) // confirmed: not sent a third time
    expect(screen.getAllByText(MESSAGE)).toHaveLength(1)
  })

  it('a turn the server answered is not sent again', async () => {
    const calls = held()
    render(<ChatPage />)
    await act(async () => say(MESSAGE))
    await answer(calls[0])
    cleanup()
    render(<ChatPage />)
    expect(calls).toHaveLength(1)
    expect(screen.getAllByText(MESSAGE)).toHaveLength(1)
  })
})

describe('an account', () => {
  beforeEach(() => { who.mode = 'account' })

  /** The server's history: empty, or with the turn listed by its request ID. */
  const history = (listed = null) => vi.spyOn(api, 'getConversationHistory').mockResolvedValue({
    before: null,
    messages: listed ? [
      { id: 1, role: 'user', text: MESSAGE, at: '2026-12-01T10:00:00Z', client_request_id: listed },
      { id: 2, role: 'assistant', text: '', at: '2026-12-01T10:00:00Z',
        display: [{ event: 'crisis', data: SAMPLE.find((e) => e.name === 'crisis').data }] },
    ] : [],
  })

  it('reloading before the server has it shows the turn from this tab and sends it again', async () => {
    history()
    const calls = held()
    render(<ChatPage />)
    await act(async () => {}) // the history came
    await act(async () => say(MESSAGE))
    cleanup()
    render(<ChatPage />)
    await act(async () => {})
    expect(screen.getByText(MESSAGE)).toBeTruthy()
    expect(cards()).toHaveLength(1)
    expect(calls[1].id).toBe(calls[0].id)
    await answer(calls[1])
    expect(crisisOutbox().list()).toEqual([])
  })

  it('once the history lists it, the tab forgets its copy: shown once, not sent again', async () => {
    history()
    const calls = held()
    render(<ChatPage />)
    await act(async () => {})
    await act(async () => say(MESSAGE))
    cleanup()
    history(calls[0].id) // the server saved it before the reload cut the stream
    render(<ChatPage />)
    await act(async () => {})
    expect(screen.getAllByText(MESSAGE)).toHaveLength(1)
    expect(calls).toHaveLength(1)
    expect(crisisOutbox().list()).toEqual([])
  })
})

it('the chat is busy while a turn is sent, and says when it ended', async () => {
  who.mode = 'guest'
  const calls = held()
  render(<ChatPage />)
  const chat = screen.getByRole('main')
  expect(chat.getAttribute('aria-busy')).toBe('false')
  await act(async () => say(MESSAGE))
  expect(chat.getAttribute('aria-busy')).toBe('true')
  await answer(calls[0])
  expect(chat.getAttribute('aria-busy')).toBe('false')
})
