// Shared steps for verify-holos journeys. Every wait is on a signal (a navigation, the chat
// request's end, the chat's aria-busy), never a timer; after the signal, assert without retry.
const fs = require('node:fs')
const path = require('node:path')

const { expect } = require('@playwright/test')

const ROOT = path.resolve(__dirname, '../../../..')
const state = JSON.parse(fs.readFileSync(path.join(ROOT, '.verify', 'current.json'), 'utf8'))
const EVIDENCE = path.join(state.runDir, 'evidence')

const isChat = (r) => r.method() === 'POST' && r.url().endsWith('/agents/chat/stream')
const to = (route) => (r) => r.method() === 'POST' && new URL(r.url()).pathname === route

/** What the page tells the person, for an error message: its alerts' text (Next's route
 * announcer is an empty alert). */
const alerts = async (page) =>
  (await page.getByRole('alert').allInnerTexts()).map((t) => t.trim()).filter(Boolean).join(' | ') || 'no alert'

/** Resolves with the next matching request once it ends; rejects if it fails, its answer isn't
 * 2xx (with the server's body), or the page closes. The signal a start or a turn ends on: a
 * refused one fails here at once instead of leaving a wait for a page that never comes. */
function ended(page, match, what) {
  return new Promise((resolve, reject) => {
    const off = () => {
      page.off('requestfinished', done); page.off('requestfailed', done); page.off('close', closed)
    }
    const done = async (request) => {
      if (!match(request)) return
      off()
      const failure = request.failure()
      if (failure) return reject(new Error(`${what} failed: ${failure.errorText}. The page says: ${await alerts(page)}`))
      const response = await request.response()
      if (response && !response.ok()) {
        return reject(new Error(`${what} was refused: ${response.status()} ${await response.text()}`))
      }
      resolve(request)
    }
    const closed = () => { off(); reject(new Error(`the page closed during ${what}`)) }
    page.on('requestfinished', done); page.on('requestfailed', done); page.on('close', closed)
  })
}
const chatEnd = (page) => ended(page, isChat, 'the chat request')

/** Sends a chat message the way a person does and returns once the turn is over. */
async function send(page, text) {
  const end = chatEnd(page)
  await page.getByRole('textbox', { name: 'Message' }).fill(text)
  await page.getByRole('button', { name: 'Send' }).click()
  const request = await end
  await expect(page.getByRole('main')).toHaveAttribute('aria-busy', 'false')
  return request
}

/** A new guest session from the landing page (Turnstile's test keys pass at once). */
async function guest(page) {
  await page.goto('/')
  const started = ended(page, to('/session/start'), 'the guest start')
  await page.getByRole('button', { name: 'Try Holos as a guest' }).click()
  await started
  await page.waitForURL('**/dashboard')
}

/** A new account from one of this run's invites (`account` or `saver`; each works once), signed in. */
async function account(page, use, email, password = 'a long verify password 42') {
  const token = JSON.parse(fs.readFileSync(state.invites, 'utf8'))[use]
  await page.goto(`/invite/${token}`)
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(password)
  await page.getByRole('checkbox').check()
  const accepted = ended(page, to('/invites/accept'), 'the invite')
  await page.getByRole('button', { name: 'Create account' }).click()
  await accepted
  await page.waitForURL('**/onboarding')
}

/** The API's JSON for a route, with this browser's session: the server-side view of a change. */
async function api(page, route) {
  const response = await page.request.get(`${state.api}${route}`)
  expect(response.ok(), `${route} → ${response.status()}`).toBe(true)
  return response.json()
}

/** Keeps proof that survives `down`: a full-page screenshot, the ARIA tree, and any data. */
async function evidence(page, name, data) {
  fs.mkdirSync(EVIDENCE, { recursive: true })
  const base = path.join(EVIDENCE, name)
  await page.screenshot({ path: `${base}.png`, fullPage: true })
  fs.writeFileSync(`${base}.aria.yml`, await page.locator('body').ariaSnapshot())
  if (data !== undefined) fs.writeFileSync(`${base}.json`, JSON.stringify(data, null, 2))
}

module.exports = { state, isChat, ended, chatEnd, send, guest, account, api, evidence }
