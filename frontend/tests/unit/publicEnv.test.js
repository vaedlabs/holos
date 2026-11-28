/**
 * Only three values reach the browser (R14; D072: "I don't want any key leaks"). Next.js puts any
 * NEXT_PUBLIC_ variable into the page's JavaScript, so a secret renamed NEXT_PUBLIC_… would ship
 * to every visitor: this fails on any such name outside the list, in the code or the env files.
 */

import fs from 'node:fs'
import path from 'node:path'
import { expect, it } from 'vitest'

const ALLOWED = new Set(['NEXT_PUBLIC_API_URL', 'NEXT_PUBLIC_TURNSTILE_SITE_KEY',
                         'NEXT_PUBLIC_TURNSTILE_INTERACTIVE_SITE_KEY'])
const ROOT = path.resolve(__dirname, '../..')
const SKIP = new Set(['node_modules', '.next', '.next-e2e', 'test-results', 'playwright-report', 'coverage'])

function* files(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (SKIP.has(entry.name)) continue
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) yield* files(full)
    else if (/\.(m?js|jsx|ts|json)$/.test(entry.name) || entry.name.startsWith('.env')) yield full
  }
}

it('the browser gets only the API address and the Turnstile site keys', () => {
  const found = new Set()
  for (const file of files(ROOT)) {
    if (file === __filename) continue
    for (const m of fs.readFileSync(file, 'utf8').matchAll(/NEXT_PUBLIC_[A-Z0-9_]+/g)) found.add(m[0])
  }
  expect(found.has('NEXT_PUBLIC_API_URL')).toBe(true) // the scan sees the code
  expect([...found].filter((name) => !ALLOWED.has(name))).toEqual([])
})
