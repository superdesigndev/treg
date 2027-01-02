import { expect, test, type Page } from '@playwright/test'
import { json, signIn } from './helpers'

test('CLI login never selects a suspended team or treats it as a new account', async ({ page }) => {
  await signIn(page, 'cli-picker', 'Active team')
  const { login_id, code } = await (await page.request.post('/auth/cli/start')).json()
  const { email, orgs: [active] } = await (await page.request.get('/auth/cli/orgs')).json()
  const paused = { ...active, slug: 'paused', name: 'Paused team', suspended: true }
  let orgs = [paused]
  await page.route('**/auth/cli/orgs', route => route.fulfill(json({ email, orgs })))
  const picker = page.locator('#orgpick')
  for (const teams of [[paused], [paused, { ...paused, slug: 'other', name: 'Other team' }]]) {
    orgs = teams
    await page.goto(`/login?cli=${login_id}`)
    await expect(picker).toContainText('No active team available')
    await expect(picker.locator('#newteam, .primary')).toHaveCount(0)
    await expect(picker.getByRole('button', { name: /Suspended/, disabled: true })).toHaveCount(teams.length)
  }

  orgs = [active, paused]
  await page.reload()
  await expect(picker.locator('.primary')).toContainText(active.name)
  const disabled = picker.getByRole('button', { name: /Suspended/ })
  await expect(disabled).toBeDisabled()
  await expect(disabled).toHaveJSProperty('onclick', null)
  await page.locator('#paircode').fill(code)
  await picker.getByRole('button', { name: /Active team/ }).click()
  await expect(page.getByText('Return to your terminal.', { exact: false })).toBeVisible()
  const result = await (await page.request.get(`/auth/cli/poll?login_id=${login_id}`)).json()
  expect(result.active_org).toBe(active.slug)
})

async function switchTo(page: Page, team: string) {
  await page.getByRole('button', { name: 'Teams' }).click()
  const switchButton = page.getByRole('button', { name: 'Switch', exact: true })
  // The innermost block holding both the team's name and a Switch button is that team's row.
  await page.locator('div').filter({ has: page.getByText(team, { exact: true }) }).filter({ has: switchButton })
    .last().getByRole('button', { name: 'Switch', exact: true }).click()
}

test('a slow answer for the team you left never replaces the team you switched to', async ({ page }) => {
  await signIn(page, 'teams', 'First team')
  await page.evaluate(() => fetch('/orgs', {
    method: 'POST', credentials: 'include', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ name: 'Second team' }),
  }).then(r => r.json()))
  const first = (await page.evaluate(() => fetch('/orgs', { credentials: 'include' }).then(r => r.json())))
    .find((o: { name: string }) => o.name === 'First team')
  await page.reload()
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Your own tools', exact: true }).click()
  await switchTo(page, 'Second team')
  await expect(page.getByRole('button', { name: 'Teams' })).toContainText('Second team')

  // The first team's tool list answers late, and names a tool only that team has.
  let released = false
  await page.route('**/tools', async route => {
    if (route.request().headers()['x-treg-org'] !== first.slug) return route.fallback()
    await new Promise(resolve => setTimeout(resolve, 1500))
    released = true
    await route.fulfill(json([{ id: 990001, name: 'first-team-only', base_url: 'https://first.example', bindings: [], bundle_id: null, cli: null }]))
  })
  const staleAnswer = page.waitForEvent('requestfinished', request =>
    request.url().endsWith('/tools') && request.headers()['x-treg-org'] === first.slug, { timeout: 5000 })
  // Leave only once the first team's list is asked for; leaving earlier means it is never asked.
  const staleAsk = page.waitForRequest(request =>
    request.url().endsWith('/tools') && request.headers()['x-treg-org'] === first.slug)
  await switchTo(page, 'First team')
  await staleAsk
  await switchTo(page, 'Second team')
  await staleAnswer
  expect(released).toBe(true)
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
  await expect(page.getByRole('button', { name: 'Teams' })).toContainText('Second team')
  await expect(page.getByText('first-team-only')).toHaveCount(0)
})

