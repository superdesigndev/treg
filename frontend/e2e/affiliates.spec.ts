import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

test('the affiliate kit rejects markup instead of turning it into a partner slug', async ({ page }) => {
  // The HTML route is hosted-only. The local server serves the real scripts and assets.
  const path = fileURLToPath(new URL('../../src/treg/web/affiliates.html', import.meta.url))
  await page.route('**/affiliates', route => route.fulfill({ path }))
  await page.goto('/affiliates')

  const input = page.locator('#slug')
  const link = page.locator('#full-link')
  const help = page.locator('#slug-help')
  const hint = await help.innerText()
  const fallback = 'https://go.treg.to/yourname'

  await input.fill('  partner_1  ')
  await expect(link).toHaveText('https://go.treg.to/partner_1')
  for (const raw of ['<script>alert(1)</script>', '<scr<script>ipt>', 'a<b', 'a>b', 'partner?x=<tag>']) {
    await input.fill(raw)
    await expect(link).toHaveText(fallback)
    await expect(help).toContainText('no usable slug')
  }

  await input.fill('')
  await expect(link).toHaveText(fallback)
  await expect(help).toHaveText(hint)

  await input.fill('https://go.treg.to/my-partner?utm_content=test#kit')
  await expect(link).toHaveText('https://go.treg.to/my-partner')
  await expect(help).toHaveText(hint)
})
