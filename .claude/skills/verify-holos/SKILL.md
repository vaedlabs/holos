---
name: verify-holos
description: Prove a Holos change works in the real app. Starts an isolated Holos (FastAPI on :8200, Next production build on :3200, its own empty holos_verify_e2e database) with real paid models or the scripted fake ones, drives the browser UI the way a person does with Playwright, and keeps screenshots, ARIA trees, traces and API state as evidence. Use after changing chat, the coaches, the safety gate, logging, profiles, accounts or any page, when unit tests aren't proof that a person sees the right thing.
---

# verify-holos

One helper does everything: `node .claude/skills/verify-holos/scripts/holos-verify.mjs <command>`, run from the repo root. Below it's `hv`:

```
hv up [--fake]    # start; blocks until both servers say they're ready (1–2 min: it builds)
hv doctor         # is this instance ours, current and healthy? exit 1 if not
hv drive [file…]  # run journeys (default: all in journeys/) against it
hv down           # stop what `up` started; evidence stays
```

`up` can outlast the Bash tool's default limit: run it in the background and wait for it to exit (its exit is the signal), never with a longer timeout.

## Launch

`hv up` starts **real models** by default: backend/.env's model and search keys, so every chat turn costs money (the owner allows paid calls here). `hv up --fake` runs the scripted models with no key in the process, as `npm run test:e2e` does. That's free, but the answers are canned (fixed per message), so it proves the plumbing, not what the coaches say.

What `up` does:

1. Refuses if a run is still up, or if :8200 or :3200 is held by anything it didn't start.
2. Makes `.verify/<run-id>/` (git-ignored) and writes `.verify/current.json`: the run's mode, URLs, git commit, a fingerprint of `backend/`, `frontend/` and `contracts/` as they are on disk, the path of `invites.json`, and the processes it started, each as a pid plus its start time (a reused pid has another). A group's leader is recorded the moment it starts, so an interrupted `up` can still be stopped by `down`; every member is recorded once the server is ready.
3. API: `scripts/serve.py` empties `holos_verify_e2e` and migrates it to head. In real mode it then makes the app's own account check (one call, 16 output tokens): a bad key or no credit fails `up` at once. It makes two single-use invites (`account`, `saver`), then serves on :8200. It reuses `backend/tests/e2e/server.py`, which refuses any database whose name doesn't end in `_e2e`, so it can't touch `holos_db` or `holos_test`. Real mode overrides the origins, `TRUSTED_PROXY=none` and Cloudflare's always-pass Turnstile secrets; everything else comes from backend/.env.
4. App: `npm run build` into `frontend/.next-verify` with `NEXT_PUBLIC_API_URL=http://localhost:8200`, then `next start -p 3200`. It always rebuilds, so the build is never older than the code.

Ready means the server's own line: `Uvicorn running on` from the API (logged once the port is bound), `Ready in` from Next. A server that exits first fails `up` at once, prints the last 25 lines of its log and stops the rest. No step waits on a timer. If `holos_verify_e2e` doesn't exist and `holos_user` can't create it, `up` says so; the fix is `createdb -O holos_user holos_verify_e2e`.

## Doctor

Run `hv doctor` first, and again whenever anything looks off; `drive` runs the same checks and refuses an instance that fails them. Exit 1 when any fails:

- each server still has a process of this run (pid and start time as recorded);
- the port's listener is one of them, or a child of a leader that still lives, and isn't stopped (`T`) or a zombie (`Z`);
- `backend/`, `frontend/` and `contracts/` are as they were at `up`, committed or not (else the build is stale: `down`, then `up`);
- only then, the API answers `/health` and `/ready`, the app answers `/login`, and `/ready` doesn't report `ai_service: account_refused`.

The HTTP checks run only against a live process of this run, so a frozen or foreign listener fails at once. A server of ours that is alive but never answers still makes doctor wait: there's no clock to call it dead.

## Drive

Journeys are Playwright specs in `journeys/*.spec.cjs`, using the steps in `journeys/holos.cjs`:

| step | what it does |
| --- | --- |
| `guest(page)` | landing page → `Try Holos as a guest` → `/dashboard`; fails at once if `/session/start` fails or is refused (the guest limit, a dead API) |
| `account(page, 'account' \| 'saver', email)` | this run's invite → create the account → `/onboarding`; each invite works once per `up`, and a refused `/invites/accept` fails at once |
| `send(page, text)` | fill `Message`, click `Send`, return after the chat stream request ends and `main[aria-busy]` is `false`; a failed turn fails with the page's alert |
| `ended(page, match, what)` | the next matching request's end: rejects if it fails or isn't 2xx. The signal for a new step that starts something |
| `api(page, route)` | the API's JSON with this browser's session (server-side proof) |
| `evidence(page, name, data?)` | full-page PNG plus ARIA tree (and JSON) into `.verify/<run>/evidence/` |

The feature map in `features/` names the handles, entry points and end states for each feature. A new check is a new spec file in `journeys/`: `hv drive .claude/skills/verify-holos/journeys/<file>`.

Rules for journeys (the repo's no-clocks rule): the config sets `timeout: 0` and `expect.timeout: 0`, so a wait never runs out. Wait only on signals that come either way: a request's end (`ended`, `send`), `aria-busy`. A `waitForURL` comes only on success, so wait first on the request that decides it, as `guest` and `account` do. After the signal, assert with non-retrying checks (`expect(await loc.count()).toBe(1)`). A retrying `expect(loc).toBeVisible()` on something that never comes hangs: use it only for state the finished action must already have produced.

Prefer roles and accessible names (`getByRole('region', { name: 'Exercise coach' })`), never CSS or position. In real mode, assert the shape (which coach answered, a list of items, the trace toggle, no `Couldn't answer this time`, a gate rule ID), never exact model wording.

## Evidence

Each run keeps `.verify/<run-id>/`:

- `api.log`, `build.log`, `app.log`;
- `evidence/` from `evidence()`;
- `drives/<time>/report/` (the Playwright HTML report);
- `drives/<time>/artifacts/` (a trace and a screenshot of every test).

A proof is:

- the user's real path: the UI, not an API call that skips it;
- the action and the resulting state;
- a second, read-only view of any write (`api(page, '/logs/nutrition')`, a reload);
- the mode it ran in. Fake mode proves the plumbing, real mode proves the behaviour.

Report the run id and the evidence paths. A skipped entry point is reported as skipped, not as verified through another path.

## Cleanup

`hv down` sends SIGTERM to what is left of this run: the whole group while its recorded leader lives, else each recorded member by pid (never by name, never a reused pid), and removes `current.json`. It returns once the signals are sent, not once the servers have exited; a `up` straight after may find a port still held. It keeps `.verify/<run-id>/`. The database is left as it is; the next `up` empties it. Delete old run folders by hand when they pile up.

## Gotchas

- Guests: the backend allows 10 new guest sessions an hour per IP. Each `guest(page)` uses one. The count is in the database, so each `up` resets it. For many guests in one run, reuse one page or use an account.
- A guest's logs and profile stay in the browser until they sign in, so check them by reloading. An account's logs and profile are on the server: check them with `api()`.
- Both modes store photos in `backend/uploads-verify/` (git-ignored, emptied by each `up`), never the dev folder or the browser tests': a fresh database's user 1 would otherwise be theirs.
- One instance at a time: the ports, database and `current.json` are fixed. `npm run test:e2e` (:3100/:8100, `holos_e2e`) can run beside it.
- `.next-verify` is a separate build from `.next` and `.next-e2e`; the dev servers on :3000/:8000 are untouched.
