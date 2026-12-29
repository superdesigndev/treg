import { expect, test } from '@playwright/test'
import { fitsWidth, json, signIn } from './helpers'

test('review duplicate handles and target the failing grant without disconnecting it', async ({ page }) => {
  await signIn(page, 'social-connections')
  const account = {
    kind: 'oauth', provider: 'x', authorization_method: 'default', resource_ref: '42',
    account_handle: 'team_account', resource_name: 'team_account', health: 'ok', scopes: ['tweet.read'],
    capabilities: ['read'], missing_capabilities: ['write', 'messages'],
  }
  await page.route(url => url.pathname === '/connections', route => route.fulfill(json([
    { ...account, name: 'work', id: 7 },
    { ...account, name: 'work-2', id: 8, last_error: 'token endpoint answered 400' },
  ])))
  await page.route(url => url.pathname === '/oauth/start', route => route.fulfill({ status: 409, json: { detail: 'Stopped before consent' } }))
  await page.goto('about:blank')
  await page.goto('/app#connections')
  const card = page.locator('.cn-card').filter({ hasText: 'Renewal failed' })
  await expect(card.getByText(/@team_account/)).toBeVisible()
  await card.getByText('Review 1 other connection for this account').click()
  await expect(card.getByText(/Disconnecting work-2 removes its tool/)).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await fitsWidth(page)).toBe(true)
  const start = page.waitForRequest(url => url.url().endsWith('/oauth/start'))
  await card.getByRole('button', { name: 'Reconnect' }).click()
  expect((await start).postDataJSON()).toMatchObject({ provider: 'x', connection_id: 8, capability: 'read' })
})

for (const separate of [false, true]) {
  test(`shared Google resource offers ${separate ? 'a separate login' : 'targeted renewal'} before consent`, async ({ page }) => {
    await signIn(page, 'oauth-choice-' + separate)
    await page.route(url => url.pathname === '/oauth/start', route => {
      if (route.request().headers()['x-treg-check-connections'] === '1') {
        return route.fulfill(json({
          capability: 'read',
          existing_connections: [
            { id: 3, name: 'blog', resource_name: 'Blog', keeps_access: true },
            { id: 4, name: 'admin', keeps_access: false },
          ],
        }))
      }
      return route.fulfill({ status: 409, json: { detail: 'Stopped before consent' } })
    })
    await page.route(url => url.pathname === '/oauth/providers', route => route.fulfill(json([{
      service: 'google-analytics', display_name: 'Google Analytics', configured: true,
      category: 'SEO', auth_kind: 'oauth', capabilities: ['read'], default_capability: 'read',
    }])))
    await page.goto('about:blank')
    await page.goto('/app#connections')
    await page.locator('#prov-google-analytics button').click()
    const dialog = page.getByRole('dialog', { name: /Reconnect Google Analytics/ })
    await expect(dialog.getByRole('button', { name: 'Reconnect admin' })).toBeDisabled()
    const start = page.waitForRequest(req => req.url().endsWith('/oauth/start'))
    await dialog.getByRole('button', { name: separate ? /Add a separate/ : /Reconnect blog/ }).click()
    expect((await start).postDataJSON()).toEqual({
      provider: 'google-analytics', capability: 'read', connection_id: separate ? null : 3,
    })
  })
}
