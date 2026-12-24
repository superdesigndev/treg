import { expect, test, type Page } from '@playwright/test'
import { fitsWidth, json, signIn } from './helpers'

const TOOL = 'tikhub.tiktok.user.profile'
const status = (page: Page) => page.locator('.rd-agent-status')
const dialog = (page: Page) => page.getByRole('dialog', { name: `Try “${TOOL}”` })

async function openExample(page: Page) {
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Getting started', exact: true }).click()
  await expect(status(page)).toContainText('Waiting for your agent')
  await expect(status(page).getByRole('button')).toHaveCount(0)   // the live region announces status only
  await page.getByRole('button', { name: 'Run a first call here' }).click()
  await expect(dialog(page)).toBeVisible()
}

test('Getting started copies the setup with the team and the key, masked until shown', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await signIn(page, 'setup-line')
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Getting started', exact: true }).click()
  const setup = page.locator('.rd-setup-panel').filter({ hasText: "In your agent's chat, send:" })
  await expect(setup.locator('pre')).toContainText(/with team \S+ token: \S+•{16}/)
  await setup.getByRole('button', { name: 'Copy', exact: true }).click()
  const copied = await page.evaluate(() => navigator.clipboard.readText())
  expect(copied).toMatch(/^set up treg — \S+\/llms\.txt\n\nwith team \S+ token: [^\s•]+$/)
  await page.getByRole('button', { name: 'Show key' }).click()
  await expect(setup.locator('pre')).toHaveText(copied)
})

test('a first call from the browser names its price, runs, and the page says it was made', async ({ page }) => {
  let called = false
  await page.route('**/orgs/*/first-call', route => route.fulfill(json({ connected: called,
    first_call: called ? { tool: TOOL, at: '2026-12-01T00:00:00' } : null })))
  await page.route(`**/catalog/endpoints/${TOOL}/access`, route => route.fulfill(json({ tier: 'platform', estimated_cost_micro: 1000 })))
  await page.route(`**/call/${TOOL}?*`, route => { called = true; return route.fulfill(json({ nickname: 'TikTok' })) })
  await signIn(page, 'first-call')
  await openExample(page)
  await expect(dialog(page)).toContainText('Price: $0.001')
  await expect(dialog(page)).toContainText('Add credit before you run it')   // this server grants no signup credit
  expect(called).toBe(false)
  await dialog(page).getByRole('button', { name: '❯ Run' }).click()
  await expect(dialog(page)).toContainText('The call ran.')
  await dialog(page).getByRole('button', { name: 'Close' }).click()
  await expect(status(page)).toContainText(`First call made: ${TOOL}`)
  await expect(page.getByRole('button', { name: 'Run a first call here' })).toHaveCount(0)
})

test('a refused first call says what to do next, and an unserved one offers no Run', async ({ page }) => {
  let refusal: object = { error: 'insufficient_balance' }
  let access: object = { tier: 'platform', estimated_cost_micro: 1000 }
  await page.route(`**/catalog/endpoints/${TOOL}/access`, route => route.fulfill(json(access)))
  await page.route(`**/call/${TOOL}?*`, route => route.fulfill({ ...json({ detail: refusal }), status: 402 }))
  await signIn(page, 'first-refused')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/app#start')
  await page.reload()
  await page.getByRole('button', { name: 'Run a first call here' }).click()
  await dialog(page).getByRole('button', { name: '❯ Run' }).click()
  await expect(dialog(page)).toContainText('so it did not run')
  expect(await fitsWidth(page)).toBe(true)
  refusal = { error: 'route_max_cost', message: 'over the ceiling' }
  await dialog(page).getByRole('button', { name: '❯ Run' }).click()
  await expect(dialog(page)).toContainText('The call did not work. over the ceiling')
  await expect(dialog(page)).not.toContainText('so it did not run')
  refusal = { error: 'insufficient_balance' }
  await dialog(page).getByRole('button', { name: '❯ Run' }).click()
  await dialog(page).getByRole('button', { name: 'Add credit' }).click()
  await expect(page).toHaveURL(/#orgs\/billing$/)

  access = { tier: 'restricted', detail: 'your access is restricted, ask an admin' }
  await page.goto('/app#start')
  await page.reload()
  await page.getByRole('button', { name: 'Run a first call here' }).click()
  await expect(dialog(page)).toContainText('your access is restricted, ask an admin')
  await expect(dialog(page).getByRole('button', { name: 'Bring your own key' })).toHaveCount(0)

  access = { tier: 'none', detail: 'no key' }
  await page.goto('/app#start')
  await page.reload()
  await page.getByRole('button', { name: 'Run a first call here' }).click()
  await expect(dialog(page)).toContainText('This endpoint needs a key.')
  await expect(dialog(page).getByRole('button', { name: '❯ Run' })).toHaveCount(0)
})
