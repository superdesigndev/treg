import { expect, test } from '@playwright/test'
import { json, signIn } from './helpers'

test('a failed dashboard sign-out keeps the session, the team and the control', async ({ page }) => {
  await signIn(page, 'signout', 'Sign-out team')
  await page.goto('/app#orgs/keys')
  await expect(page.getByPlaceholder('New key name')).toBeVisible()
  const active = await page.evaluate(() => localStorage.getItem('treg-active'))
  expect(active).toBeTruthy()

  await page.route('**/auth/logout', route => route.fulfill({ status: 500, body: 'unavailable' }))
  await page.locator('summary[aria-label^="Account:"]').click()
  await page.getByRole('button', { name: 'Sign out', exact: true }).click()
  await expect(page.getByText('Sign-out failed - you are still signed in. Try again.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Sign out', exact: true })).toBeVisible()
  expect(await page.evaluate(() => localStorage.getItem('treg-active'))).toBe(active)

  await page.unroute('**/auth/logout')
  const signedOut = page.waitForResponse(r => r.url().endsWith('/auth/logout'))
  await page.getByRole('button', { name: 'Sign out', exact: true }).click()
  expect((await signedOut).status()).toBe(200)
  await expect(page).toHaveURL('/')
  await expect(page.getByRole('link', { name: 'Sign in', exact: true })).toBeVisible()
  expect((await page.context().request.get('/auth/me')).status()).toBe(401)
})

test('a failed Follower Analysis sign-out stays signed in and offers a retry', async ({ page }) => {
  await page.route('**/auth/me', route => route.fulfill(json({ email: 'reader@example.com' })))
  await page.route('**/orgs', route => route.fulfill(json([{ slug: 'reader-team', org_id: 1, name: 'Reader team' }])))
  await page.route('**/orgs/1/balance**', route => route.fulfill(json({ balance_micro: 5_000_000 })))
  await page.route('**/auth/logout', route => route.fulfill({ status: 500, body: 'unavailable' }))
  await page.goto('/follower-analysis')

  await page.getByRole('button', { name: 'Sign out', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Sign-out failed · retry' })).toBeEnabled()
  await expect(page.getByRole('button', { name: /^Sign up/ })).toHaveCount(0)

  await page.unroute('**/auth/logout')
  await page.route('**/auth/logout', route => route.fulfill(json({ ok: true })))
  await page.getByRole('button', { name: 'Sign-out failed · retry' }).click()
  await expect(page.getByRole('button', { name: /^Sign up/ })).toBeVisible()
})
