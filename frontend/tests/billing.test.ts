import { afterEach, expect, test, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { compileTemplate, parse } from '@vue/compiler-sfc'
import * as Vue from 'vue'
import { renderToString } from 'vue/server-renderer'
import activity from '../src/state/activity.js'
import billing, { TOPUP_POLLS } from '../src/state/billing.js'
import billingComputed from '../src/state/billingComputed.js'

const glance = (micro: number) => billing.moneyGlance.call({ money: billing.money }, micro)

test('the top bar balance shows cents and never rounds up', () => {
  expect(glance(24_485_672)).toBe('$24.48')
  expect(glance(24_999_999)).toBe('$24.99')
  expect(glance(1_000_000)).toBe('$1.00')
})

test('a balance under a cent says so rather than reading as nothing', () => {
  expect(glance(4_200)).toBe('<$0.01')
  expect(glance(0)).toBe('$0.00')
  expect(glance(-1_234_567)).toBe('-$1.23')
})

test('the Usage spend card reads to the cent, never rounded up, and shows any spend under a cent', () => {
  expect(glance(228_470_706)).toBe('$228.47')   // was $228.470706
  expect(glance(4_200)).toBe('<$0.01')
  expect(glance(0)).toBe('$0.00')
})

const tiers = { billing: { topup: { bonus_tiers: { '10': 0, '50': 5, '100': 10, '200': 15 } } } }
const next = (usd: number) => billing.nextBonusTier.call(tiers, usd)

test('the next bonus tier is the cheapest amount that earns more', () => {
  expect(next(10)).toEqual({ usd: 50, pct: 5 })
  expect(next(50)).toEqual({ usd: 100, pct: 10 })
  expect(next(150)).toEqual({ usd: 200, pct: 15 })
  expect(next(200)).toBeNull()
})

function stripeReturn(balances: (number | null)[], baseline?: number) {
  const data = new Map<string, string>()
  vi.stubGlobal('window', { localStorage: {
    getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => { data.set(k, v) },
    removeItem: (k: string) => { data.delete(k) },
  } })
  let reads = 0
  const ctx: any = {
    ...billing, canAdmin: true, activeOrgId: 3, topupPollMs: 0, billing: { balance_micro: baseline },
    billingNote: '', ticket: () => () => true,
    api: async () => {
      const b = balances[Math.min(reads++, balances.length - 1)]
      if (b === null) throw new Error('down')
      return { org_id: 3, balance_micro: b }
    },
  }
  if (baseline !== undefined) ctx._keepTopupBaseline()
  return { ctx, reads: () => reads }
}

afterEach(() => { vi.unstubAllGlobals() })

test('a top-up return says how much arrived once the balance moves', async () => {
  const { ctx } = stripeReturn([2_000_000, 2_000_000, null, 22_000_000], 2_000_000)
  await ctx.followStripeReturn('topup-success')
  expect(ctx.billingNote).toBe('Added $20.00 to your balance.')
  expect(ctx.billing.balance_micro).toBe(22_000_000)
})

test('a webhook that beat the browser back still reads as added', async () => {
  const { ctx, reads } = stripeReturn([12_000_000], 2_000_000)
  await ctx.followStripeReturn('topup-success')
  expect(ctx.billingNote).toBe('Added $10.00 to your balance.')
  expect(reads()).toBe(1)
})

test('the balance check stops after a bounded number of reads', async () => {
  const { ctx, reads } = stripeReturn([2_000_000], 2_000_000)
  await ctx.followStripeReturn('topup-success')
  expect(reads()).toBe(TOPUP_POLLS)
  expect(ctx.billingNote).toMatch(/^Payment received\. It can take a minute/)
})

test('a cancelled payment says nothing was charged and reads nothing', async () => {
  const { ctx, reads } = stripeReturn([1])
  await ctx.followStripeReturn('topup-cancelled')
  expect(ctx.billingNote).toBe('Payment cancelled. Nothing was charged.')
  expect(reads()).toBe(0)
})

test('the withheld-credit line shows only while the active team has nothing to spend', async () => {
  const { default: computed } = await import('../src/state/billingComputed.js')
  const held = (state: any) => computed.signupCreditHeld.call({ signupCredit: 'withheld', activeOrgId: 1, ...state })
  expect(held({ billing: { org_id: 1, balance_micro: 0 } })).toBe(true)
  expect(held({ billing: { org_id: 1, balance_micro: 5_000_000 } })).toBe(false)
  expect(held({ billing: { org_id: 2, balance_micro: 0 } })).toBe(false)
  expect(held({ billing: null })).toBe(false)
  expect(held({ signupCredit: 'granted', billing: { org_id: 1, balance_micro: 0 } })).toBe(false)
})

const amountErr = (autoAmount: unknown, min_usd = 10) =>
  billingComputed.autoAmountErr.call({ billing: { topup: { min_usd } }, autoAmount })

test('the refill field takes its minimum from the server', () => {
  expect(amountErr(9)).toBe('The smallest refill is $10.')
  expect(amountErr('')).toBe('The smallest refill is $10.')
  expect(amountErr(10)).toBe('')
  expect(amountErr(20, 25)).toBe('The smallest refill is $25.')
})

function autoForm(over: object, api: () => Promise<unknown>) {
  let asked = 0
  const ctx: any = {
    ...billing, billing: { topup: { min_usd: 10 }, autotopup: {} }, err: '', autoErr: '', autoAmountErr: '',
    autoAmount: 20, autoThreshold: 5, autoPerHour: 5, autoMonthlyCap: '', billingBusy: false,
    api: async () => { asked++; return api() }, ...over,
  }
  return { ctx, asked: () => asked }
}

test('a refused auto top-up setting is said in the form, not at the top of the page', async () => {
  const refused = async () => { throw { detail: 'the minimum top-up is $10 (card fees eat a smaller one)' } }
  const { ctx } = autoForm({}, refused)
  await ctx.setAuto(true)
  expect(ctx.autoErr).toBe('Auto top-up change failed: the minimum top-up is $10 (card fees eat a smaller one)')
  expect(ctx.err).toBe('')
  expect(ctx.billingBusy).toBe(false)

  const off = autoForm({}, refused)
  await off.ctx.setAuto(false)
  expect(off.ctx.err).toContain('Auto top-up change failed')
  expect(off.ctx.autoErr).toBe('')
})

test('an amount under the minimum is not sent', async () => {
  const { ctx, asked } = autoForm({ autoAmount: 5, autoAmountErr: 'The smallest refill is $10.' }, async () => ({}))
  await ctx.setAuto(true)
  expect(asked()).toBe(0)
})

// Render the real Billing tab against a stand-in dashboard: every other name answers something harmless.
function billingTab(autotopup: object, portal = true, credits: object[] = []) {
  const { descriptor } = parse(readFileSync(new URL('../src/pages/TeamPage.vue', import.meta.url), 'utf8'))
  const { code } = compileTemplate({ source: descriptor.template!.content, filename: 'TeamPage.vue', id: 'tp',
    compilerOptions: { mode: 'function' } })
  const render = new Function('Vue', code)(Vue)
  const state: Record<string, any> = { view: 'org', canAdmin: true, orgTab: 'billing', money: billing.money, bhist: { ok: true, items: [], credits },
    billing: { configured: true, portal, balance_micro: 0, topup: { min_usd: 10, bonus_tiers: {} },
      autotopup: { enabled: false, ...autotopup } } }
  const ctx = new Proxy(state, { has: () => true,
    get: (t, k) => (k in t ? t[k as string] : typeof k === 'symbol' ? undefined : () => '') })
  return renderToString(Vue.createSSRApp({ render: () => render.call(ctx, ctx, [], {}, ctx, {}, ctx) }))
}

test('auto top-up switched off after declines says so in words and offers the card', async () => {
  const off = { disabled_reason: 'max_attempts:card_declined', disabled_message: 'Your card was declined. Update your card.' }
  const html = await billingTab(off)
  expect(html).toContain('Your card was declined. Update your card.')
  expect(html).toContain('Update card</button>')
  expect(html).not.toContain('max_attempts')
  expect(await billingTab(off, false)).not.toContain('Update card</button>')
  const unnamed = await billingTab({ disabled_reason: 'some_new_code' })
  expect(unnamed).toContain('switched off after a payment problem')
  expect(unnamed).not.toContain('some_new_code')
})

// The rows themselves are checked in a browser: e2e/layout.spec.ts.
test('the credits section shows only when the team has one', async () => {
  const credit = { id: 1, amount_micro: 220_000, created_at: '', note: 'Charged by mistake.' }
  expect(await billingTab({}, true, [credit])).toContain('Credits from treg')
  expect(await billingTab({})).not.toContain('Credits from treg')
})

function statementPage(reportFile: (path: string) => Promise<Blob>) {
  const link = { href: '', download: '', click: vi.fn() }
  vi.stubGlobal('document', { createElement: () => link })
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:statement', revokeObjectURL: () => {} }))
  const ctx: any = { ...billing, rangeQuery: activity.rangeQuery, activeOrg: { slug: 'acme' }, reportFile: vi.fn(reportFile),
    statementRange: { preset: 'custom', from: '2026-03-01', to: '2026-03-31' }, statementBusy: false, statementErr: 'old' }
  return { ctx, link }
}

test('Export PDF downloads the chosen period', async () => {
  const { ctx, link } = statementPage(async () => new Blob(['%PDF']))
  await ctx.exportStatement()
  expect(ctx.reportFile).toHaveBeenCalledWith('/billing/statement.pdf?from=2026-03-01&to=2026-03-31')
  expect(link).toMatchObject({ href: 'blob:statement', download: 'treg-statement-acme-2026-03-01-to-2026-03-31.pdf' })
  expect(link.click).toHaveBeenCalledOnce()
  expect(ctx).toMatchObject({ statementBusy: false, statementErr: '' })
})

test('a failed export says why, downloads nothing and can be tried again', async () => {
  const { ctx, link } = statementPage(async () => { throw { status: 422, detail: 'from must not be after to' } })
  await ctx.exportStatement()
  expect(link.click).not.toHaveBeenCalled()
  expect(ctx).toMatchObject({ statementBusy: false, statementErr: 'from must not be after to' })
})
