// @vitest-environment jsdom
/**
 * Retry after a failed answer names the first request (R23): a turn whose commit was lost
 * and saved after all comes back from the history, not answered and saved a second time.
 * Driven by a send held open, never by time.
 */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import ChatPage from '@/app/dashboard/page'
import { api } from '@/lib/api'
import { sendChat } from '@/lib/stream'

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/hooks/useAuth', () => ({
  useRequireAuth: () => ({ mounted: true, isAuthenticated: true, session: { mode: 'account' } }),
}))
vi.mock('@/lib/stream', async (actual) => ({ ...(await actual()), sendChat: vi.fn() }))

const MESSAGE = 'dal and rice for lunch'
const FAILED = { outcome: 'error', code: 'unavailable', keepMessage: true,
                 message: 'The coach is unavailable right now. Please try again.' }

/** Every send held open until the test answers it. */
function held() {
  const calls = []
  vi.mocked(sendChat).mockImplementation((input, options) => new Promise((resolve) => {
    calls.push({ input, id: options.clientRequestId,
                 finish: (result) => resolve({ ...result, clientRequestId: options.clientRequestId }) })
  }))
  return calls
}

const say = (text) => {
  fireEvent.change(screen.getByRole('textbox', { name: 'Message' }), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name: 'Send' }))
}
const retry = () => fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
const turn = (id) => [
  { id: 1, role: 'user', text: MESSAGE, at: '2026-12-04T10:00:00Z', client_request_id: id },
  { id: 2, role: 'assistant', text: 'Logged your lunch.', at: '2026-12-04T10:00:00Z',
    agents: ['nutrition'] },
]

let history
beforeEach(() => {
  vi.mocked(sendChat).mockReset()
  history = vi.spyOn(api, 'getConversationHistory').mockResolvedValue({ before: null, messages: [] })
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Retry after a failed answer', () => {
  it('names the first request, on every Retry, with a new request ID each time', async () => {
    const calls = held()
    render(<ChatPage />)
    await act(async () => {})
    await act(async () => say(MESSAGE))
    expect(calls[0].input.retry_of).toBeUndefined()
    await act(async () => calls[0].finish(FAILED))
    await act(async () => retry())
    expect(calls[1].input.retry_of).toBe(calls[0].id)
    expect(calls[1].id).not.toBe(calls[0].id)
    await act(async () => calls[1].finish(FAILED))
    await act(async () => retry())
    expect(calls[2].input.retry_of).toBe(calls[0].id) // the first, not the one before
  })

  it('a turn saved after all comes from the history, once, and the error goes', async () => {
    const calls = held()
    render(<ChatPage />)
    await act(async () => {})
    await act(async () => say(MESSAGE))
    await act(async () => calls[0].finish(FAILED))
    expect(screen.getByText(FAILED.message)).toBeTruthy()
    history.mockResolvedValue({ before: null, messages: turn(calls[0].id) })
    await act(async () => retry())
    await act(async () => calls[1].finish({ outcome: 'refused', code: 'saved', keepMessage: true,
                                            message: 'Your message was saved after all.' }))
    expect(history).toHaveBeenCalledTimes(2)
    expect(screen.getAllByText(MESSAGE)).toHaveLength(1)
    expect(screen.getByText('Logged your lunch.')).toBeTruthy()
    expect(screen.queryByText(FAILED.message)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull()
  })

  it('a new message names no earlier request', async () => {
    const calls = held()
    render(<ChatPage />)
    await act(async () => {})
    await act(async () => say(MESSAGE))
    await act(async () => calls[0].finish(FAILED))
    await act(async () => say('a short walk'))
    expect(calls[1].input.retry_of).toBeUndefined()
  })
})
