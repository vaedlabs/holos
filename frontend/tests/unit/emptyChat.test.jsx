// @vitest-environment jsdom
/**
 * A guest's empty chat links to the health profile: to add one when there is none, to see it
 * when one is saved (D079: the smoke test was told to add a profile it had just saved).
 */

import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import ChatPage from '@/app/dashboard/page'
import { guestStore } from '@/lib/guestStore'

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/hooks/useAuth', () => ({
  useRequireAuth: () => ({ mounted: true, isAuthenticated: true, session: { mode: 'guest' } }),
}))

const link = () => screen.getByRole('link', { name: /health profile/ })

beforeEach(() => localStorage.clear())
afterEach(cleanup)

it('offers to add a profile when the guest has none', () => {
  render(<ChatPage />)
  expect(link().textContent).toBe('Add your health profile')
  expect(link().getAttribute('href')).toBe('/profile')
})

it('links to the saved profile once there is one', async () => {
  await guestStore().setProfile({ condition_ids: ['knee_ligament_injury'] })
  render(<ChatPage />)
  expect(link().textContent).toBe('See your health profile')
  expect(link().getAttribute('href')).toBe('/profile')
})

it('a profile saved with nothing in it still offers to add one', async () => {
  await guestStore().setProfile({ condition_ids: [], allergen_tags: [], diet_tags: [], notes: '  ' })
  render(<ChatPage />)
  expect(link().textContent).toBe('Add your health profile')
})
