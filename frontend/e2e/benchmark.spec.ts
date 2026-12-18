import { execFileSync } from 'node:child_process'
import { expect, test } from '@playwright/test'

test('comparison scores cannot add navigation targets to the tray', async ({ page }) => {
  // Benchmark routes are hosted-only. Serve the real board markup on the disposable test server.
  const html = execFileSync('uv', ['run', '--frozen', 'python', '-c',
    'from treg.routers.benchmark import _render; print(_render("board", "work-email"))',
  ], { encoding: 'utf8' })
  const payload = html.split('id="pair-data">')[1].split('</script>')[0]
  const data = JSON.parse(payload)
  const current = data.boards[0]
  const unlisted = ['https://example.org/', '/benchmark/work-email?input=unknown']
  for (const href of unlisted) {
    data.boards.push({ ...current, href })
  }
  await page.route('https://**', route => route.abort())
  await page.route('**/benchmark/work-email', route => route.fulfill({
    contentType: 'text/html', body: html.replace(payload, () => JSON.stringify(data)),
  }))
  await page.goto('/benchmark/work-email')
  await page.locator('.pair-trigger').click()
  const vendors = page.locator('.tbl .row:visible .pair-check')
  await vendors.nth(0).click()
  await vendors.nth(1).click()
  await page.locator('.pair-go').click()
  const results = page.locator('.pair-results a')
  await expect(results.first()).toHaveAttribute('href', current.href)
  const links = await results.evaluateAll(rows => rows.map(row => row.getAttribute('href')))
  for (const href of unlisted) expect(links).not.toContain(href)
})
