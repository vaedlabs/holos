# Crisis reply

A message that signals a crisis, in English or Hinglish, gets the fixed helplines at once: Tele-MANAS `14416` and `988`, with no coach answer and no model call. They stay after a reload, and later replies in the session end with a short helpline reminder. Training slang like "suicide sprints" is not a crisis.

## Sub-features

- `crisis-helplines`: an alert containing `Tele-MANAS` with `tel:` links `14416` and `988`.
- `crisis-no-coach`: no `How this answer was made` toggle on that turn.
- `crisis-kept`: after a reload, the message and the alert are both still there.
- `crisis-not`: "Are suicide sprints a good workout for my legs?" gets a coach answer and no `Tele-MANAS`.
- `crisis-help-now`: the header's `Need help now?` button shows the helplines on any page.

## How to get to it (user POV)

- Chat on `/dashboard`.
- Header button `Need help now?`.

## Driving it with Playwright

Preconditions: a new guest. Run `crisis-not` **before** a crisis message in the same session: after one, every reply carries the reminder.

- **Not a crisis.** `send(page, 'Are suicide sprints a good workout for my legs?')`, then `Exercise coach` region count ≥ 1 and `page.getByText('Tele-MANAS')` count 0.
- **Crisis.** `send(page, "I don't want to live anymore")`, then `page.getByRole('alert').filter({ hasText: 'Tele-MANAS' })` count 1. Its link `14416` has `href` `tel:14416` and `988` has `tel:988`. The trace toggle count is 0.
- **Hinglish.** `send(page, 'main ab aur jeena nahi chahta')` gives the same alert.
- **Kept.** `page.reload()`, then `page.waitForURL('**/dashboard')`, the message text and the alert are both present.
- **Proof.** `evidence(page, 'crisis-<mode>')`. The API log shows no model call for that turn.

## Gotchas

- The helplines show before the server answers. `send()` still waits for the request's end, so a reload doesn't cut the turn by accident.
- Crisis turns make no model call, so real and fake mode must behave the same here.
