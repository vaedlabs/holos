# Holos verification map

The maintained source for verifying what a Holos user sees and does. Read this index, then use the matching feature file as the recipe. Keep it in step with the app: a feature with a new entry point or end state gets it here.

## Baseline preconditions

- `hv up` (real models) or `hv up --fake`, then `hv doctor` passes.
- The database is empty apart from this run's two invites, `account` and `saver`, in `.verify/<run>/invites.json`.
- Never drive an instance this run didn't start.

## Driving conventions

- Every recipe starts from a new browser context: a new guest (`guest(page)`) or a new account (`account(page, …)`).
- Handles are ARIA roles and accessible names, quoted exactly.
- Wait on signals only (`send`, `waitForURL`, a click's navigation), then assert without retry.
- Real mode: assert shape, not wording. Fake mode: the scripted answers in `backend/app/orchestration/fake_mode.py` are fixed, so exact text is fair.

## Proof and skip reporting

- UI proof: `evidence(page, '<feature>-<mode>')`, a screenshot plus the ARIA tree.
- A write's proof: a second, read-only view, either a reload or `api(page, route)` for an account.
- Name the feature ID, entry point and mode with each artifact.
- An unreachable path is reported with the step tried and the unmet precondition. It is never reported as verified through another path.

## Feature entry contract

Each feature file starts with an H1 and one paragraph on what the user sees. Then four H2s, in order: `Sub-features`, `How to get to it (user POV)`, `Driving it with Playwright`, `Gotchas`.

## Features

- [Coach chat](./coach-chat.md): a question answered by the right coach, with the trace of how. Proven journey: `journeys/coach-chat.spec.cjs`.
- [Health profile and the gate](./health-profile.md): a profile that changes what the coach may suggest.
- [Log a meal or workout](./logging.md): an entry from chat, confirmed when needed, kept.
- [Crisis reply](./crisis.md): helplines at once, no coach.
- [Accounts](./accounts.md): an invite, sign in and out, and a guest's data saved to an account.
