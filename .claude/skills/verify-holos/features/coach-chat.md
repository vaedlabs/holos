# Coach chat

A person asks about a workout, a meal or how they feel. The right coach answers as structured items with prose, and a toggle shows how the answer was made: the route, which coaches ran, and what the safety gate removed.

## Sub-features

- `chat-route`: the question goes to the right coach (`Exercise coach`, `Food coach`, `Mental wellbeing coach`).
- `chat-answer`: the answer renders as a region named for the coach, with items.
- `chat-trace`: `How this answer was made` opens the route and the coaches with their timings.
- `chat-choose`: `Who answers: Auto` lets the person pick the coaches.
- `chat-history`: an account's turns come back after a reload; a guest's stay in the browser.

## How to get to it (user POV)

- `/dashboard`, the `Message` textbox and `Send`.
- The empty dashboard's composer (same handles).

## Driving it with Playwright

Preconditions: a new guest (`guest(page)`).

- **Ask.** `await send(page, 'Give me a 20 minute bodyweight workout I can do at home today')`. Returns when the stream ends and `main` is no longer busy.
- **Right coach.** `page.getByRole('region', { name: 'Exercise coach' })` has count ≥ 1 and its text is non-trivial.
- **No failure.** `page.getByText("Couldn't answer this time")` has count 0.
- **Trace.** `page.getByRole('button', { name: /How this answer was made/ })` has count 1; click it, and its panel names `Route: Coaching · Exercise coach`.
- **Other coaches.** A meal question gives `Food coach`; "I've been stressed all week" gives `Mental wellbeing coach`.
- **Proof.** `evidence(page, 'coach-chat-<mode>')`. Proven by `journeys/coach-chat.spec.cjs` in both modes.

## Gotchas

- Real-mode turns take seconds and cost money: one turn per check.
- `Send` is disabled while the box is empty or a turn runs: `send()` waits for the turn's end before returning.
- The AI-advice toast shows on the first answer; it is part of the page, not an error.
