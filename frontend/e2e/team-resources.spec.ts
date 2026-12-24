import { expect, test } from '@playwright/test'
import { fitsWidth, json, signIn } from './helpers'

// A number the team bought on treg's key shows its phone number, renewal date and inbound credit,
// and says so when either needs the team's attention.
test('team resources show each number with its renewal and inbound credit', async ({ page }) => {
  await signIn(page, 'team-resources')
  const resource = (id: number, upstream: string) => ({
    id, provider: 'agentline', kind: 'number', upstream_id: upstream, display_name: '', created_by: 'me@example.com',
    source_call_id: 'c', status: 'active', created_at: '2026-12-21T13:22:34', updated_at: null, deleted_at: null,
  })
  await page.route(url => /\/orgs\/\d+\/provider-resources$/.test(url.pathname), route =>
    route.fulfill(json([resource(1, 'num_due'), resource(2, 'num_gone')])))
  await page.route(url => /\/orgs\/\d+\/provider-resources\/status$/.test(url.pathname), route =>
    route.fulfill(json([
      { id: 1, name: '+12015550100', expires_at: '2027-01-20T13:22:34Z', expires_label: 'Renews', balance: '0.05',
        balance_total: '5.00', currency: 'USD', balance_label: 'Inbound credit', error: null, alerts: [
          { level: 'warn', text: 'Renews in 2 days' },
          { level: 'danger', text: 'Inbound credit: used up, incoming calls are blocked' }] },
      { id: 2, error: 'not found at the provider' },
    ])))
  await page.goto('about:blank')
  await page.goto('/app#resources')

  const due = page.getByRole('row', { name: /num_due/ })
  await expect(due).toContainText('+12015550100')
  await expect(due).toContainText('Renews Jan 20, 2027')
  await expect(due).toContainText('Inbound credit $0.05 of $5.00')
  await expect(due.locator('.badge.warn')).toHaveText('Renews in 2 days')
  await expect(due.locator('.badge.invalid')).toHaveText('Inbound credit: used up, incoming calls are blocked')
  const gone = page.getByRole('row', { name: /num_gone/ })
  await expect(gone).toContainText('Untitled resource')
  await expect(gone).toContainText('Status unavailable: not found at the provider')
  expect(await fitsWidth(page)).toBe(true)
})

// A sandbox ends by itself, so its row counts down, offers more time, and leaves the list once over.
test('team resources show a sandbox with its time left and let the team extend or destroy it', async ({ page }) => {
  await signIn(page, 'team-resources-sandbox')
  const at = (minutes: number) => new Date(Date.now() + minutes * 60_000).toISOString()
  const sandbox = (id: number, name: string, over: object = {}) => ({
    id, provider: 'computesdk', kind: 'sandbox', upstream_id: `sbx_${id}`, display_name: name, created_by: 'me@example.com',
    source_call_id: 'c', status: 'active', created_at: '2026-12-23T10:00:00', updated_at: null, deleted_at: null,
    state: 'running', expires_at: at(42.5), seconds_left: 2550, paid_micro: 43500,
    details: { runs_on: 'e2b', size: 'small', cpus: 1, memory_mb: 2048, lifetime_ms: 3600000 }, ...over,
  })
  await page.route(url => /\/orgs\/\d+\/provider-resources$/.test(url.pathname), route =>
    route.fulfill(json([sandbox(1, 'nightly tests'), sandbox(2, 'old build', { state: 'ended', expires_at: at(-90) })])))
  await page.route(url => /\/orgs\/\d+\/provider-resources\/status$/.test(url.pathname), route => route.fulfill(json([])))
  let extended = ''
  await page.route(url => url.pathname === '/call/computesdk.sandboxes.extend', route => {
    extended = route.request().postData() || ''
    return route.fulfill(json({}))
  })
  await page.goto('about:blank')
  await page.goto('/app#resources')

  const running = page.getByRole('row', { name: /sbx_1/ })
  await expect(running).toContainText('Ends in 42 min')
  await expect(running).toContainText('small · 1 vCPU, 2 GB')
  await expect(running).toContainText('runs on e2b')
  await expect(page.getByRole('row', { name: /sbx_2/ })).toHaveCount(0)
  await page.getByLabel('Show ended (1)').check()
  const ended = page.getByRole('row', { name: /sbx_2/ })
  await expect(ended).toContainText('Ended')
  await expect(ended.getByRole('button', { name: 'Destroy' })).toHaveCount(0)
  expect(await fitsWidth(page)).toBe(true)

  await running.getByRole('button', { name: 'Extend' }).click()
  await page.getByLabel(/Time to add/).selectOption({ label: '1 hour' })
  await page.getByRole('button', { name: 'Add time' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(JSON.parse(extended)).toEqual({ timeoutMs: 7200000 })

  await running.getByRole('button', { name: 'Destroy' }).click()
  await expect(page.getByRole('dialog')).toContainText('not refunded')
})
