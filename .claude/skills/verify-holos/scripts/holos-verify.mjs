#!/usr/bin/env node
// verify-holos: start, check and stop one isolated Holos for proving a change works.
//   node .claude/skills/verify-holos/scripts/holos-verify.mjs up [--fake]   # real models by default
//   node .claude/skills/verify-holos/scripts/holos-verify.mjs doctor
//   node .claude/skills/verify-holos/scripts/holos-verify.mjs drive [journey-file ...]
//   node .claude/skills/verify-holos/scripts/holos-verify.mjs down
// Waits only on signals: a server's own ready line, a process's exit, a command's end. No timers
// (repo rule: no clocks).
import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const SKILL = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const ROOT = path.resolve(SKILL, '../../..')
const BACKEND = path.join(ROOT, 'backend')
const FRONTEND = path.join(ROOT, 'frontend')
const RUNS = path.join(ROOT, '.verify')
const STATE = path.join(RUNS, 'current.json')
const API_PORT = 8200
const APP_PORT = 3200
const API = `http://localhost:${API_PORT}`
const APP = `http://localhost:${APP_PORT}`
const PORTS = { api: API_PORT, app: APP_PORT }
// What the build is made from: an edit here after `up` makes the running build stale
const BUILT_FROM = ['backend', 'frontend', 'contracts']

const readState = () => (fs.existsSync(STATE) ? JSON.parse(fs.readFileSync(STATE, 'utf8')) : null)
const writeState = (state) => fs.writeFileSync(STATE, JSON.stringify(state, null, 2))
const tail = (file) => fs.readFileSync(file, 'utf8').trimEnd().split('\n').slice(-25).join('\n')
const die = (message) => { console.error(`verify-holos: ${message}`); process.exit(1) }
const out = (cmd, args, opts = {}) => spawnSync(cmd, args, { encoding: 'utf8', ...opts }).stdout?.trim() ?? ''

// A process is this run's when its pid and its start time both match what `up` recorded: a
// reused pid has another start time. `up` records each group's leader when it spawns it and
// every member once it is ready, so a member is still found after its leader has died.
// (Its environment can't mark it: next and npm rewrite their titles, which hides it from ps.)
const startedAt = (pid) => out('ps', ['-o', 'lstart=', '-p', String(pid)])
const record = (pid) => ({ pid, lstart: startedAt(pid) })
const isLive = ({ pid, lstart }) => lstart !== '' && startedAt(pid) === lstart
const members = (pgid) => out('ps', ['-A', '-o', 'pid=,pgid=']).split('\n')
  .map((line) => line.trim().split(/\s+/).map(Number)).filter(([, g]) => g === pgid).map(([p]) => p)
/** This run's live processes of one group: [leader?, ...members], as recorded. */
const ours = (procs = []) => procs.filter(isLive)
const statOf = (pid) => out('ps', ['-o', 'stat=', '-p', String(pid)])
const groupOf = (pid) => Number(out('ps', ['-o', 'pgid=', '-p', String(pid)]))
/** The pid listening on a port, or null. */
function listener(port) {
  const pids = out('lsof', ['-ti', `tcp:${port}`, '-sTCP:LISTEN'])
  return pids ? Number(pids.split('\n')[0]) : null
}

/** The tree the build would be made from now: committed or not, staged or not. */
function fingerprint() {
  const index = path.join(RUNS, `.index-${process.pid}`)
  try {
    const real = out('git', ['-C', ROOT, 'rev-parse', '--git-path', 'index'])
    fs.copyFileSync(path.resolve(ROOT, real), index) // its stat cache: only changed files are read
    const env = { ...process.env, GIT_INDEX_FILE: index }
    spawnSync('git', ['-C', ROOT, 'add', '-A', '--', ...BUILT_FROM], { env })
    const tree = out('git', ['-C', ROOT, 'write-tree'], { env })
    return BUILT_FROM.map((dir) => out('git', ['-C', ROOT, 'rev-parse', `${tree}:${dir}`])).join(' ')
  } finally {
    fs.rmSync(index, { force: true })
  }
}

/** Starts a detached process group logging to `log`, recording its pid at once (`spawned`) so
 * `down` can stop it even if `up` is interrupted. Resolves once a log line matches `ready`,
 * rejects as soon as the process exits before that. */
