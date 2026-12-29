import { expect, test } from '@playwright/test'
import { fitsWidth, signIn } from './helpers'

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

test('the header keeps the balance and free count together and discloses the daily limit', async ({ page }) => {
  await page.route(url => url.pathname === '/meta', async route => {
    const meta = await (await route.fetch()).json()
    await route.fulfill({ json: { ...meta, daily_free: true } })
  })
  let calls: { left: number, limit: number, unavailable_until?: string } | null = { left: 1, limit: 50 }
  await page.route(url => url.pathname === '/catalog/daily-free', route => route.fulfill({ json: calls ?? {} }))
  await page.route(url => url.pathname === '/billing', async route =>
    route.fulfill({ json: { ...await (await route.fetch()).json(), configured: true } }))
  await signIn(page, 'wallet')
  await page.setViewportSize({ width: 340, height: 760 })
  const header = page.getByRole('banner')
  const button = header.getByRole('button', { name: /Balance .*1 free call left today/ })
  await expect(button).toContainText('1 free')
  await expect(button.getByText(/^\$/)).toBeVisible()
  await button.press('Enter')
  const meter = header.getByRole('meter', { name: 'Free calls left today' })
  await expect(meter).toHaveAttribute('aria-valuenow', '1')
  await expect(meter).toHaveAttribute('aria-valuemax', '50')
  await expect(header.getByText(/00:00 UTC/)).toBeVisible()
  expect(await fitsWidth(page)).toBe(true)
  await page.keyboard.press('Tab')
  await expect(header.getByRole('button', { name: /Paid balance .*Top up/ })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(button).toBeFocused()
  await expect(button).toHaveAttribute('aria-expanded', 'false')
  await expect(meter).toBeHidden()

  await button.click()
  await header.getByText('Paid balance').click()
  await expect(page.getByRole('dialog', { name: 'Top up credits' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(meter).toBeHidden()

  calls = { left: 23, limit: 50, unavailable_until: '2030-01-01T15:00:00Z' }
  await button.press('Space')
  await expect(meter).toHaveAttribute('aria-valuenow', '23')
  await expect(header.getByText(/Paused until 15:00 UTC/)).toBeVisible()
  await page.mouse.click(4, 4)
  await expect(meter).toBeHidden()

  calls = { left: 0, limit: 50 }
  await header.getByRole('button', { name: /23 free calls/ }).click()
  await expect(meter).toHaveAttribute('aria-valuenow', '0')
  const empty = header.getByRole('button', { name: /0 free calls left today/ })
  await empty.click()
  await expect(meter).toBeHidden()
  calls = null
  await empty.click()
  await expect(header.getByRole('button', { name: /free calls every day/ })).toBeVisible()
  await expect(meter).toBeHidden()
})

test('welcome shows the daily limit when it arrives without moving the agent picker', async ({ page }) => {
  await signIn(page, 'welcome-calls')
  await page.route(url => url.pathname === '/meta', async route => {
    const meta = await (await route.fetch()).json()
    await route.fulfill({ json: { ...meta, daily_free: true, promo_grant_micro: 1000000 } })
  })
  await page.route(url => url.pathname === '/billing', async route => {
    const billing = await (await route.fetch()).json()
    await route.fulfill({ json: { ...billing, balance_micro: 1000000 } })
  })
  let release!: () => void
  const ready = new Promise<void>(resolve => { release = resolve })
  await page.route(url => url.pathname === '/catalog/daily-free', async route => {
    await ready
    await route.fulfill({ json: { left: 6, limit: 400 } })
  })
  await page.setViewportSize({ width: 340, height: 700 })
  await page.goto('/app?welcome=1')
  const welcome = page.getByRole('dialog', { name: 'Set up your team' })
  const agent = welcome.getByRole('button', { name: 'Codex', exact: true })
  const next = welcome.getByRole('button', { name: /Next/ })
  await expect(welcome).toContainText('$1.00')
  await agent.click()
  await expect(agent).toHaveAttribute('aria-pressed', 'true')
  const positions = () => Promise.all([agent.boundingBox(), next.boundingBox()])
  const before = await positions()
  release()
  await expect(welcome.getByText('400', { exact: true })).toBeVisible()
  await expect(welcome.getByText(/free calls a day/i)).toBeVisible()
  expect(await positions()).toEqual(before)
  await welcome.getByRole('button', { name: 'How free calls work' }).press('Enter')
  await expect(welcome.getByText(':free', { exact: true })).toBeVisible()
  await expect(welcome.getByText(/00:00 UTC/)).toBeVisible()
  expect(await positions()).toEqual(before)
  expect(await fitsWidth(page)).toBe(true)
  await welcome.getByRole('button', { name: 'Show amounts' }).click()
  await next.click()
  await expect(agent).toBeHidden()
  await next.click()
  const landed = page.evaluate(() => new Promise<number>(resolve => {
    const look = () => {
      const moving = document.getAnimations().filter(a => a.id === 'collect').length
      if (moving) resolve(moving)
      else requestAnimationFrame(look)
    }
    look()
  }))
  await welcome.getByRole('link', { name: 'Skip' }).click()
  expect(await landed).toBe(35)
})

test('the count refreshes after the midnight refill, spread out, and only in a visible tab', async ({ page }) => {
  await signIn(page, 'refill')
  await page.route(url => url.pathname === '/meta', async route =>
    route.fulfill({ json: { ...await (await route.fetch()).json(), daily_free: true } }))
  let left = 3, asked = 0
  await page.route(url => url.pathname === '/catalog/daily-free', route => {
    asked += 1
    return route.fulfill({ json: { left, limit: 50 } })
  })
  await page.clock.install({ time: new Date('2030-01-01T23:59:00Z') })
  await page.goto('/app')
  const count = (n: number) => page.getByRole('button', { name: new RegExp(`${n} free calls left today`) })
  await expect(count(3)).toBeVisible()
  left = 50
  const before = asked
  await page.clock.pauseAt(new Date('2030-01-02T00:00:02Z'))
  expect(asked).toBe(before)
  await page.clock.pauseAt(new Date('2030-01-02T00:01:00Z'))
  await expect(count(50)).toBeVisible()

  await page.evaluate(() => Object.defineProperty(document, 'hidden', { value: true, configurable: true }))
  const hidden = asked
  await page.clock.fastForward(24 * 60 * 60_000)
  expect(asked).toBe(hidden)
  await page.unrouteAll({ behavior: 'ignoreErrors' })
})

test("a late count for one team never shows on the next team", async ({ page }) => {
  await signIn(page, 'two-teams')
  const slug = await page.evaluate(async () => {
    const [mine] = await fetch('/orgs').then(r => r.json())
    await fetch('/orgs', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ name: 'Second team' }) })
    localStorage.setItem('treg-active', mine.slug)
    return mine.slug
  })
  await page.route(url => url.pathname === '/meta', async route =>
    route.fulfill({ json: { ...await (await route.fetch()).json(), daily_free: true } }))
  let hold: Promise<void> | null = null, late: Promise<void> = Promise.resolve()
  await page.route(url => url.pathname === '/catalog/daily-free', async route => {
    const mine = route.request().headers()['x-treg-org'] === slug
    if (mine && hold) await hold
    const sent = route.fulfill({ json: { left: mine ? 30 : 40, limit: 50 } })
    if (mine && hold) late = sent
    await sent
  })
  await page.goto('/app')
  const wallet = page.getByRole('button', { name: /free calls left today/ })
  await expect(wallet).toContainText('30 free')
  let release!: () => void
  hold = new Promise<void>(resolve => { release = resolve })
  await wallet.click()
  await page.getByRole('button', { name: 'Teams' }).click()
  await page.getByRole('button', { name: 'Switch', exact: true }).click()
  await expect(wallet).toContainText('40 free')
  const answered = page.waitForResponse(r => r.url().endsWith('/catalog/daily-free'))
  release()
  await answered; await late
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
  await expect(wallet).toContainText('40 free')
})
