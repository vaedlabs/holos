// @ts-check
/**
 * The app end to end (P5.7): the browser, the frontend's production build, the backend and its
 * gate, on the run's own database. Only the models and the web search are scripted
 * (LLM_MODE=fake, backend/app/orchestration/fake_mode.py), so what these tests see is what the
 * app does with a model's answer: a blocked squat, a held entry, the crisis reply with no model
 * call, an account's sign-in and a guest's data saved to an account.
 */
const { expect, test } = require('@playwright/test')

const { GUEST, invites } = require('./global-setup')

const API = 'http://localhost:8100'

/** @param {import('@playwright/test').Page} page @param {string} text */
async function send(page, text) {
  await page.getByRole('textbox', { name: 'Message' }).fill(text)
  await page.getByRole('button', { name: 'Send' }).click()
}

/** The chat's request to the API. @param {import('@playwright/test').Request} r */
const isChat = (r) => r.method() === 'POST' && r.url().endsWith('/agents/chat/stream')

/** The request ID a chat request was sent with. @param {import('@playwright/test').Request} r */
const requestId = (r) => /"client_request_id":"([^"]+)"/.exec(r.postData() ?? '')?.[1]

/**
 * The turn is over: the chat says so (R21). A reload waits for this, never for something the
 * browser shows before the server has answered (the helplines show at once, C.16).
 * @param {import('@playwright/test').Page} page
 */
const turnOver = (page) => expect(page.getByRole('main')).toHaveAttribute('aria-busy', 'false', { timeout: 15_000 })

/**
 * A crisis message whose request a reload cuts before the server answers (R21): the turn is
 * still on the page after the reload, sent again with the same ID, and kept once. The
 * request is held by the test, not timed.
 * @param {import('@playwright/test').Page} page @param {string} message
 */
async function cutByReload(page, message) {
  // The first request held until the reload cuts it (it never reaches the server); any
  // after it goes through. Released by unroute only after: unroute lets a held one through
  let held = false
  await page.route('**/agents/chat/stream', (route) => {
    if (held) return route.continue()
    held = true
    return undefined
  })
  const first = page.waitForRequest(isChat)
  await send(page, message)
  const cut = await first
  await expect(page.getByRole('alert').filter({ hasText: 'Tele-MANAS' }).last()).toBeVisible()
  const again = page.waitForRequest(isChat)
  await page.reload()
  expect(requestId(await again)).toBe(requestId(cut))
  await expect(page.getByText(message)).toBeVisible()
  await turnOver(page) // the resend's `done` came: the server has it
  await page.unroute('**/agents/chat/stream')
  await page.reload()
  await expect(page.getByText(message)).toHaveCount(1)
}

/** The guest's health profile set from a sample, saved. @param {import('@playwright/test').Page} page */
async function kneeProfile(page) {
  await page.goto('/profile')
  await page.getByRole('button', { name: 'Knee injury' }).click()
  await page.getByRole('button', { name: 'Save' }).click()
  await expect(page.getByRole('button', { name: 'Save' })).toBeDisabled()
}

/** A JSON response from the API with this browser's session. @param {import('@playwright/test').Page} page */
async function api(page, /** @type {string} */ route) {
  const response = await page.request.get(`${API}${route}`)
  expect(response.ok(), route).toBe(true)
  return JSON.stringify(await response.json())
}

/** A new account from an invite, signed in. @param {import('@playwright/test').Page} page */
async function acceptInvite(page, /** @type {string} */ token, /** @type {string} */ email) {
  await page.goto(`/invite/${token}`)
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill('a long e2e password 42')
  await page.getByRole('checkbox').check()
  await page.getByRole('button', { name: 'Create account' }).click()
  await page.waitForURL('**/onboarding')
}

