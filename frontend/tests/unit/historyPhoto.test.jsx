// @vitest-environment jsdom
/**
 * A message whose photo was deleted 90 days after it was sent shows a quiet note where the photo
 * was (R16; owner, 29 Nov 2026, Part E #81); its text stays; a message that never had a photo
 * shows none.
 */

import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import ChatPage from '@/app/dashboard/page'
import { api } from '@/lib/api'

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/hooks/useAuth', () => ({
  useRequireAuth: () => ({ mounted: true, isAuthenticated: true, session: { mode: 'account' } }),
}))
vi.mock('@/lib/api', async (actual) => {
  const real = await actual()
  return { ...real, api: { ...real.api, getConversationHistory: vi.fn() } }
})

afterEach(cleanup)

const at = '2026-08-01T08:00:00Z'

it('a deleted photo leaves a note; a message without one shows none', async () => {
  vi.mocked(api.getConversationHistory).mockResolvedValue({
    before: null,
    messages: [
      { id: 1, role: 'user', text: 'Is this lunch ok?', photo: null, photo_deleted: true, at },
      { id: 2, role: 'user', text: 'And a run tomorrow?', photo: null, photo_deleted: false, at },
    ],
  })
  render(<ChatPage />)
  const kept = await screen.findByText('Is this lunch ok?')
  expect(kept.parentElement.textContent).toContain('Photo deleted after 90 days')
  expect(screen.getByText('And a run tomorrow?').parentElement.textContent).not.toContain('Photo deleted')
  expect(screen.getAllByText('Photo deleted after 90 days')).toHaveLength(1)
})