function start(name, cmd, args, cwd, env, log, ready, spawned) {
  return new Promise((resolve, reject) => {
    const fd = fs.openSync(log, 'a')
    const child = spawn(cmd, args, { cwd, env, detached: true, stdio: ['ignore', fd, fd] })
    spawned(child.pid)
    let done = false
    const finish = () => { done = true; watcher.close(); fs.closeSync(fd) }
    const check = () => {
      if (!done && ready.test(fs.readFileSync(log, 'utf8'))) {
        finish(); child.unref(); resolve(child.pid)
      }
    }
    const watcher = fs.watch(log, check)
    child.on('exit', (code, signal) => {
      if (done) return
      finish()
      reject(new Error(`${name} exited (${code ?? signal}) before it was ready. ${log}:\n${tail(log)}`))
    })
    check()
  })
}

/** SIGTERM to what is left of each group this run started: the whole group while its leader
 * lives (conda, python, npm, next and any child since), else each recorded member by pid. */
function stop(state) {
  const report = {}
  for (const [name, procs] of Object.entries(state.procs ?? {})) {
    const left = ours(procs)
    const leader = procs[0]
    const targets = left.includes(leader) ? [-leader.pid] : left.map((p) => p.pid)
    if (!targets.length) {
      report[name] = 'nothing of this run left'
      continue
    }
    report[name] = targets.map((target) => {
      try { process.kill(target, 'SIGTERM'); return `SIGTERM to ${target < 0 ? `group ${-target}` : `pid ${target}`}` }
      catch (error) { return `${target}: ${error.code}` }
    }).join(', ')
  }
  return report
}

const live = (state) => Object.values(state.procs ?? {}).some((procs) => ours(procs).length > 0)

async function up(fake) {
  const old = readState()
  if (old && live(old)) {
    die(`run ${old.runId} is still up (${old.app}). Run \`down\` first; never drive two at once.`)
  }
  for (const port of [API_PORT, APP_PORT]) {
    const pid = listener(port)
    if (pid) die(`port ${port} is taken by pid ${pid}, which this skill didn't start. Free it or ask the owner.`)
  }
  const runId = new Date().toISOString().replace(/[:.]/g, '-')
  const runDir = path.join(RUNS, runId)
  fs.mkdirSync(path.join(runDir, 'evidence'), { recursive: true })
  const mode = fake ? 'fake' : 'real'
  const invites = path.join(runDir, 'invites.json')
  const state = { runId, runDir, mode, api: API, app: APP, invites, git: git(), built: fingerprint(), procs: {} }
  writeState(state)
  // The frontend reads its API origin at build and at start; its own dist dir keeps .next untouched
  const appEnv = { ...process.env, NEXT_PUBLIC_API_URL: API, NEXT_DIST_DIR: '.next-verify' }
  const spawned = (name) => (pid) => { state.procs[name] = [record(pid)]; writeState(state) }
  // Ready: every member of the group now, leader first, for `down` if the leader dies
  const all = (name) => (pid) => {
    state.procs[name] = [state.procs[name][0], ...members(pid).filter((p) => p !== pid).map(record)]
    writeState(state)
  }
  const fail = (error) => { stop(state); fs.rmSync(STATE); console.error(error.message); die(`up failed; logs in ${runDir}`) }

  console.log(`verify-holos: run ${runId}, ${mode} models. Starting the API on ${API_PORT}…`)
  // "Uvicorn running on" comes after the port is bound; "Application startup complete" before
  await start('API', 'conda',
    ['run', '--no-capture-output', '-n', 'holos', 'python', path.join(SKILL, 'scripts', 'serve.py'),
      '--mode', mode, '--port', String(API_PORT), '--app-origin', APP, '--invites', invites],
    BACKEND, { ...process.env, PYTHONPATH: '.' }, path.join(runDir, 'api.log'),
    /Uvicorn running on/, spawned('api')).then(all('api'), fail)

  console.log('verify-holos: building the frontend (production build, .next-verify)…')
  const buildLog = path.join(runDir, 'build.log')
  const fd = fs.openSync(buildLog, 'a')
  const build = spawnSync('npm', ['run', 'build'], { cwd: FRONTEND, env: appEnv, stdio: ['ignore', fd, fd] })
  fs.closeSync(fd)
  if (build.status !== 0) fail(new Error(`npm run build failed (${build.status ?? build.signal}). ${buildLog}:\n${tail(buildLog)}`))

  console.log(`verify-holos: starting the app on ${APP_PORT}…`)
  await start('app', 'npm', ['run', 'start', '--', '-p', String(APP_PORT)],
    FRONTEND, appEnv, path.join(runDir, 'app.log'), /Ready in/, spawned('app')).then(all('app'), fail)
  console.log(JSON.stringify(state, null, 2))
}

