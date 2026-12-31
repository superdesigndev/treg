import { expect, test, type Page } from '@playwright/test'
import { fitsWidth, sidewaysCulprits, signIn, textCollisions } from './helpers'

// Every main page, at desktop and phone width: the page never scrolls sideways, and no text in a
// row, card or cell paints over other text or past its edge. This is the class of bug every table
// here kept shipping (a fixed column and a price that would not wrap), caught by rendering, not by
// reading CSS.
const ROWS = 'tr, .pl-card, .cat-find-suggest, .pl-autocard, .td-stats > div, .td-params > div'

async function expectClean(page: Page, where: string) {
  if (!(await fitsWidth(page))) expect(await sidewaysCulprits(page), `${where}: scrolls sideways`).toEqual([])
  expect(await textCollisions(page, ROWS), where).toEqual([])
}

test('the collision check sees text painted over text, and past its row', async ({ page }) => {
  // The checker's own test: a fixed grid column too narrow for a price that will not wrap, the shape
  // of the bug a table cannot have (its column grows to the content) but a hand-made grid row can.
  await page.setContent(`<div class="row" style="display:grid;grid-template-columns:120px 60px;width:180px;font:12px monospace">
    <span style="white-space:nowrap">$0.025/started 10 emails</span><span>fit</span></div>
    <div class="row" style="width:100px"><span style="white-space:nowrap">a line far wider than its row</span></div>
    <div class="row" style="width:100px"><span style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">clipped, so it only counts as far as it shows</span></div>`)
  const found = await textCollisions(page, '.row')
  expect(found).toContain('$0.025/started 10 emails / fit')
  expect(found).toContain('past its row: a line far wider than its row')
  expect(found.some(f => f.includes('clipped'))).toBe(false)
})

