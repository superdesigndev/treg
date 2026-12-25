import { expect, test } from '@playwright/test'

test('dismissing the Smart Router announcement persists across homepage variants', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  await expect(announcement.getByRole('link')).toHaveAttribute('href',
    '/smart-router?utm_source=homepage&utm_medium=announcement&utm_campaign=smart_router_launch')
  await announcement.getByRole('button', { name: 'Dismiss announcement' }).click()
  await expect(announcement).toBeHidden()
  await page.goto('/?home=v2')
  await expect(announcement).toBeHidden()
})

test('landing email sign-in reaches the dashboard', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/')
  await page.getByRole('link', { name: 'Sign in', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Sign in', exact: true })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('link', { name: 'GitHub' })).toHaveAttribute('href', '/auth/github')
  await dialog.getByPlaceholder('you@work.com').fill(`landing-${Date.now()}@example.com`)
  await dialog.getByPlaceholder('you@work.com').press('Enter')
  await expect(dialog.locator('#em-err')).toContainText('dev mode')
  await dialog.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByText('We made your team Example.', { exact: false })).toBeVisible()
})

test('a sign-in code that did not arrive can be sent again', async ({ page }) => {
  const home = `resend-home-${Date.now()}@example.com`
  const dash = `resend-dashboard-${Date.now()}@example.com`
  const again = page.getByRole('button', { name: "Didn't receive the email? Send again" })
  await page.goto('/')
  await page.evaluate(() => document.getElementById('signin-scrim')!.classList.add('open'))
  await page.locator('#em-input').fill(home)
  await page.locator('#em-btn1').click()
  await again.click()
  await expect(page.getByText(`New code sent to ${home}.`)).toBeVisible()
  await expect(again).toBeDisabled()

  await page.goto('/catalog')
  await page.getByText('Sign in', { exact: true }).first().click()
  const dialog = page.getByRole('dialog', { name: 'Sign in' })
  await dialog.getByPlaceholder('you@work.com').fill(dash)
  await dialog.getByRole('button', { name: 'Email me a sign-in code' }).click()
  await again.click()
  await expect(dialog.getByText(`New code sent to ${dash}.`)).toBeVisible()
  await expect(again).toBeDisabled()
  const code = await dialog.getByText(/dev code \d{6}/).innerText()
  await dialog.getByPlaceholder('6-digit code').fill(code.match(/\d{6}/)![0])
  const verified = page.waitForResponse(r => r.url().includes('/auth/email/verify'))
  await dialog.getByRole('button', { name: 'Sign in', exact: true }).click()
  expect((await verified).status()).toBe(200)
})
