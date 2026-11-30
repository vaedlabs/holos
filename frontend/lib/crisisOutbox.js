// @ts-check
/**
 * An account's crisis messages, kept in this tab from the moment their helplines show until
 * the server confirms it has them (E085, R21): `done` for the request, or the history
 * listing its client_request_id. A reload before then still shows what was sent and the
 * helplines, and sends it again with the same ID, so the server keeps it once.
 *
 *   const box = crisisOutbox()            // sessionStorage: this tab, this sign-in
 *   box.add({ id, message, ts })          // as the helplines show
 *   box.remove(id)                        // confirmed
 *   box.list()                            // after a reload: still unconfirmed
 *   forgetCrisisOutbox()                  // sign-in and sign-out: never another account's
 */

const KEY = 'holos.crisis-outbox'

/**
 * @typedef {{ id: string, message: string, ts: string }} Kept
 * @typedef {{ getItem(key: string): string | null, setItem(key: string, value: string): void,
 *   removeItem(key: string): void }} Storage
 */

/** @param {Storage} [storage] */
export function crisisOutbox(storage = globalThis.sessionStorage) {
  /** @returns {Kept[]} */
  const list = () => {
    try {
      const kept = JSON.parse(storage.getItem(KEY) ?? '[]')
      return Array.isArray(kept) ? kept : []
    } catch {
      return [] // unreadable or blocked: the page works without it
    }
  }
  /** @param {Kept[]} kept */
  const write = (kept) => {
    try {
      if (kept.length) storage.setItem(KEY, JSON.stringify(kept))
      else storage.removeItem(KEY)
    } catch {
      // full or blocked: the helplines are on the page anyway
    }
  }
  return {
    list,
    /** @param {Kept} kept */
    add: (kept) => write([...list().filter((k) => k.id !== kept.id), kept]),
    /** @param {string} id */
    remove: (id) => write(list().filter((k) => k.id !== id)),
  }
}

/** @param {Storage} [storage] */
export function forgetCrisisOutbox(storage = globalThis.sessionStorage) {
  try {
    storage.removeItem(KEY)
  } catch {
    // nothing kept
  }
}
