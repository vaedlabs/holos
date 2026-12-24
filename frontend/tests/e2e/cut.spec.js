// @ts-check
/**
 * The server lost mid-answer, in the browser (R24 C). A killed server closes the stream, and
 * the reconnect finds nothing listening: the answer is `interrupted` at once, the message kept,
 * and Retry brings back the answer the server finished (Part E #67). The browser gone offline
 * tries nothing until its `online` event (owner, 24 Dec 2026). Both are made by the test, not
 * timed: the stream is cut after its first event, the reconnect refused or the network taken.

 *
 * Named to run before flows.spec.js, whose last test saves the shared guest to an account
 * (files run in name order, one worker).
 */
const { expect, test } = require('@playwright/test')

const { GUEST } = require('./global-setup')

const CHAT = '**/agents/chat/stream'
const RECONNECT = '**/agents/chat/stream/*'
const INTERRUPTED = 'Your answer was interrupted. Tap to try again.'

/**
 * The chat request reaches the server, which answers in full; the browser gets only the
 * first event, then the connection closes, as when the server dies mid-answer.
 * @param {import('@playwright/test').Page} page @param {() => Promise<void>} [before]
 */
async function cutAfterFirstEvent(page, before = async () => {}) {
  await page.route(CHAT, async (route) => {
    if (route.request().method() !== 'POST') return route.continue()
    const response = await route.fetch()
    const first = (await response.text()).split('\n\n')[0] + '\n\n'
    await before()
    return route.fulfill({ response, body: first })
  })
}

/** @param {import('@playwright/test').Page} page @param {string} text */
async function send(page, text) {
  await page.getByRole('textbox', { name: 'Message' }).fill(text)
  await page.getByRole('button', { name: 'Send' }).click()
}

test.describe('the server lost mid-answer', () => {
  test.use({ storageState: GUEST })

  test('killed: interrupted at once, and Retry brings the finished answer back', async ({ page }) => {
    await page.goto('/dashboard')
    await cutAfterFirstEvent(page)
    await page.route(RECONNECT, (route) => route.abort('connectionrefused')) // nothing listens
    await send(page, 'Give me a leg workout for today')
    await expect(page.getByRole('alert').filter({ hasText: INTERRUPTED })).toBeVisible()
    await page.unrouteAll()
    const retry = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/agents/chat/stream'))
    await page.getByRole('button', { name: 'Retry' }).click()
    expect((await retry).postData()).toContain('"client_request_id"')
    await expect(page.getByText('Glute bridge').first()).toBeVisible()
    await expect(page.getByRole('alert').filter({ hasText: INTERRUPTED })).toHaveCount(0)
  })

  test('offline: nothing is tried until the browser is back online', async ({ page, context }) => {
    await page.goto('/dashboard')
    /** @type {string[]} */
    const reconnects = []
    page.on('request', (r) => { if (r.method() === 'GET' && /\/agents\/chat\/stream\/[^/]+\?after=/.test(r.url())) reconnects.push(r.url()) })
    await cutAfterFirstEvent(page, () => context.setOffline(true)) // the network goes as it ends
    await send(page, 'Give me a leg workout for today')
    await expect(page.getByText('Reconnecting…')).toBeVisible()
    expect(reconnects).toEqual([]) // waiting on the network, not spending a reconnect
    await context.setOffline(false)
    await expect(page.getByText('Glute bridge').first()).toBeVisible()
    expect(reconnects).toHaveLength(1)
    await expect(page.getByRole('alert').filter({ hasText: INTERRUPTED })).toHaveCount(0)
  })
})