test("the team's daily spend limit saves, survives a reload and clears", async ({ page }) => {
  await signIn(page, 'team-spend-limit')
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'Team settings' }).click()
  const limit = page.getByRole('spinbutton', { name: 'Team daily spend limit in USD' })
  const save = limit.locator('xpath=../following-sibling::button[1]')
  await expect(save).toHaveText('Save')
  for (const [typed, shown, micro] of [['5', '5.00', 5_000_000], ['', '', 0]] as const) {
    await limit.fill(typed)
    const saved = page.waitForResponse(response => /^\/orgs\/\d+\/settings$/.test(new URL(response.url()).pathname)
      && response.request().method() === 'PATCH')
    await save.click()
    const response = await saved
    expect(response.ok()).toBe(true)
    expect(response.request().postDataJSON()).toEqual({ daily_cap_micro: micro })
    await expect(limit).toHaveValue(shown)
    await page.reload()
    await expect(limit).toHaveValue(shown)
  }
})

test('an admin turns public skills off and on again', async ({ page }) => {
  await signIn(page, 'team-public-skills')
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'Team settings' }).click()
  const toggle = page.getByRole('switch', { name: 'Public skills' })
  await expect(toggle).toBeChecked()
  for (const on of [false, true]) {
    const saved = page.waitForResponse(response => /^\/orgs\/\d+\/settings$/.test(new URL(response.url()).pathname)
      && response.request().method() === 'PATCH')
    await toggle.click()
    expect((await saved).request().postDataJSON()).toEqual({ public_skills: on })
    await page.reload()
    await expect(toggle).toBeChecked({ checked: on })
  }
})

test('a limit by tag waits for the tag names, so it never goes out without one', async ({ page }) => {
  await signIn(page, 'team-tag-limit')
  const held: (() => void)[] = []
  await page.route('**/tag-keys', async route => {
    await new Promise<void>(release => held.push(release))
    await route.fallback()
  })
  await page.goto('/app')
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'Team settings' }).click()
  await page.getByLabel('Daily limit in USD', { exact: true }).fill('1.25')
  const set = page.getByRole('button', { name: 'Set limit' })
  await expect(set).toBeDisabled()
  await expect.poll(() => held.length).toBeGreaterThan(0)
  await page.unroute('**/tag-keys')
  held.splice(0).forEach(release => release())
  await set.click()
  await expect(page.getByText('$1.25/day')).toBeVisible()
})