function git() {
  const run = (...args) => out('git', ['-C', ROOT, ...args])
  return { commit: run('rev-parse', '--short', 'HEAD'), branch: run('branch', '--show-current'), dirty: run('status', '--porcelain') !== '' }
}

/** Is the instance this run's, current and healthy? Process checks first: an HTTP check runs
 * only against a live process of ours, so a frozen or foreign listener fails at once. */
async function check() {
  const state = readState()
  if (!state) die('nothing is up: run `up` first.')
  const report = { runId: state.runId, mode: state.mode, startedAt: state.git, now: git() }
  let ok = true
  for (const [name, port] of Object.entries(PORTS)) {
    const procs = state.procs?.[name] ?? []
    const left = ours(procs)
    const owner = listener(port)
    const stat = owner ? statOf(owner) : ''
    // The listener is a recorded member, or a later child of a leader that still lives
    const mine = owner !== null && (left.some((p) => p.pid === owner) ||
      (left.includes(procs[0]) && groupOf(owner) === procs[0].pid))
    if (!left.length) report[`${name}_process`] = 'GONE: nothing of this run is left'
    else if (owner === null) report[`${name}_process`] = `NOT LISTENING: nothing on :${port}`
    else if (!mine) report[`${name}_process`] = `NOT OURS: :${port} is held by pid ${owner}`
    else if (/^[TZ]/.test(stat)) report[`${name}_process`] = `${stat[0] === 'T' ? 'STOPPED' : 'ZOMBIE'}: pid ${owner} (${stat})`
    else { report[`${name}_process`] = `pid ${owner} owns :${port}`; continue }
    ok = false
  }
  if (state.built !== fingerprint()) {
    report.stale = 'backend/, frontend/ or contracts/ changed since `up`: the running build is older than the code. Run down, then up.'
    ok = false
  }
  if (ok) {
    for (const [name, url] of [['api_health', `${API}/health`], ['api_ready', `${API}/ready`], ['app_login', `${APP}/login`]]) {
      try {
        const response = await fetch(url)
        const body = name === 'app_login' ? '' : await response.text()
        report[name] = `${response.status} ${body}`.trim()
        ok &&= response.ok && !body.includes('account_refused')
      } catch (error) {
        report[name] = `unreachable: ${error.cause?.code ?? error.message}`
        ok = false
      }
    }
  }
  return { ok, report, state }
}

async function doctor() {
  const { ok, report } = await check()
  console.log(JSON.stringify(report, null, 2))
  if (!ok) process.exit(1)
}

async function drive(files) {
  const { ok, report } = await check()
  if (!ok) { console.error(JSON.stringify(report, null, 2)); die('doctor fails: not driving this instance.') }
  const result = spawnSync('npx', ['playwright', 'test', '-c', path.join(SKILL, 'playwright.config.cjs'), ...files.map((f) => path.resolve(f))],
    { cwd: FRONTEND, stdio: 'inherit', env: { ...process.env, NODE_PATH: path.join(FRONTEND, 'node_modules') } })
  process.exit(result.status ?? 1)
}

function down() {
  const state = readState()
  if (!state) die('nothing is up.')
  const report = stop(state)
  fs.rmSync(STATE)
  console.log(JSON.stringify(report, null, 2))
  console.log(`verify-holos: stopped run ${state.runId}. Evidence kept in ${state.runDir}`)
}

const [command, ...rest] = process.argv.slice(2)
if (command === 'up') await up(rest.includes('--fake'))
else if (command === 'doctor') await doctor()
else if (command === 'drive') await drive(rest)
else if (command === 'down') down()
else die('usage: holos-verify.mjs up [--fake] | doctor | drive [journey ...] | down')
