import { expect, test } from 'vitest'
import catalog from '../src/state/catalog.js'

const vm: any = { ...catalog, capFree: () => false, nativeAmount: () => '' }

test('a batch card shows the price of one item, not the hold of a full list', () => {
  const batch = { cost: { type: 'per_result', currency: 'USD', usd: 65, display: { unit: 'profile', value: 0.65 }, display_usd: 0.65, display_unit: 'profile' } }
  const single = { cost: { type: 'per_success', currency: 'USD', value: 2, usd: 2 } }
  expect(vm.costShort(batch.cost)).toBe('$0.65/profile')
  expect(vm.priceRange([batch])).toBe('$0.65')
  expect(vm.priceRange([batch, single])).toBe('$0.65 – $2')
  expect(vm.capCheapest([single, batch]).label).toBe('$0.65/profile')
})

test('a grouped price still compares per unit', () => {
  const grouped = { cost: { type: 'per_result', currency: 'USD', value: 15, per: 1000000, usd: 0.000015, display: { unit: 'characters', grouped: true }, display_usd: 15, display_unit: '1M characters' } }
  expect(vm.costUsd(grouped.cost)).toBe(0.000015)
})