for (const [width, height] of [[1440, 1000], [390, 844]] as const) {
  test.describe(`at ${width}px`, () => {
    test.use({ viewport: { width, height } })

    test('the public catalog, a shelf, a comparison and a tool lay out cleanly', async ({ page }) => {
      await page.goto('/catalog')
      await expect(page.locator('.cat-find')).toBeVisible()
      await expectClean(page, '/catalog')
      for (const slug of ['companies', 'people']) {
        await page.goto('/catalog/' + slug)
        await expect(page.locator('.pl-cmp').first()).toBeVisible()
        await expectClean(page, '/catalog/' + slug)
      }
      await page.locator('.pl-cmp').first().click()
      await expect(page.locator('.ui-data-table .ui-tbody .ui-tr').first()).toBeVisible()
      await expectClean(page, 'a comparison page')
      await page.locator('.ui-data-table .ui-tbody .ui-tr').first().click()
      await expect(page.getByRole('complementary', { name: 'Tool details' })).toBeVisible()
      await expectClean(page, 'the tool drawer')
    })

    // The answer is the server's own; only the routed row's `daily_free` is set, the way a deployment
    // with a pool on this job answers.
    for (const [state, offer] of [
      ['calls left', { left: 29, limit: 30, sponsored_by: null, call_max_usd: 0.01 }],
      ['paused', { left: 29, limit: 30, sponsored_by: null, unavailable_until: '2030-01-01T15:00:00Z' }],
      ['used up', { left: 0, limit: 30, sponsored_by: null, call_max_usd: 0.01 }],
    ] as const) {
      test(`a comparison with daily free calls ${state} lays out cleanly`, async ({ page }) => {
        await page.route(url => url.pathname === '/catalog/platforms/people', async route => {
          const body = await (await route.fetch()).json()
          for (const d of body.domains) for (const row of d.rows) for (const e of row.endpoints)
            if (e.id === 'treg.people.email.find')
              e.daily_free = state === 'calls left' ? { ...offer, call_template: e.call_template.replace('treg.people.email.find', 'treg.people.email.find:free') } : offer
          await route.fulfill({ json: body })
        })
        await page.goto('/catalog/people/email.find')
        const card = page.locator('.pl-autocard')
        await expect(card.locator('.pl-free-pill')).toBeVisible()
        if (state === 'calls left') {
          await expect(card.locator('.pl-was')).toBeVisible()
          await expect(card.locator('.pl-code')).toContainText('treg.people.email.find:free')
          await expect(page.locator('.pl-free-banner')).toContainText('Call Smart Router for free every day')
        } else {
          await expect(card.locator('.pl-code')).not.toContainText(':free')
          await expect(page.locator('.pl-free-banner')).toHaveCount(0)
          if (state === 'paused') {
            await expect(card).toContainText('Free paused until 15:00 UTC')
            await expect(card).toContainText('29 / 30 daily free left')
            await expect(card).toContainText('without :free at the listed price')
            await expect(card.locator('.pl-was')).toHaveCount(0)
          }
        }
        await expectClean(page, `a comparison, daily free ${state}`)
      })
    }

    test('the signed-in pages with tables lay out cleanly', async ({ page }) => {
      await signIn(page, `layout-${width}`)
      for (const hash of ['activity', 'orgs', 'tools', 'catalog', 'connections']) {
        // A hash change alone is no new load, so networkidle would answer at once, before the page drew.
        await page.goto('about:blank')
        await page.goto('/app#' + hash)
        await page.waitForLoadState('networkidle')
        await expectClean(page, '/app#' + hash)
      }
    })

    for (const configured of [true, false]) {
      test(`credits from treg show their whole reason on the Billing tab, ${configured ? 'with' : 'without'} Stripe`, async ({ page }) => {
        const note = 'Between Sep 3 and Dec 24, some post lookups that found nothing were charged by mistake. This is fixed.'
        await page.route(url => url.pathname === '/billing', async route => {
          const body = await (await route.fetch()).json()
          await route.fulfill({ json: { ...body, configured } })
        })
        await page.route(url => url.pathname === '/billing/history', route => route.fulfill({ json: {
          items: [], next_cursor: null, stripe_ok: true,
          credits: [
            { id: 2, amount_micro: 14760, note: 'One post lookup was charged by mistake.', created_at: '2026-12-24T10:00:00Z' },
            { id: 1, amount_micro: 220000, note, created_at: '2026-12-24T09:00:00Z' },
          ],
        } }))
        await signIn(page, `credits-${width}-${configured}`)
        await page.goto('about:blank')
        await page.goto('/app#orgs/billing')
        const reason = page.getByText(note)
        await expect(reason).toBeVisible()
        await expect(page.getByText('+$0.22', { exact: true })).toBeVisible()
        const box = (await reason.boundingBox())!
        expect(box.x + box.width).toBeLessThanOrEqual(width)
        await expect(page.getByText('Payment history', { exact: true })).toHaveCount(configured ? 1 : 0)
        await expectClean(page, 'the Billing tab with credits')
      })
    }
  })
}

// The top bar is one row down to 1121px. Every width in that range holds the brand, the team, every
// nav destination (the hub's too) and the account strip, none painted over another or scrolled away.
test('the top bar never paints one item over another', async ({ page }) => {
  await signIn(page, 'top-bar')
  await page.getByRole('navigation', { name: 'Primary navigation' }).evaluate(nav => {
    // The browser-test server runs with the hub off: add its button, the widest the bar gets.
    const hub = nav.lastElementChild!.cloneNode(true) as HTMLElement
    hub.lastChild!.textContent = 'Hub'
    nav.insertBefore(hub, nav.lastElementChild)
  })
  for (const width of [1121, 1200, 1300, 1301, 1366, 1440, 1600, 1920]) {
    await page.setViewportSize({ width, height: 800 })
    const found = await page.evaluate(() => {
      const nav = document.querySelector('.rd-navs')!
      const items = [...document.querySelectorAll('.rd-brand, .rd-top .orgblock, .rd-nav, .rd-referral, .rd-social a, .rd-balance, .rd-account-menu')]
        .filter(e => e.getClientRects().length).map(e => ({ e, r: e.getBoundingClientRect() }))
      const out: string[] = nav.scrollWidth > nav.clientWidth + 1 ? ['the nav scrolls'] : []
      for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
        const a = items[i].r, b = items[j].r
        if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1)
          out.push(`${items[i].e.textContent!.trim() || items[i].e.className} over ${items[j].e.textContent!.trim() || items[j].e.className}`)
      }
      return out
    })
    expect(found, `${width}px`).toEqual([])
  }
})

