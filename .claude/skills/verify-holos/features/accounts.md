# Accounts

Holos is invite-only for accounts. An invite link creates an account and goes to onboarding. A person signs out and back in from the header menu, and their chat is kept on the server. A guest who creates an account is offered to save their guest profile, logs and chat to it.

## Sub-features

- `account-invite`: `/invite/<token>` with Email, Password and the terms checkbox, then `Create account`, then `/onboarding`.
- `account-signout`: `Menu`, then `Sign out`, then `/`. The API then answers 401.
- `account-signin`: `/login` with Email and Password, then `Sign in`, then `/dashboard`.
- `account-history`: turns are on the server (`/conversation/messages`).
- `account-save-guest`: dialog `Save your guest data to this account?`, then `Save to my account`, then dialog `Saved to your account`.

## How to get to it (user POV)

- An invite link (this run's `invites.json`: `account`, `saver`).
- `/login`; header button `Menu`.

## Driving it with Playwright

Preconditions: this run's unused invites. Each one works once.

- **Create.** `account(page, 'account', 'verify-account@example.com')` lands on `/onboarding`.
- **Sign out.** `page.goto('/dashboard')`, click button `Menu`, click menuitem `Sign out`, then `page.waitForURL(u => u.pathname === '/')`.
- **Sign in.** `page.goto('/login')`, fill Email and Password (`a long verify password 42`), click `Sign in`, then `page.waitForURL('**/dashboard')`.
- **History on the server.** `send(page, 'hello there')`, then `api(page, '/conversation/messages')` contains `hello there`.
- **Signed out means out.** After `Sign out`, `page.request.get(state.api + '/conversation/messages')` has status 401.
- **Save guest data.** In a guest context: set the profile and log a meal, then `account(page, 'saver', 'verify-saver@example.com')` and `page.goto('/dashboard')`. In dialog `Save your guest data to this account?` click `Save to my account`, and dialog `Saved to your account` appears. `api()` on `/medical/history`, `/logs/nutrition` and `/conversation/messages` shows the guest's data.
- **Proof.** `evidence(page, 'accounts-<mode>', await api(page, '/conversation/messages'))`.

## Gotchas

- Two invites per run: a third account needs another `up` (which empties the database), or `python -m app.cli` against `holos_verify_e2e`.
- Onboarding comes before the dashboard for a new account. The journeys skip it with `page.goto('/dashboard')`; verify onboarding itself on its page.
