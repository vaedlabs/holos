/**
 * An account's crisis messages kept in this tab until the server confirms them (R21):
 * added, removed by ID, forgotten at sign-in and sign-out, and never a failure when the
 * browser blocks storage.
 */

import { describe, expect, it } from 'vitest'

import { crisisOutbox, forgetCrisisOutbox } from '@/lib/crisisOutbox'

function memoryStorage() {
  const items = new Map()
  return { getItem: (k) => items.get(k) ?? null, setItem: (k, v) => items.set(k, v),
           removeItem: (k) => items.delete(k), items }
}
const blocked = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') },
                  removeItem() { throw new Error('blocked') } }

describe('the crisis outbox', () => {
  it('keeps each message once by its ID, and lets it go when confirmed', () => {
    const storage = memoryStorage()
    const box = crisisOutbox(storage)
    box.add({ id: 'a', message: 'one', ts: 't1' })
    box.add({ id: 'a', message: 'one', ts: 't1' })
    box.add({ id: 'b', message: 'two', ts: 't2' })
    expect(crisisOutbox(storage).list().map((k) => k.id)).toEqual(['a', 'b'])
    box.remove('a')
    box.remove('b')
    expect(box.list()).toEqual([])
    expect(storage.items.size).toBe(0) // nothing left behind
  })

  it('is forgotten, so another sign-in never sees it', () => {
    const storage = memoryStorage()
    crisisOutbox(storage).add({ id: 'a', message: 'one', ts: 't1' })
    forgetCrisisOutbox(storage)
    expect(crisisOutbox(storage).list()).toEqual([])
  })

  it('works without storage', () => {
    const box = crisisOutbox(blocked)
    expect(() => box.add({ id: 'a', message: 'one', ts: 't1' })).not.toThrow()
    expect(box.list()).toEqual([])
    expect(() => forgetCrisisOutbox(blocked)).not.toThrow()
  })
})
