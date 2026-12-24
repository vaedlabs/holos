# Log a meal or workout

A person tells the coach what they ate or did, and Holos logs it. When the turn used a web search for the numbers, the entry waits for `Confirm` under `Check before logging`. Once logged it says `Logged.` and stays logged after a reload.

## Sub-features

- `log-meal`: a meal becomes an entry headed like `Lunch: Dal · 230 kcal`.
- `log-confirm`: an entry whose numbers came from the web waits for `Confirm`, and shows its source link.
- `log-kept`: after `Confirm` or a direct log, a reload still shows `Logged.` and no `Confirm`.
- `log-panel`: the header's `Logs` button opens the logs for an account; a guest's drawer says logs come with signing in.

## How to get to it (user POV)

- Chat on `/dashboard`: "I had a dal lunch, how much protein is in it?".
- Header button `Logs`.

## Driving it with Playwright

Preconditions: a new guest, or a new account for server-side proof.

- **Tell it.** `send(page, 'I had a dal lunch, how much protein is in it?')`.
- **Pending entry.** If `page.getByRole('button', { name: 'Confirm' })` has count 1: `Check before logging` is visible, a source link is there, and a heading matches `/^Lunch: /`. Click `Confirm`, then `Logged.` shows.
- **Direct entry.** If there's no `Confirm`, `Logged.` must already show next to the entry.
- **Kept.** `page.reload()`, then the heading is still there, `Logged.` shows and `Confirm` has count 0.
- **Server proof (account).** `api(page, '/logs/nutrition')` contains the meal.
- **Proof.** `evidence(page, 'logging-<mode>', await api(page, '/logs/nutrition'))` for an account.

## Gotchas

- Real mode decides for itself whether to search the web (searches are capped per guest session), so `Confirm` may not appear. Record which path ran; fake mode always takes the `Confirm` path with `Lunch: Dal · 230 kcal`.
- A guest's entries are kept in the browser: `/logs/*` returns 401 without an account.
