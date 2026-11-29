// @ts-check
const fs = require('node:fs')
const path = require('node:path')

const { chromium } = require('@playwright/test')

const AUTH = path.join(__dirname, '.auth')
const GUEST = path.join(AUTH, 'guest.json')
// Written by the backend (backend/tests/e2e/server.py) before this runs: Playwright starts the
// web servers first
const INVITES = path.join(AUTH, 'invites.json')

/**
 * One guest session for every test that needs one, started the way a person starts it (the
 * landing page, Turnstile's test keys). The backend's database is new on every run, so the
 * session is too: the backend allows 10 new sessions an hour per IP (C.12), and each test
 * starting its own would use them up.
 */
module.exports = async function globalSetup(config) {
  const { baseURL } = config.projects[0].use
  const browser = await chromium.launch()
  const page = await browser.newPage({ baseURL })
  await page.goto('/')
  await page.getByRole('button', { name: 'Try Holos as a guest' }).click()
  await page.waitForURL('**/dashboard', { timeout: 60_000 })
  fs.mkdirSync(AUTH, { recursive: true })
  await page.context().storageState({ path: GUEST })
  await browser.close()
}

/** This run's single-use invite tokens, by use: `account` and `saver`. */
module.exports.invites = () => JSON.parse(fs.readFileSync(INVITES, 'utf8'))
module.exports.GUEST = GUEST
