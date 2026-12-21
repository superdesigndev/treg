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