test('a limit by tag accepts a new tag key, frees slots on removal, and resets across teams', async ({ page }) => {
  await signIn(page, 'team-custom-tag', 'First tag team')
  await page.evaluate(() => fetch('/orgs', {
    method: 'POST', credentials: 'include', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ name: 'Second tag team' }),
  }).then(r => r.json()))
  await page.reload()
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'Team settings' }).click()

  const tagSelect = page.getByRole('combobox', { name: 'Tag', exact: true })
  const tagVal = page.getByRole('textbox', { name: 'Tag value', exact: true })
  const daily = page.getByLabel('Daily limit in USD', { exact: true })
  const set = page.getByRole('button', { name: 'Set limit' })

  // Blank or negative amounts cannot submit (even with a value typed), preventing silent unlimited exemptions.
  await expect(tagSelect).toHaveValue('customer')
  await expect(set).toBeDisabled()
  await tagVal.fill('cust_1')
  await expect(set).toBeDisabled()
  await daily.fill('-2')
  await expect(page.getByText('Enter a non-negative dollar amount.')).toBeVisible()
  await expect(set).toBeDisabled()
  await tagVal.fill('')
  await daily.fill('')

  // New tag key: auto-lowercases, validates inline, saves, then clears and removes cleanly.
  await tagSelect.selectOption('+new')
  const newTag = page.getByRole('textbox', { name: 'New tag', exact: true })
  await expect(newTag).toBeFocused()
  await newTag.fill('Bad-Key')
  await expect(newTag).toHaveValue('bad-key')
  await expect(page.getByText('Use 1-32 lowercase letters, numbers or underscores.')).toBeVisible()
  await daily.fill('5')
  await expect(set).toBeDisabled()

  await newTag.fill('Workspace')
  await expect(newTag).toHaveValue('workspace')
  await expect(page.getByText('No paid calls with this tag yet.')).toBeVisible()
  await expect(set).toBeEnabled()
  await set.click()
  await expect(page.getByText('Every workspace')).toBeVisible()
  await expect(page.getByText('$5.00/day')).toBeVisible()

  // Switching to another team resets the selected tag instead of carrying 'workspace' over.
  await switchTo(page, 'Second tag team')
  await expect(page.getByRole('combobox', { name: 'Tag', exact: true })).toHaveValue('customer')
  await expect(page.getByText('Every workspace')).toHaveCount(0)

  // Back on the first team: add a third tag (fills 3 of 3), then clear + remove one to reopen New tag.
  await switchTo(page, 'First tag team')
  await expect(page.getByText('Every workspace')).toBeVisible()
  await page.getByRole('combobox', { name: 'Tag', exact: true }).selectOption('+new')
  await page.getByRole('textbox', { name: 'New tag', exact: true }).fill('feature')
  await daily.fill('2')
  await set.click()
  await expect(page.getByText('Every feature')).toBeVisible()
  await expect(page.getByText('All 3 tag limits are in use. Remove one to add another.')).toBeVisible()
  await expect(page.getByRole('combobox', { name: 'Tag', exact: true }).locator('option[value="+new"]')).toBeDisabled()

  // Clear feature's cap, then remove the empty dimension so 3 of 3 lifts and focus stays in the form.
  const featureRow = page.locator('.set-line').filter({ hasText: 'Every feature' })
  await featureRow.getByRole('button', { name: 'Clear' }).click()
  const removeFeature = featureRow.getByRole('button', { name: 'Remove' })
  await expect(removeFeature).toBeFocused()
  await removeFeature.click()
  await expect(page.getByText('Every feature')).toHaveCount(0)
  await expect(page.getByRole('combobox', { name: 'Tag', exact: true })).toBeFocused()
  await expect(page.getByText('All 3 tag limits are in use.')).toHaveCount(0)
  await expect(page.getByRole('combobox', { name: 'Tag', exact: true }).locator('option[value="+new"]')).toBeEnabled()
})

test('a daily spend limit typed before a slow settings answer is the one saved', async ({ page }) => {
  await signIn(page, 'team-slow-limit')
  const settings = (url: URL) => /^\/orgs\/\d+\/settings$/.test(url.pathname)
  await expect(page.getByRole('navigation', { name: 'Primary navigation' })).toBeVisible()
  await page.waitForLoadState('networkidle')
  const held: (() => void)[] = []
  await page.route(settings, async route => {
    if (route.request().method() === 'GET') await new Promise<void>(release => held.push(release))
    await route.fallback()
  })
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'Team settings' }).click()
  const limit = page.getByRole('spinbutton', { name: 'Team daily spend limit in USD' })
  await limit.fill('5')
  await expect.poll(() => held.length).toBeGreaterThan(0)
  const applied = page.waitForResponse(response => response.url().endsWith('/tag-keys'))
  held.splice(0).forEach(release => release())
  await applied
  await expect(limit).toHaveValue('5')
})

