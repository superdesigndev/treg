import { expect, test } from '@playwright/test'

test('dismissing the Smart Router announcement persists across homepage variants', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  await expect(announcement.getByRole('link')).toHaveAttribute('href',
    '/smart-router?utm_source=homepage&utm_medium=announcement&utm_campaign=smart_router_launch')
  await announcement.getByRole('button', { name: 'Dismiss announcement' }).click()
  await expect(announcement).toBeHidden()
  expect(await page.evaluate(() => localStorage.getItem('treg_launch_bar_dismissed_smart_router'))).toBe('1')
  await page.goto('/?home=v2')
  await expect(announcement).toBeHidden()
  await page.goto('/tutorial')
  await expect(announcement).toBeInViewport()
})

test('dismissing the docs move leaves Smart Router visible', async ({ page }) => {
  await page.goto('/tutorial')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  await expect(announcement).toBeInViewport({ ratio: 1 })
  await announcement.getByRole('button', { name: 'Dismiss announcement' }).click()
  await expect(announcement).toBeHidden()
  await page.reload()
  await expect(announcement).toBeHidden()
  await page.goto('/?home=control')
  await expect(announcement.getByRole('link', { name: /Treg Smart Router/ })).toBeVisible()
})

test('the dark tutorial announcement has a divider and a single keyboard focus ring', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('treg-theme', 'dark'))
  await page.goto('/tutorial')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  await expect.soft(announcement).toHaveCSS('border-bottom-style', 'solid')
  await expect.soft(announcement).toHaveCSS('border-bottom-width', '1px')
  await expect(announcement).toHaveCSS('height', '42px')
  for (const control of [announcement.getByRole('link'), announcement.getByRole('button')]) {
    await page.keyboard.press('Tab')
    await expect(control).toBeFocused()
    await expect(control).toHaveCSS('outline-style', 'solid')
    await expect.soft(control).toHaveCSS('box-shadow', 'none')
  }
})

test('the mobile announcement has a separate 44px dismiss target', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/tutorial')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  const link = (await announcement.getByRole('link').boundingBox())!
  const dismiss = (await announcement.getByRole('button').boundingBox())!
  expect.soft(dismiss.width).toBeGreaterThanOrEqual(44)
  expect.soft(dismiss.height).toBeGreaterThanOrEqual(44)
  expect(link.x + link.width).toBeLessThan(dismiss.x)
  expect(dismiss.x + dismiss.width).toBeLessThanOrEqual(390)
})

test('an announcement can still be dismissed when storage is blocked', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('Blocked', 'SecurityError') } })
  })
  await page.goto('/tutorial')
  const announcement = page.getByRole('complementary', { name: 'Announcement' })
  await announcement.getByRole('button', { name: 'Dismiss announcement' }).click()
  await expect(announcement).toBeHidden()
  expect(await page.pageErrors()).toEqual([])
  await page.reload()
  await expect(announcement).toBeVisible()
  expect(await page.pageErrors()).toEqual([])
})

test('the announcement script is safe on a page without an announcement', async ({ page, baseURL }) => {
  await page.addScriptTag({ url: new URL('/media/landing/launch-bar.js', baseURL).href })
  expect(await page.pageErrors()).toEqual([])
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
  await page.clock.install()
  const waiting = page.getByRole('button', { name: /^Send again in \d+s$/ })
  await page.goto('/')
  await page.evaluate(() => document.getElementById('signin-scrim')!.classList.add('open'))
  await page.locator('#em-input').fill(`typo-${home}`)
  await page.locator('#em-btn1').click()
  await page.getByRole('button', { name: 'Change email' }).click()
  await expect(page.locator('#em-code')).toBeHidden()
  await page.locator('#em-input').fill(home)
  await page.locator('#em-btn1').click()
  await expect(page.getByText(`Code sent to ${home}`)).toBeVisible()
  await expect(waiting).toBeDisabled()
  await page.clock.fastForward(31000)
  await again.click()
  await expect(page.getByText('New code sent.')).toBeVisible()
  await expect(waiting).toBeDisabled()

  await page.goto('/catalog')
  await page.getByText('Sign in', { exact: true }).first().click()
  const dialog = page.getByRole('dialog', { name: 'Sign in' })
  await dialog.getByPlaceholder('you@work.com').fill(dash)
  await dialog.getByRole('button', { name: 'Email me a sign-in code' }).click()
  await expect(waiting).toBeDisabled()
  await page.clock.fastForward(31000)
  await again.click()
  await expect(dialog.getByText(`New code sent to ${dash}.`)).toBeVisible()
  await expect(waiting).toBeDisabled()
  const code = await dialog.getByText(/dev code \d{6}/).innerText()
  await dialog.getByPlaceholder('6-digit code').fill(code.match(/\d{6}/)![0])
  const verified = page.waitForResponse(r => r.url().includes('/auth/email/verify'))
  await dialog.getByRole('button', { name: 'Sign in', exact: true }).click()
  expect((await verified).status()).toBe(200)
})