test('a narrow screen shows the current page and team section on a deep link and resize', async ({ page }) => {
  await signIn(page, 'team-tabs')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('about:blank')
  await page.goto('/app#orgs/settings')
  const primary = page.getByRole('navigation', { name: 'Primary navigation' })
  const team = primary.getByRole('button', { name: 'Team', exact: true })
  const settings = page.getByRole('button', { name: 'Team settings', exact: true })
  for (const width of [390, 1280, 320]) {
    await page.setViewportSize({ width, height: 844 })
    await expect(team).toBeInViewport({ ratio: 1 })
    await expect(settings).toBeInViewport({ ratio: 1 })
    await team.focus()
    await page.keyboard.press('Shift+Tab')
    await page.keyboard.press('Tab')
    await expect(team).toBeFocused()
    expect(await team.evaluate(el => {
      const style = getComputedStyle(el)
      return style.outlineStyle !== 'none' && style.outlineColor !== style.backgroundColor
    })).toBe(true)
    await expect(page.getByRole('heading', { name: 'General' })).toBeInViewport()
    await expectClean(page, 'team settings')
  }
})

test('team form focus stays on the field edge, including grouped inputs and high contrast', async ({ page }) => {
  await signIn(page, 'field-focus')
  await page.goto('about:blank')
  await page.goto('/app#orgs/keys')
  const name = page.getByPlaceholder('New key name')
  const border = await name.evaluate(el => getComputedStyle(el).borderColor)
  await name.click()
  await expect(name).toBeFocused()
  await expect(name).not.toHaveCSS('border-color', border)
  await expect(name).toHaveCSS('outline-style', 'none')
  await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: 'Create key' })).toBeFocused()
  await page.getByRole('button', { name: 'Team settings' }).click()
  const amount = page.getByRole('spinbutton', { name: 'Team daily spend limit in USD' })
  await amount.click()
  const group = page.locator('label').filter({ has: amount })
  await expect(group).not.toHaveCSS('box-shadow', 'none')
  await expect(amount).toHaveCSS('box-shadow', 'none')
  await page.emulateMedia({ forcedColors: 'active' })
  await expect(group).toHaveCSS('outline-style', 'solid')
})

test('an unavailable provider link has a way back to Connections', async ({ page }) => {
  await signIn(page, 'missing-provider')
  await page.goto('/app/marketplace/missing-provider')
  await expect(page.getByRole('heading', { name: 'Provider unavailable' })).toBeVisible()
  await page.getByRole('main').getByRole('link', { name: 'Back to connections' }).click()
  await expect(page.getByRole('heading', { name: 'Connections', exact: true })).toBeVisible()
})

test('a phone shows key status and actions without sideways scrolling', async ({ page }) => {
  await signIn(page, 'narrow-keys')
  const keyName = 'northwind-production-' + 'a'.repeat(48)
  await page.route(url => url.pathname.endsWith('/api-keys'), async route => {
    const keys = await (await route.fetch()).json()
    await route.fulfill({ json: keys.map((key: object) => ({ ...key, name: keyName })) })
  })
  await page.setViewportSize({ width: 320, height: 840 })
  await page.goto('about:blank')
  await page.goto('/app#orgs/keys')
  const key = page.getByRole('row').filter({ hasText: keyName }).first()
  await expect(key.getByText('active', { exact: true })).toBeInViewport({ ratio: 1 })
  await expect(key.getByRole('button', { name: 'Rotate' })).toBeInViewport({ ratio: 1 })
  await expectClean(page, 'key actions on a phone')
})

test('the Add tool choices work from the keyboard', async ({ page }) => {
  await signIn(page, 'add-tool-menu')
  await page.goto('/app#tools')
  const add = page.getByRole('button', { name: 'Add tool', exact: true })
  await add.press('Enter')
  await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: /^Endpoint/ })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(add).toBeFocused()
  await expect(add).toHaveAttribute('aria-expanded', 'false')
  await add.press('Enter')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(page.getByPlaceholder('e.g. openai', { exact: true })).toBeVisible()
})

test('a phone shows a member and their role together', async ({ page }) => {
  await signIn(page, 'long-member-address')
  await page.goto('/app#orgs/members')
  const role = page.getByRole('combobox', { name: /^Role of long-member-address/ })
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 844 })
    await expect(role).toBeInViewport({ ratio: 1 })
    await expectClean(page, 'member role on a phone')
  }
})