test('a member with no daily cap reads as no limit, a cap can be set and cleared, spend waits for the rollup, and tabs live in the address', async ({ page }) => {
  const historyFrom = new Date(Date.now() - 60 * 86_400_000).toISOString().slice(0, 10)
  await signIn(page, 'team-cap')
  // The team's settings answer redraws the page. Hold it until a cap is typed, so the redraw lands
  // while the box still has focus, as a slow answer can: what was typed must survive it.
  let holding = true
  const held: (() => void)[] = []
  await page.route(url => /^\/orgs\/\d+\/settings$/.test(url.pathname), async route => {
    if (holding && route.request().method() === 'GET') await new Promise<void>(release => held.push(release))
    await route.fallback()
  })
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Team', exact: true }).click()
  const cap = page.getByRole('spinbutton', { name: /^Calls per day for / })
  await expect(cap).toHaveValue('')
  await expect(cap).toHaveAttribute('placeholder', 'No limit')
  await page.getByRole('button', { name: '＋ Add agent' }).click()
  await expect(page.getByRole('spinbutton', { name: 'Daily call cap' })).toHaveValue('')
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  for (const value of ['25', '']) {
    await expect.poll(() => held.length).toBeGreaterThan(0)
    await cap.fill(value)
    const redrawn = page.waitForRequest(request => new URL(request.url()).pathname.endsWith('/budgets'))
    held.splice(0).forEach(release => release())
    await redrawn
    await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
    await expect(cap).toHaveValue(value)
    const saved = page.waitForResponse(response => /\/members\/\d+\/cap$/.test(new URL(response.url()).pathname)
      && response.request().method() === 'PATCH')
    await cap.press('Tab')
    expect((await saved).ok()).toBe(true)
    await page.reload()
    await expect(cap).toHaveValue(value)
  }
  holding = false
  held.splice(0).forEach(release => release())

  // The team's daily spend default lives behind the Spend / day header, in a dialog.
  const setAll = page.getByRole('button', { name: 'Set for all' })
  await setAll.click()
  const dialog = page.getByRole('dialog', { name: 'Daily spend for each member/agent' })
  await dialog.getByRole('spinbutton', { name: 'Daily spend limit for every member' }).fill('5')
  await dialog.getByRole('button', { name: 'Save' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'All: $5.00' })).toBeVisible()
  await page.reload()
  // The owner never follows the team default, so their row offers only No limit and Custom.
  const ownerSpend = page.getByRole('combobox', { name: /^Daily spend limit for / }).first()
  await expect(ownerSpend.locator('option')).toHaveText(['No limit', 'Custom'])
  await expect(ownerSpend).toHaveValue('none')
  await page.getByRole('button', { name: 'All: $5.00' }).click()
  await dialog.getByRole('button', { name: 'Remove limit' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(setAll).toBeVisible()

  // One member's own limit: a menu of team default / no limit / custom. A custom amount saves when
  // the box loses focus, takes whole dollars only, and survives a reload.
  const spend = page.getByRole('combobox', { name: /^Daily spend limit for / }).first()
  await spend.selectOption('custom')
  const amount = page.getByRole('spinbutton', { name: /^Custom daily spend for / }).first()
  await expect(amount).toBeFocused()
  await amount.fill('7')
  await amount.blur()
  await expect(page.getByRole('status').filter({ hasText: 'Spend limit saved for' })).toBeVisible()
  await page.reload()
  await expect(spend).toHaveValue('custom')
  await expect(amount).toHaveValue('7')
  await spend.selectOption('none')
  await expect(amount).toHaveCount(0)
  await page.reload()
  await expect(spend).toHaveValue('none')

  // Spend per API key: both the API Keys column and the Usage chart wait for the rollup, then read it.
  let ready = false
  const asked: string[] = []
  await page.route(url => url.pathname.endsWith('/api-keys/spend'), async route => {
    if (!ready) return route.fulfill(json({ ready: false, days: 30, since: '2026-09-13', keys: [], unattributed: null }))
    return route.fulfill(json({ ready: true, days: 30, since: '2026-09-13', keys: [], unattributed: { spent_micro: 1_250_000, charges: 3 } }))
  })
  await page.route(url => url.pathname.endsWith('/usage/spend'), async route => {
    asked.push(new URL(route.request().url()).search)
    // A month answer takes a moment, as a real one can: long enough to point at the old bars.
    if (new URL(route.request().url()).searchParams.get('group') === 'month') await new Promise(r => setTimeout(r, 700))
    if (!ready) return route.fulfill(json({ ready: false, history_from: historyFrom }))
    return route.fulfill(json({
      ready: true, history_from: historyFrom, from: '2026-09-12', to: '2026-10-11', stack: 'key',
      group: new URL(route.request().url()).searchParams.get('group') || 'day',
      spent_micro: 1_504_321, charges: 4,
      series: [{ id: '7', name: 'Laptop · dev', spent_micro: 1_000_000, slot: 0 }, { id: 'none', name: 'No API key', spent_micro: 500_000, slot: 3 }],
      // By day, thirty bars; by month, two. A bar remembered from the day view must not break the month view.
      buckets: new URL(route.request().url()).searchParams.get('group') === 'month'
        ? [{ start: '2026-09-01', parts: {}, charges: 0 }, { start: '2026-10-01', parts: { 7: 1_000_000, none: 500_000 }, charges: 4 }]
        : Array.from({ length: 30 }, (_, i) => ({ start: new Date(Date.UTC(2026, 8, 12 + i)).toISOString().slice(0, 10),
            parts: i === 28 ? { 7: 1_000_000 } : i === 29 ? { none: 500_000 } : {}, charges: i === 28 ? 3 : i === 29 ? 1 : 0 })),
      ranking: [{ id: '7', name: 'Laptop · dev', spent_micro: 1_000_000, charges: 3 }, { id: 'none', name: 'No API key', spent_micro: 500_000, charges: 1 }],
      options: { keys: [{ id: 7, name: 'Laptop · dev', spent_micro: 1_000_000 }], providers: [{ id: 'exa', name: 'Exa', spent_micro: 1_500_000 }] },
    }))
  })
  const nav = page.getByRole('navigation', { name: 'Primary navigation' })

  // Not ready: no numbers anywhere, only the being-prepared message.
  await nav.getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'API Keys', exact: true }).click()
  await expect(page.getByRole('columnheader', { name: 'Spent last 30 days' }).first()).toBeVisible()
  await expect(page.locator('.key-table .key-spend').first()).toHaveText('Preparing…')
  await expect(page.locator('.key-table .key-spend span').first()).toHaveAttribute('title', 'Spend history is being prepared. It will appear here within a few days.')
  await expect(page.getByText('No API key')).toHaveCount(0)
  await nav.getByRole('button', { name: 'Activity', exact: true }).click()
  await page.getByRole('tab', { name: 'Usage' }).click()
  await expect(page.locator('.us-card').getByText('Spend history is being prepared. It will appear here within a few days.')).toBeVisible()
  await expect(page.getByRole('button', { name: /^Date range:/ })).toHaveCount(0)

  ready = true
  await page.getByRole('tab', { name: 'Calls' }).click()
  await page.getByRole('tab', { name: 'Usage' }).click()
  await expect(page.getByText(/History starts on/)).toBeVisible()
  await expect(page.getByRole('img', { name: /Billed spend by day: \$1\.50/ })).toBeVisible()
  await expect(page.locator('.us-totals')).toContainText('4charges')
  // The card reads to the cent; the exact amount appears at once on hover, and on keyboard focus.
  const total = page.locator('.us-totals b').first()
  await expect(total).toContainText('$1.50')
  const exact = total.getByRole('tooltip')
  await expect(exact).toBeHidden()
  await total.locator('.money').hover()
  await expect(exact).toBeVisible()
  await expect(exact).toHaveText('$1.504321')
  await page.mouse.move(0, 0)
  await expect(exact).toBeHidden()
  await total.locator('.money').focus()
  await expect(exact).toBeVisible()
  await total.locator('.money').blur()
  await expect(page.locator('.us-totals')).not.toContainText(/calls?/i)   // a count of charges, never of calls
  // The picker offers nothing older than the history: no "Last 3 months", no day before it.
  await page.getByRole('button', { name: /^Date range:/ }).click()
  await expect(page.getByRole('button', { name: 'Last 30 days', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Last 3 months', exact: true })).toHaveCount(0)
  expect(asked.at(-1)).toMatch(/^\?from=\d{4}-\d{2}-\d{2}&to=\d{4}-\d{2}-\d{2}&group=day&stack=key$/)

  await nav.getByRole('button', { name: 'Team', exact: true }).click()
  await page.getByRole('button', { name: 'API Keys', exact: true }).click()
  await expect(page.getByText('Preparing…')).toHaveCount(0)
  await expect(page.locator('.key-table .key-spend').first()).toHaveText('$0.00')
  await expect(page.getByText('Charges on calls made without an API key')).toBeVisible()
  await expect(page.getByText('$1.25')).toBeVisible()

  // Tabs live in the address: a reload keeps the tab, and a key's Activity opens its calls by id.
  await expect(page).toHaveURL(/#orgs\/keys$/)
  await page.reload()
  await expect(page.getByRole('columnheader', { name: 'Spent last 30 days' }).first()).toBeVisible()
  await page.locator('.key-table').getByRole('button', { name: 'Activity', exact: true }).first().click()
  await expect(page).toHaveURL(/#activity\/calls\?key=\d+$/)
  await expect(page.getByRole('tab', { name: 'Calls' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('button', { name: /^API key: Default key · / })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('button', { name: /^API key: Default key · / })).toBeVisible()
  await page.goBack()
  await expect(page).toHaveURL(/#orgs\/keys$/)

  // The counts: every section loads on its own; Top tools and Per day page ten rows at a time.
  await page.route(url => /\/orgs\/\d+\/usage$/.test(url.pathname), route => route.fulfill(json({
    days: 30, since: '2026-09-12T00:00:00',
    totals: { call: 60, local_run: 0, server_run: 0, total: 60 },
    by_user: [{ user_email: 'dev@example.com', call: 60, local_run: 0, server_run: 0, total: 60 }],
    by_tool: Array.from({ length: 23 }, (_, i) => ({ name: `tool${String(i).padStart(2, '0')}`, total: 30 - i })),
    by_day: Array.from({ length: 12 }, (_, i) => ({ day: `2026-10-${String(i + 1).padStart(2, '0')}`, total: i + 1 })),
    spend: { spend_micro: 0, spend_usd: 0, billed_calls: 0 },
  })))
  const errors: string[] = []
  page.on('pageerror', e => errors.push(e.message))
  // An old '#usage' link lands on the Usage tab and names it (it once left a blank page).
  await page.goto('/app#usage')
  await expect(page).toHaveURL(/#activity\/usage$/)
  await expect(page.getByRole('tab', { name: 'Usage' })).toHaveAttribute('aria-selected', 'true')
  const tools = page.locator('section').filter({ has: page.getByRole('heading', { name: /Top tools/ }) })
  await expect(tools.getByText('1–10 of 23')).toBeVisible()
  await expect(tools.getByRole('row')).toHaveCount(11)   // the header and ten rows
  await tools.getByRole('button', { name: 'Next', exact: true }).click()
  await expect(tools.getByText('11–20 of 23')).toBeVisible()
  await expect(tools.getByText('tool10', { exact: true })).toBeVisible()
  const days = page.locator('section').filter({ has: page.getByRole('heading', { name: /Per day/ }) })
  await expect(days.getByRole('row').nth(1)).toContainText('2026-10-12')   // newest first
  await days.getByRole('button', { name: 'Older', exact: true }).click()
  await expect(days.getByText('11–12 of 12')).toBeVisible()

  // The chart keeps drawing when the bars change under a hovered one: pick By month, and while
  // its answer loads, point at the day view's last bar; then the two month bars arrive.
  await page.getByRole('button', { name: 'Group by: By day' }).click()
  await page.getByRole('option', { name: 'By month' }).click()
  const plot = page.locator('.sb-plot')
  const box = (await plot.boundingBox())!
  await plot.hover({ position: { x: box.width - 4, y: box.height / 2 } })
  await expect(page.getByRole('img', { name: /Billed spend by month: \$1\.50/ })).toBeVisible()
  await expect(plot.locator('rect').first()).toBeVisible()
  expect(errors).toEqual([])

  // The chart's key filter belongs to the chart alone: the address does not carry it.
  await page.getByRole('button', { name: /^API key: All API keys/ }).click()
  await page.getByRole('option', { name: 'Laptop · dev' }).click()
  await expect(page.getByRole('button', { name: /^API key: Laptop · dev/ })).toBeVisible()
  await expect(page).toHaveURL(/#activity\/usage$/)

  // And '#billing', the name 402 bodies and emails use, lands on Team's Billing tab and says so.
  await page.goto('/app#billing')
  await expect(page).toHaveURL(/#orgs\/billing$/)
})

test('switching teams removes the revealed key and copy source before the new team loads', async ({ page }) => {
  await signIn(page, 'token-switch', 'First team')
  const [first] = await (await page.request.get('/orgs')).json()
  const second = await (await page.request.post('/orgs', { data: { name: 'Second team' } })).json()
  await page.evaluate(() => localStorage.setItem('treg-agent', 'other'))
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (s: string) => { (window as any).copiedText = s } } })
  })
  let release!: () => void
  const gate = new Promise<void>(resolve => { release = resolve })
  await page.route('**/auth/cli-token', async route => {
    const org = route.request().headers()['x-treg-org']
    if (org === second.org) await gate
    await route.fulfill(json({ org, default_key_id: 7, default_key_state: 'active',
      token: org === first.slug ? 'first-team-secret' : 'second-team-secret' }))
  })
  await page.reload()
  await page.getByRole('button', { name: 'Show key' }).click()
  await expect(page.locator('.rd-token-code pre')).toHaveText('first-team-secret')
  const requested = page.waitForRequest(r => r.url().endsWith('/auth/cli-token') && r.headers()['x-treg-org'] === second.org)
  await switchTo(page, 'Second team')
  await requested
  await expect(page.getByRole('button', { name: 'Teams' })).toContainText('Second team')
  await expect(page.locator('.rd-token-code')).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText('first-team-secret')
  await page.locator('.rd-setup-panel .lc-cp').first().click()
  const copied = await page.evaluate(() => (window as any).copiedText)
  expect(copied).toContain(second.org)
  expect(copied).not.toContain('first-team-secret')
  release()
  await page.getByRole('button', { name: 'Show key' }).click()
  await expect(page.locator('.rd-token-code pre')).toHaveText('second-team-secret')
  await page.locator('.rd-token-code .lc-cp').click()
  expect(await page.evaluate(() => (window as any).copiedText)).toBe('second-team-secret')
})

test('only a supported disabled Default rotates and success has no copy card', async ({ page }) => {
  await signIn(page, 'rotate-disabled')
  const [team] = await (await page.request.get('/orgs')).json()
  const path = '/orgs/' + team.org_id + '/api-keys'
  const key = { kind: 'default_human', name: 'Default key', id: 4, state: 'disabled', can_rotate: true,
    assigned_type: 'human', identity: 'member@example.com' }
  let supported = false
  await page.route('**' + path, route => route.fulfill(json([
    supported ? { ...key, can_rotate_disabled: true } : key,
    { ...key, kind: 'additional_human', id: 5, name: 'Spare' },
  ])))
  await page.route('**/auth/cli-token', route => route.fulfill(json({
    org: team.slug, token: null, default_key_id: 4, default_key_state: 'disabled',
  })))
  await page.route('**' + path + '/4/rotate', route => route.fulfill(json({ ...key, secret: null })))
  await page.goto('/app#orgs/keys')
  await expect(page.getByText('Spare', { exact: true })).toBeVisible()
  const rotate = page.getByRole('button', { name: 'Rotate', exact: true })
  await expect(rotate).toHaveCount(0)
  supported = true
  await page.reload()
  await rotate.click()
  await expect(page.getByRole('dialog')).toContainText('stay disabled')
  await page.getByRole('button', { name: 'Confirm rotate' }).click()
  await expect(page.getByText(/Default key was rotated and stays disabled/)).toBeVisible()
  await expect(page.getByText(/copy the new key/i)).toHaveCount(0)
  await expect(rotate).toBeEnabled()
})
