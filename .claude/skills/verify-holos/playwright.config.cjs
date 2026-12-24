// verify-holos: drives the instance `holos-verify.mjs up` started (.verify/current.json), and
// writes each drive's traces, screenshots and report into that run's folder.
const fs = require('node:fs')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '../../..')
const state = JSON.parse(fs.readFileSync(path.join(ROOT, '.verify', 'current.json'), 'utf8'))
const { defineConfig } = require(require.resolve('@playwright/test', { paths: [path.join(ROOT, 'frontend')] }))
// Playwright empties its output folder on every drive: one folder per drive keeps earlier ones.
// Set once in the env, which the workers inherit: they load this file again
process.env.VERIFY_DRIVE ||= new Date().toISOString().replace(/[:.]/g, '-')
const drive = path.join(state.runDir, 'drives', process.env.VERIFY_DRIVE)

module.exports = defineConfig({
  testDir: path.join(__dirname, 'journeys'),
  outputDir: path.join(drive, 'artifacts'),
  // No clocks (repo rule): journeys wait on signals (a response's end, aria-busy), never a timer
  timeout: 0,
  expect: { timeout: 0 },
  workers: 1,
  retries: 0,
  reporter: [['list'], ['html', { open: 'never', outputFolder: path.join(drive, 'report') }]],
  use: { baseURL: state.app, browserName: 'chromium', trace: 'on', screenshot: 'on' },
  metadata: { runId: state.runId, mode: state.mode, git: state.git },
})
