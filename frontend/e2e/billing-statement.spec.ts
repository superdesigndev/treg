import { expect, test } from '@playwright/test'
import { signIn } from './helpers'

test('an owner picks days on the calendar and downloads that period as a PDF', async ({ page }) => {
  await signIn(page)
  await page.goto('/app#billing')
  await page.getByRole('button', { name: /^Statement period/ }).click()
  const picker = page.getByRole('dialog', { name: 'Statement period' })
  await picker.getByRole('button', { name: 'Earlier months' }).click()
  const month = new Date()
  month.setUTCDate(1)
  month.setUTCMonth(month.getUTCMonth() - 1)
  const day = (n: string) => `${month.toISOString().slice(0, 7)}-${n}`
  await picker.getByRole('button', { name: day('03') }).click()
  await picker.getByRole('button', { name: day('09') }).click()
  await picker.getByRole('button', { name: 'Apply' }).click()
  const download = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Export PDF' }).click()
  expect((await download).suggestedFilename()).toMatch(new RegExp(`^treg-statement-.+-${day('03')}-to-${day('09')}\\.pdf$`))
})
