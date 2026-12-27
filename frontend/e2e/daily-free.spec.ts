import { expect, test } from '@playwright/test'
import { signIn } from './helpers'

// The shelf is fetched before the session resolves, so its first answer is a stranger's. A
// signed-in team still sees its own calls left once the session is known.
test('a signed-in team opening a comparison directly sees its own free calls left', async ({ page }) => {
  await signIn(page, 'daily-free')
  await page.route(url => url.pathname === '/catalog/platforms/people', async route => {
    const team = route.request().headers()['x-treg-org']
    const body = await (await route.fetch()).json()
    for (const d of body.domains) for (const row of d.rows) for (const e of row.endpoints)
      if (e.id === 'treg.people.email.find')
        e.daily_free = { left: team ? 29 : null, limit: team ? 30 : null, sponsored_by: null, call_max_usd: 0.01,
                         call_template: e.call_template.replace('treg.people.email.find', 'treg.people.email.find:free') }
    await route.fulfill({ json: body })
  })
  await page.goto('about:blank')
  await page.goto('/app#platform/people/email.find')
  const card = page.locator('.pl-autocard')
  await expect(card).toContainText('29 of 30 left today')
  await expect(card.locator('.pl-code')).toContainText('treg.people.email.find:free')
})
