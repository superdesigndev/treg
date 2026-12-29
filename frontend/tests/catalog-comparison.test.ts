import { expect, test } from 'vitest'
import catalogComputed from '../src/state/catalogComputed.js'

const verify = {
  capability: 'people.email.verify', compare: 'email.verify', title: 'Verify an email address', description: 'Verify',
  endpoints: [
    { id: 'treg.people.email.verify', provider: 'treg', kind: 'routed', cost: {} },
    { id: 'enrow.people.email.verify', provider: 'enrow', kind: 'data', cost: { usd: 0.0022 } },
    { id: 'enrow.people.email.verify.get', provider: 'enrow', kind: 'utility', cost: { usd: 0 } },
    { id: 'kitt.people.email.verify', provider: 'kitt', kind: 'data', cost: { usd: 0.0015 } },
  ],
}

const vm: any = {
  platData: { domains: [{ domain: 'contacts', rows: [verify] }] },
  platComparisonSort: { key: 'price', dir: 'asc' }, platAccepts: {}, platObserved: {},
  clip: (t: string) => t, usageRank: (e: any) => e.usage_rank || Infinity, priceRange: () => '', costUsd: (c: any) => c.usd,
  takesLabel: () => '', worksOf: () => null, usefulOf: () => null,
}
for (const k of ['platRowsAll', 'platComparisons', 'platToolIndex']) {
  Object.defineProperty(vm, k, { get() { return (catalogComputed as any)[k].call(this) } })
}
vm.platCapRow = verify

test('a comparison lists the providers that do the job, never a result poll', () => {
  expect(catalogComputed.platComparisonRows.call(vm).map((r: any) => r.id))
    .toEqual(['kitt.people.email.verify', 'enrow.people.email.verify'])
  expect(vm.platComparisons[0].provN).toBe(2)
})

test('the poll stays reachable under account and setup', () => {
  const poll = vm.platToolIndex.filter((t: any) => t.id === 'enrow.people.email.verify.get')
  expect(poll.map((t: any) => t.mgmt)).toEqual([true])
  expect(vm.platToolIndex.some((t: any) => t.id === 'enrow.people.email.verify')).toBe(false)
})

function withRouted(routed: any, team = { platDataTeam: 'acme', activeSlugNow: 'acme' }) {
  const self: any = { platComparison: { routed }, ...team }
  Object.defineProperty(self, 'platFree', { get() { return (catalogComputed as any).platFree.call(this) } })
  return self
}
const PAID = 'treg call treg.people.email.verify --data {}'
const FREE = 'treg call treg.people.email.verify:free --data {}'

test('the Smart Router card copies the :free line while free calls are left', () => {
  const left = withRouted({ id: 'treg.people.email.verify', call_template: PAID,
    daily_free: { left: 29, limit: 30, call_template: FREE } })
  expect(catalogComputed.platAutoLine.call(left).call_template).toBe(FREE)
  const unknown = withRouted({ id: 'treg.people.email.verify', call_template: PAID,
    daily_free: { left: null, limit: null, call_template: FREE } })
  expect(catalogComputed.platAutoLine.call(unknown).call_template).toBe(FREE)
})

test('the Smart Router card copies the paid line once free calls are used up, or on a job without them', () => {
  const usedUp = withRouted({ id: 'treg.people.email.verify', call_template: PAID, daily_free: { left: 0, limit: 30 } })
  expect(catalogComputed.platAutoLine.call(usedUp).call_template).toBe(PAID)
  const none = withRouted({ id: 'treg.people.email.verify', call_template: PAID })
  expect(catalogComputed.platFree.call(none)).toBe(null)
  expect(catalogComputed.platAutoLine.call(none).call_template).toBe(PAID)
})

test('a shelf asked for another team, or before the session resolved, offers nothing until asked again', () => {
  const routed = { id: 'treg.people.email.verify', call_template: PAID, daily_free: { left: 0, limit: 30 } }
  const switched = withRouted(routed, { platDataTeam: 'old-team', activeSlugNow: 'acme' })
  expect(catalogComputed.platFree.call(switched)).toBe(null)
  expect(catalogComputed.platAutoLine.call(switched).call_template).toBe(PAID)
  const beforeSession = withRouted({ ...routed, daily_free: { left: null, limit: null, call_template: FREE } },
    { platDataTeam: null, activeSlugNow: 'acme' })
  expect(catalogComputed.platFree.call(beforeSession)).toBe(null)
})

test('the shelf leads with the most used item, a comparison placed by its most used provider', () => {
  const tool = (id: string, usage_rank?: number) =>
    ({ title: id, description: id, endpoints: [{ id, provider: id, kind: 'data', cost: {}, usage_rank }] })
  const job = { ...verify, endpoints: verify.endpoints.map(e =>
    ({ ...e, usage_rank: ({ 'treg.people.email.verify': 1, 'enrow.people.email.verify': 5, 'kitt.people.email.verify': 3 } as any)[e.id] })) }
  const shelf: any = Object.create(vm, {
    platData: { value: { domains: [{ domain: 'contacts', rows: [tool('unused'), tool('fourth', 4), job, tool('second', 2)] }] } },
    platShelfIndex: { get() { return (catalogComputed as any).platShelfIndex.call(this) } },
  })
  expect(shelf.platShelfIndex.map((t: any) => t.title)).toEqual(['second', 'Verify an email address', 'fourth', 'unused'])
})
