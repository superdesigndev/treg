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

test('X shows bookmark and DM access separately and offers one upgrade action', async ({ page }) => {
  await signIn(page, 'x-access')
  const read = ['tweet.read', 'users.read', 'offline.access']
  const write = [...read, 'tweet.write', 'bookmark.read', 'bookmark.write']
  const account = { kind: 'oauth', provider: 'x', health: 'ok', authorization_method: 'default' }
  await page.route(url => url.pathname === '/connections', route => route.fulfill(json([
    { ...account, id: 1, name: 'reader', scopes: read, capabilities: ['read'], missing_capabilities: ['messages', 'write'] },
    { ...account, id: 2, name: 'writer', scopes: write, capabilities: ['read', 'write'], missing_capabilities: ['messages'] },
    { ...account, id: 3, name: 'inbox', scopes: [...write, 'dm.read', 'dm.write'], capabilities: ['messages', 'read', 'write'], missing_capabilities: [] },
  ])))
  await page.goto('about:blank')
  await page.goto('/app/marketplace/x')
  const card = (name: string) => page.locator('.cn-card').filter({ hasText: name })
  await expect(card('writer')).toContainText('Read and write · Manage bookmarks')
  await expect(card('writer').getByRole('button', { name: 'Add DM access' })).toBeVisible()
  await expect(card('inbox')).toContainText('Read and write · Manage bookmarks · Read and send DMs')
  await expect(card('inbox')).not.toContainText('Read only')
  await card('reader').getByRole('button', { name: 'Add access', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('manage bookmarks. No DM access.')
  await expect(dialog.getByRole('button', { name: 'Choose' })).toHaveCount(2)
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await card('writer').getByRole('button', { name: 'Add DM access' }).click()
  await expect(dialog.getByRole('button', { name: 'Choose' })).toHaveCount(1)
  await expect(dialog).toContainText('read and send DMs')
})

test('YouTube retains the names and tooltip for both access upgrades', async ({ page }) => {
  await signIn(page, 'youtube-access')
  await page.route(url => url.pathname === '/connections', route => route.fulfill(json([{
    id: 1, name: 'channel', kind: 'oauth', provider: 'youtube', health: 'ok',
    capabilities: ['read'], missing_capabilities: ['manage', 'post'],
  }])))
  await page.goto('about:blank')
  await page.goto('/app/marketplace/youtube')
  const upgrade = page.locator('.cn-card').getByRole('button', { name: 'Add Full access + Read and publish', exact: true })
  await expect(upgrade).toHaveAttribute('title', 'Ask for manage, post as well')
})
