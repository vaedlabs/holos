// coach-chat: a guest asks for a workout and the exercise coach answers, with the trace of how.
const { expect, test } = require('@playwright/test')

const { evidence, guest, send, state } = require('./holos.cjs')

test('a guest asks for a workout and the exercise coach answers', async ({ page }) => {
  await guest(page)
  await send(page, 'Give me a 20 minute bodyweight workout I can do at home today')

  const coach = page.getByRole('region', { name: 'Exercise coach' })
  expect(await coach.count(), 'an Exercise coach answer').toBeGreaterThan(0)
  expect((await coach.last().innerText()).trim().length).toBeGreaterThan(40)
  const trace = page.getByRole('button', { name: /How this answer was made/ })
  expect(await trace.count(), 'the trace toggle').toBe(1)
  expect(await page.getByText("Couldn't answer this time").count()).toBe(0)
  await trace.click() // open in the evidence: which coach ran, what the gate checked
  await evidence(page, `coach-chat-${state.mode}`)
})
