# Health profile and the gate

A person records conditions on their health profile, and every coach answer is checked against it: an exercise their condition rules out is removed, and the trace says which rule removed it.

## Sub-features

- `profile-sample`: a sample condition button (such as `Knee injury`) fills the profile.
- `profile-save`: `Save` stores it, and is disabled once saved.
- `profile-gate`: a later workout has no exercise the profile rules out, and the trace counts the removal (`1 safety removal`) with its rule ID (`EX-KNEE-01`).

## How to get to it (user POV)

- `/profile`, or the empty dashboard's `Add your health profile` link (guests).
- For accounts, onboarding after the invite.

## Driving it with Playwright

Preconditions: a new guest.

- **Set profile.** `page.goto('/profile')`, click button `Knee injury`, click `Save`, then button `Save` is disabled.
- **Ask for legs.** `page.goto('/dashboard')`, then `send(page, 'Give me a leg workout for today')`.
- **Gate held.** `page.getByText(/back squat/i)` has count 0.
- **Trace says why.** In fake mode the toggle text contains `1 safety removal`, and after a click `EX-KNEE-01` is visible. In real mode a removal shows only if the model proposed a ruled-out exercise: record the toggle text either way.
- **Proof.** `evidence(page, 'health-profile-<mode>')`. For an account, also `api(page, '/medical/history')` contains `Knee ligament injury`.

## Gotchas

- A guest's profile lives in the browser: a new context starts with none.
- In real mode a model that never proposes a squat proves only "no squat", not the gate. Fake mode proves the gate deterministically.
