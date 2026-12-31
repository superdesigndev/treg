import { expect, test, type Page, type Route } from '@playwright/test'
import { fitsWidth, json, signIn } from './helpers'

const tool = 'test.lookup'
const owner = 'a'.repeat(32)
const conflict = {
  ...json({ detail: { error: 'idempotency_in_progress', call_id: owner } }), status: 409,
  headers: { 'X-Treg-Error': '1', 'X-Treg-Call-Id': 'b'.repeat(32), 'Retry-After': '1' },
}
const replay = {
  ...json({ _treg: { source: 'lookup' }, output: { answer: 'Original answer' } }),
  headers: { 'X-Treg-Idempotent-Replay': 'true', 'X-Treg-Cost-Micro': '0', 'X-Treg-Original-Cost-Micro': '1500' },
}

async function open(page: Page, tier: string, respond: (route: Route) => Promise<void>) {
  await page.route('**/catalog/endpoints/tikhub.tiktok.user.profile', r => r.fulfill(json({
    id: tool, method: 'POST', provider: 'test', test_request: { body: { input: 'sample' } },
    input: { headers: { 'Idempotency-Key': { example: 'static-example' } } },
  })))
  await page.route('**/catalog/endpoints/' + tool + '/access', r =>
    r.fulfill(json({ tier, estimated_cost_micro: 1500 })))
  await page.route('**/call/' + tool, respond)
  await signIn(page, 'console-recovery')
  await page.getByRole('navigation', { name: 'Primary navigation' }).getByRole('button', { name: 'Getting started' }).click()
  await page.getByRole('button', { name: 'Run a first call here' }).click()
  const dialog = page.getByRole('dialog', { name: /Try “test.lookup”/ })
  await expect(dialog).toContainText(tier === 'platform' ? 'Price: $0.0015' : 'billed by the provider')
  await expect(dialog.getByText(/Idempotency-Key/)).toHaveCount(0)
  await dialog.getByRole('button', { name: '❯ Run' }).click()
  return dialog
}

test('waits on the original call, then shows the complete replay and original price', async ({ page }) => {
  const order: string[] = []
  const keys: string[] = []
  await page.route('**/calls/*', route => {
    order.push(new URL(route.request().url()).pathname)
    return route.fulfill(json({ call: null, ledger: [{ kind: 'settle', amount_micro: -1500 }] }))
  })
  const dialog = await open(page, 'platform', async route => {
    order.push(route.request().method())
    keys.push(route.request().headers()['idempotency-key']!)
    await route.fulfill(keys.length === 1 ? conflict : replay)
  })
  await expect(dialog.getByRole('button', { name: 'Stop waiting' })).toBeVisible()
  await expect(dialog.locator('pre')).toContainText('Original answer')
  await expect(dialog.locator('pre')).toContainText('"_treg"')
  await expect(dialog).toContainText('The call ran.')
  await expect(dialog).toContainText('Replayed · no additional charge · original cost $0.0015')
  await expect(dialog).not.toContainText('provider charged 0')
  expect(order).toEqual(['POST', '/calls/' + owner, 'POST'])
  expect(keys[0]).toBeTruthy()
  expect(keys[0]).not.toBe('static-example')
  expect(keys[1]).toBe(keys[0])
})

test('a dropped answer requires an explicit same-request retry and charges once', async ({ page }) => {
  const charges = new Set<string>()
  const bodies: string[] = []
  const dialog = await open(page, 'platform', async route => {
    const req = route.request()
    const key = req.headers()['idempotency-key']!
    bodies.push(req.postData()!)
    if (charges.has(key)) return route.fulfill(replay)
    charges.add(key)
    await route.abort('connectionreset')
  })
  await expect(dialog).toContainText('Connection lost.')
  await expect(dialog.getByRole('button', { name: 'View Activity' })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Check saved result' })).toHaveCount(0)
  expect(bodies).toHaveLength(1)
  await dialog.getByRole('button', { name: 'Retry same request' }).click()
  await expect(dialog).toContainText('Original answer')
  expect([...charges][0]).toBeTruthy()
  expect(charges.size).toBe(1)
  expect(bodies).toEqual([bodies[0], bodies[0]])
})

test('provider credentials use read-only recovery, and a new call needs confirmation', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const keys: string[] = []
  await page.route('**/calls/' + owner, r => r.fulfill(json({ call: { status_code: 200 } })))
  await page.route('**/calls/' + owner + '/result?limit=20000', r =>
    r.fulfill(json({ stored: false, note: 'No copy was saved.' })))
  const dialog = await open(page, 'credential', async route => {
    keys.push(route.request().headers()['idempotency-key']!)
    if (keys.length === 1) return route.abort('connectionreset')
    await route.fulfill(keys.length === 2 ? conflict : json({ answer: 'Another call' }))
  })
  await expect(dialog).toContainText('Your provider may have completed and charged this request.')
  expect(keys).toHaveLength(1)
  await dialog.getByRole('button', { name: 'Retry same request' }).click()
  await expect(dialog).toContainText('No copy was saved.')
  expect(keys).toEqual([keys[0], keys[0]])
  await dialog.locator('textarea').fill('{}')
  await expect(dialog.getByRole('button', { name: 'Retry same request' })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Run as new' }).click()
  await expect(dialog).toContainText('may incur another charge')
  expect(await fitsWidth(page)).toBe(true)
  expect(keys).toHaveLength(2)
  await dialog.getByRole('button', { name: 'Confirm new call' }).click()
  await expect(dialog).toContainText('Another call')
  expect(keys[2]).not.toBe(keys[0])
})