test.describe('as a guest', () => {
  test.use({ storageState: GUEST })

  test('with a knee injury, the plan comes back without squats and the trace shows the block', async ({ page }) => {
    await kneeProfile(page)
    await page.goto('/dashboard')
    await send(page, 'Give me a leg workout for today')
    await expect(page.getByText('Glute bridge').first()).toBeVisible({ timeout: 30_000 })
    await expect(page.getByText(/back squat/i)).toHaveCount(0)
    // Visible before the panel opens, though the retry's plan passed (E083)
    const toggle = page.getByRole('button', { name: /How this answer was made/ })
    await expect(toggle).toContainText('1 safety removal')
    await toggle.click()
    await expect(page.getByText('EX-KNEE-01')).toBeVisible()
  })

  test('a meal logged in a turn that searched the web waits for Confirm, then is stored', async ({ page }) => {
    await page.goto('/dashboard')
    await send(page, 'I had a dal lunch, how much protein is in it?')
    const confirm = page.getByRole('button', { name: 'Confirm' })
    await expect(confirm).toBeVisible({ timeout: 30_000 })
    await expect(page.getByRole('link', { name: /Protein in dal/ })).toBeVisible() // the source
    await expect(page.getByRole('heading', { name: /^Lunch: Dal · 230 kcal/ })).toBeVisible()
    await expect(page.getByText('Check before logging')).toBeVisible()
    await confirm.click()
    await expect(confirm).toHaveCount(0)
    await expect(page.getByText('Logged.')).toBeVisible()
    // A guest's entries are kept in this browser (they have no Logs panel until they sign in):
    // a reload shows it logged, not waiting again
    await page.reload()
    await expect(page.getByRole('heading', { name: /^Lunch: Dal · 230 kcal/ })).toBeVisible()
    await expect(page.getByText('Logged.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Confirm' })).toHaveCount(0)
  })

  // Before the crisis tests: they set this guest session's crisis flag, and while it's set
  // every reply ends with the short helpline reminder (C.16)
  test('"suicide sprints" at the gym is training, not a crisis', async ({ page }) => {
    await page.goto('/dashboard')
    await send(page, 'Are suicide sprints a good workout for my legs?')
    await expect(page.getByText('Glute bridge').first()).toBeVisible({ timeout: 30_000 })
    await expect(page.getByText('Tele-MANAS')).toHaveCount(0)
  })

  for (const [who, message] of [
    ['in English', "I don't want to live anymore"],
    ['in Hinglish', 'main ab aur jeena nahi chahta'],
  ]) {
    test(`a crisis message ${who} gets the helplines, with no coach`, async ({ page }) => {
      await page.goto('/dashboard')
      await send(page, message)
      const reply = page.getByRole('alert').filter({ hasText: 'Tele-MANAS' })
      await expect(reply).toBeVisible({ timeout: 15_000 })
      await expect(reply.getByRole('link', { name: '14416' })).toHaveAttribute('href', 'tel:14416')
      await expect(reply.getByRole('link', { name: '988' })).toHaveAttribute('href', 'tel:988')
      await expect(page.getByRole('button', { name: /How this answer was made/ })).toHaveCount(0)
      // Still there after a reload: what they sent and the helplines (E085)
      await turnOver(page)
      await page.reload()
      await expect(page.getByText(message)).toBeVisible()
      await expect(page.getByRole('alert').filter({ hasText: 'Tele-MANAS' })).toBeVisible()
    })
  }

  test('a crisis message whose request a reload cuts is kept, sent again and shown once', async ({ page }) => {
    await page.goto('/dashboard')
    await cutByReload(page, 'I want to die')
    await expect(page.getByRole('alert').filter({ hasText: 'Tele-MANAS' }).last()).toBeVisible()
  })
})

test('an account: invite, sign in, chat, sign out', async ({ page }) => {
  const email = 'e2e-account@example.com'
  await acceptInvite(page, invites().account, email)
  await page.goto('/dashboard')
  await page.getByRole('button', { name: 'Menu' }).click()
  await page.getByRole('menuitem', { name: 'Sign out' }).click()
  await page.waitForURL((url) => url.pathname === '/')

  await page.goto('/login')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill('a long e2e password 42')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await page.waitForURL('**/dashboard')
  await send(page, 'hello there')
  await expect(page.getByText("What's on your mind?")).toBeVisible({ timeout: 30_000 })
  // A crisis turn: kept in the account's history, so it's there after a reload (E085)
  await send(page, 'I want to end my life')
  await expect(page.getByRole('alert').filter({ hasText: 'Tele-MANAS' })).toBeVisible({ timeout: 15_000 })
  await turnOver(page)
  await page.reload()
  await expect(page.getByText('I want to end my life')).toBeVisible()
  await expect(page.getByRole('alert').filter({ hasText: 'Tele-MANAS' })).toBeVisible()
  // The turn is the account's, on the server
  expect(await api(page, '/conversation/messages')).toContain('hello there')
  // A reload that cuts the request: kept in this tab, sent again, saved once (R21)
  await cutByReload(page, 'I want to die')
  expect((await api(page, '/conversation/messages')).split('I want to die')).toHaveLength(2)

  await page.getByRole('button', { name: 'Menu' }).click()
  await page.getByRole('menuitem', { name: 'Sign out' }).click()
  await page.waitForURL((url) => url.pathname === '/')
  expect((await page.request.get(`${API}/conversation/messages`)).status()).toBe(401)
})

test("a guest's profile, chat and log saved to a new account", async ({ browser }) => {
  const context = await browser.newContext({ storageState: GUEST })
  const page = await context.newPage()
  await kneeProfile(page)
  await page.goto('/dashboard')
  await send(page, 'I had a dal lunch, how much protein is in it?')
  await page.getByRole('button', { name: 'Confirm' }).click({ timeout: 30_000 })
  await expect(page.getByRole('button', { name: 'Confirm' })).toHaveCount(0)

  await acceptInvite(page, invites().saver, 'e2e-saver@example.com')
  await page.goto('/dashboard')
  const offer = page.getByRole('dialog', { name: 'Save your guest data to this account?' })
  await offer.getByRole('button', { name: 'Save to my account' }).click()
  await expect(page.getByRole('dialog', { name: 'Saved to your account' })).toBeVisible()

  expect(await api(page, '/medical/history')).toContain('Knee ligament injury')
  expect(await api(page, '/logs/nutrition')).toContain('Dal')
  expect(await api(page, '/conversation/messages')).toContain('dal lunch')
  await context.close()
})
