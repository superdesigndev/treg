import { expect, test } from '@playwright/test'
import { json, signIn } from './helpers'

test('sign in, switch pages, refresh and navigate back, asking for nothing that is not there', async ({ page }) => {
  const errors: string[] = [], missing: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('response', response => { if (response.status() === 404) missing.push(new URL(response.url()).pathname) })
  await signIn(page)
  const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
  for (const name of ['Getting started', 'Catalog', 'Connections', 'Your own tools', 'Activity', 'Team']) {
    await navigation.getByRole('button', { name, exact: true }).click()
    await expect(navigation.getByRole('button', { name, exact: true })).toHaveAttribute('aria-current', 'page')
  }
  await page.reload()
  await expect(navigation.getByRole('button', { name: 'Team', exact: true })).toHaveAttribute('aria-current', 'page')
  await page.goBack()
  await expect(navigation.getByRole('button', { name: 'Activity', exact: true })).toHaveAttribute('aria-current', 'page')
  await page.goForward()
  await expect(navigation.getByRole('button', { name: 'Team', exact: true })).toHaveAttribute('aria-current', 'page')
  await page.locator('.rd-account-menu summary').click()
  const menu = page.locator('.rd-account-menu')
  await menu.getByRole('button', { name: 'Review offers: on', exact: true }).click()
  await expect(menu.getByRole('button', { name: 'Review offers: off', exact: true })).toBeVisible()
  expect((await (await page.request.get('/auth/me')).json()).review_offers).toBe(false)
  await menu.getByRole('button', { name: 'Review offers: off', exact: true }).click()
  await expect(menu.getByRole('button', { name: 'Review offers: on', exact: true })).toBeVisible()
  await menu.getByRole('button', { name: 'Billing', exact: true }).click()
  await expect(page).toHaveURL(/#orgs\/billing$/)   // the Team page names its tab in the address
  const referral = page.getByRole('link', { name: 'Referral: Give $5, get $5, or become an affiliate partner', exact: true })
  await expect(referral).toHaveText('Referral')
  await referral.click()
  await expect(page).toHaveURL(/#referrals$/)
  // Every platform tile on the catalog asks for its logo.
  await page.goto('/catalog')
  await page.waitForLoadState('networkidle')
  expect(errors).toEqual([])
  expect(missing).toEqual([])
})

test('public catalog and shared deep links remain available without a session', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto('/catalog')
  await expect(page.locator('.pubnav')).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Primary navigation' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Start free', exact: true }).click()
  await expect(page.getByRole('dialog', { name: 'Sign in' })).toBeVisible()
  await page.goto('/catalog/google')
  await expect(page.locator('.pl-hero')).toBeVisible()
  await page.reload()
  await expect(page.locator('.pl-hero')).toBeVisible()
  // A comparison is its own URL: it survives a reload, and the breadcrumb leads back to the shelf.
  await page.locator('.pl-cmp').first().click()
  await expect(page).toHaveURL(/\/catalog\/google\/[^/]+$/)
  await expect(page.getByRole('table').getByRole('row').nth(1)).toBeVisible()
  await page.reload()
  await expect(page.getByRole('table').getByRole('row').nth(1)).toBeVisible()
  await page.getByRole('table').getByRole('row').nth(1).click()
  await expect(page.getByRole('complementary', { name: 'Tool details' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('complementary', { name: 'Tool details' })).toHaveCount(0)
  await page.locator('.pl-crumbs').getByRole('link', { name: /Google/ }).click()
  await expect(page).toHaveURL(/\/catalog\/google$/)
  await page.goto('/app/tools/shared-example')
  await expect(page.getByRole('heading', { name: /shared-example/ })).toBeVisible()
  await expect(page.getByRole('dialog', { name: 'Sign in' })).toBeVisible()
  expect(errors).toEqual([])
})

test('signed-out API Keys link stays in place through email sign-in', async ({ page }) => {
  await signIn(page, 'recover-keys')
  const { email } = await (await page.request.get('/auth/me')).json()
  // From /app the link below would only change the hash, and the open page's own requests race the logout.
  await page.goto('about:blank')
  expect((await page.request.post('/auth/logout')).ok()).toBeTruthy()
  await page.goto('/app#orgs/keys')
  const dialog = page.getByRole('dialog', { name: 'Sign in' })
  await expect(dialog).toBeVisible()
  await expect(page).toHaveURL(/\/app#orgs\/keys$/)
  await dialog.getByPlaceholder('you@work.com').fill(email)
  await dialog.getByRole('button', { name: 'Email me a sign-in code' }).click()
  const code = await dialog.getByText(/dev code \d{6}/).innerText()
  await dialog.getByPlaceholder('6-digit code').fill(code.match(/\d{6}/)![0])
  await dialog.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByPlaceholder('New key name')).toBeVisible()
  await expect(page).toHaveURL(/\/app#orgs\/keys$/)
})

test('Getting started shows admin enable failures and gives members a recovery message', async ({ page }) => {
  await signIn(page, 'disabled-key')
  const [team] = await (await page.request.get('/orgs')).json()
  await page.route('**/auth/cli-token', route => route.fulfill(json({
    org: team.slug, token: 'disabled-secret', default_key_id: 4, default_key_state: 'disabled',
  })))
  await page.route('**/api-keys/4/enable', route => route.fulfill({ status: 403, json: { detail: 'Permission denied' } }))
  await page.reload()
  const enable = page.getByRole('button', { name: 'Enable key' })
  await enable.click()
  await expect(page.locator('.rd-setup-panel').getByRole('alert')).toContainText('Permission denied')
  await page.route('**/orgs', route => route.fulfill(json([{ ...team, role: 'member' }])))
  await page.reload()
  await expect(page.getByText(/ask a team admin to enable it/i)).toBeVisible()
  await expect(enable).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Show key' })).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText('disabled-secret')
})

test('company sign-in preserves the selected tab through a pending SSO link, once', async ({ page }) => {
  await signIn(page, 'sso-return')
  await page.goto('/app#orgs/keys')
  await page.route('**/auth/me', route => route.fulfill({ status: 401, json: {} }), { times: 1 })
  await page.route('**/auth/sso/discover', route => route.fulfill(json({ teams: [{ slug: 'work' }] })))
  let hops = 0
  await page.route('**/auth/sso/work/start', async route => {
    hops++
    await route.fulfill({ status: 302, headers: { location: '/app' } })
  })
  await page.reload()
  const dialog = page.getByRole('dialog', { name: 'Sign in' })
  await dialog.getByRole('button', { name: 'Company SSO' }).click()
  await dialog.getByPlaceholder('you@work.com').fill('member@example.com')
  await page.evaluate(() => sessionStorage.setItem('treg-pending-sso', 'work'))
  await dialog.getByRole('button', { name: 'Continue with SSO' }).click()
  await expect(page.getByPlaceholder('New key name')).toBeVisible()
  await expect(page).toHaveURL(/\/app#orgs\/keys$/)
  expect(hops).toBe(2)
  expect(await page.evaluate(() => sessionStorage.getItem('treg-next'))).toBeNull()
  await page.goto('/app')
  await expect(page).toHaveURL(/\/app#start$/)
})

test('Activity shows catalog branding and leaves a team tool with the same name alone', async ({ page }) => {
  await signIn(page)
  const call = { source: 'call', tool_name: 'branddev.web.scrape', method: 'POST', status_code: 200,
    user_email: 'tester@example.com', created_at: new Date().toISOString() }
  await page.route('**/activity?*', route => route.fulfill(json({ next: null, rows: [
    { ...call, id: 2, endpoint_id: call.tool_name, catalog_tool: {
      id: 'contextdev.web.scrape', provider: 'Context', name: 'Scrape a web page', logo: 'branddev' } },
    { ...call, id: 1 },
  ] })))
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Activity' }).click()
  const catalog = page.locator('.act-catalog')
  await expect(catalog).toHaveAttribute('title', 'contextdev.web.scrape')
  await expect(catalog).toContainText('Context · Scrape a web page')
  await expect(catalog.locator('img')).toBeVisible()
  await expect.poll(() => catalog.locator('img').evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0)
  await expect(page.locator('.act-tool', { hasText: 'branddev.web.scrape' })).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(catalog).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.route('**/calls/2/result', route => route.fulfill(json({ endpoint_id: call.tool_name, provider: 'branddev' })))
  await catalog.click()
  const details = page.getByRole('dialog', { name: 'contextdev.web.scrape' })
  await expect(details).toContainText('Context')
  await expect(details).toContainText('branddev.web.scrape')
})
