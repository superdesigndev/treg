import { expect, test } from '@playwright/test'

const entry = (url: URL) => /^\/app\/ui\/assets\/index-.*\.js$/.test(url.pathname)

test('the dashboard opens by itself after its script was missing once', async ({ page }) => {
  let asked = 0
  await page.route(entry, route => asked++ ? route.continue() : route.fulfill({ status: 404 }))
  await page.goto('/app')
  // A signed-out visit to /app is sent to the landing page once the app runs.
  await expect(page).toHaveURL('/', { timeout: 15000 })
  expect(asked).toBe(2)
  expect(await page.evaluate(() => sessionStorage.getItem('treg-load-retry'))).toBeNull()
})

for (const [kind, file] of [['script', entry], ['stylesheet', (url: URL) => /^\/app\/ui\/assets\/index-.*\.css$/.test(url.pathname)]] as const) {
  test(`a ${kind} that stays missing is asked for four times, then left alone`, async ({ page }) => {
    let asked = 0
    await page.clock.install()
    await page.route(file, route => { asked++; return route.fulfill({ status: 404 }) })
    await page.goto('/catalog')
    for (const want of [2, 3, 4]) {
      await page.clock.runFor(10000)
      await expect.poll(() => asked).toBe(want)
      await page.waitForLoadState('load')
    }
    await page.clock.runFor(60000)
    await page.waitForTimeout(500)
    expect(asked).toBe(4)
  })
}
