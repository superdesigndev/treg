import { expect, test, type Page } from '@playwright/test'
import { fitsWidth, json, textCollisions } from './helpers'

// The browser-test server has no reviews; answer the shelf with one rated provider of a job, the
// rest unrated (the server sends no `reviews` below five teams).
const SCORED = { teams: 5, share: { useful: 0.8, partly: 0.2, not_useful: 0 } }

async function withReviews(page: Page) {
  await page.route('**/catalog/platforms/companies?*', async route => {
    const body = await (await route.fetch()).json()
    const cap = body.capabilities.find((c: { id: string }) => c.id === 'companies.enrich')
    const scored = cap.endpoints.find((e: { kind?: string }) => e.kind !== 'routed').id
    const patch = (node: unknown): void => {
      if (Array.isArray(node)) node.forEach(patch)
      else if (node && typeof node === 'object') {
        const o = node as Record<string, unknown>
        if (o.id === scored) o.reviews = SCORED
        Object.values(o).forEach(patch)
      }
    }
    patch(body)
    await route.fulfill(json(body))
  })
}

for (const [width, height] of [[1440, 1000], [390, 844]] as const) {
  test(`reviews show as a score, above the unrated rows, at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height })
    await withReviews(page)
    await page.goto('/catalog/companies/enrich')
    const rows = page.locator('.ui-data-table .ui-tbody .ui-tr')
    await expect(rows.first()).toBeVisible()
    const scored = rows.filter({ hasText: 'Positive' }), unrated = rows.filter({ hasNotText: 'Positive' }).first()
    await expect(scored).toHaveCount(1)
    await expect(scored).toContainText('5+ teams')
    expect(await fitsWidth(page)).toBe(true)
    expect(await textCollisions(page, '.ui-tr')).toEqual([])

    // Sorted by Reviews either way, the scored row leads. (A phone shows the rows as cards with no
    // heading to sort by.)
    if (width >= 760) for (const _ of [0, 1]) {
      await page.getByRole('columnheader', { name: /Reviews/ }).click()
      await expect(rows.first()).toContainText('Positive')
    }

    await scored.click()
    const drawer = page.getByRole('complementary', { name: 'Tool details' })
    await expect(drawer.locator('.td-stats')).toContainText('5+ teams')
    await drawer.getByRole('tab', { name: 'Reviews' }).click()
    await expect(drawer.locator('.td-rev-bar')).toBeVisible()
    await expect(drawer.locator('.td-rev')).toContainText('90% positive')
    expect(await fitsWidth(page)).toBe(true)
    expect(await textCollisions(page, '.td-rev, .td-stats')).toEqual([])

    await page.goto('/catalog/companies/enrich')
    await unrated.click()
    await expect(drawer).toBeVisible()
    await expect(drawer.getByRole('tab', { name: 'Reviews' })).toHaveCount(0)
  })
}
