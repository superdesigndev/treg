import { expect, test } from 'vitest'
import catalog from '../src/state/catalog.js'

const vm: any = { ...catalog, capFree: () => false }

test('a credit price keeps its USD range when only the fallback is served', () => {
  const cost = {
    type: 'per_result', currency: 'credit', value: null,
    fallback: { value: 10 }, usd: 0.098, usd_min: 0.0098,
  }
  const label = '$0.0098-\u200b$0.098/result'
  expect(vm.costShort(cost)).toBe(label)
  expect(vm.costLabel(cost)).toBe(label)
  expect(vm.epFacts({ cost })).toEqual([])
})

test('a price table keeps its billing note without an unpublished rate warning', () => {
  const cost = {
    type: 'per_call', currency: 'USD', value: null, table: [{ when: {}, value: 0.025 }],
    fallback: { value: 0.025 }, usd: 0.025, note: 'Price varies by request.',
  }
  expect(vm.epFacts({ cost })).toEqual([cost.note])
})

test('an unpublished rate directs the reader to the provider dashboard', () => {
  const cost = { type: 'per_success', currency: 'credit', value: null }
  expect(vm.costShort(cost)).toBe('credit-priced')
  expect(vm.costLabel(cost)).toBe('per success · price in provider dashboard')
  expect(vm.epFacts({ cost })).toEqual([expect.stringContaining('does not publish the rate')])
})

test.each([
  { table: undefined },
  { table: [{ when: {}, value: 10 }] },
])('a fallback without a USD rate never shows a bare unit ($table)', ({ table }) => {
  const cost = { type: 'per_call', currency: 'credit', value: null, table, fallback: { value: 10 }, usd: null }
  expect(vm.costShort(cost)).toBe('credit-priced')
  expect(vm.costLabel(cost)).toBe('per call · price in provider dashboard')
  expect(vm.epFacts({ cost })).toEqual([])
})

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
