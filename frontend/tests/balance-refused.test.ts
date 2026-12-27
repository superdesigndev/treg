import { expect, test, vi } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { compileTemplate, parse } from '@vue/compiler-sfc'
import { readFileSync } from 'node:fs'
import * as Vue from 'vue'
import billing from '../src/state/billing.js'
import billingComputed from '../src/state/billingComputed.js'

const { descriptor } = parse(readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8'))
const { code } = compileTemplate({ source: descriptor.template!.content, filename: 'App.vue', id: 'app',
  compilerOptions: { mode: 'function' } })
const renderApp = new Function('Vue', code)(Vue)

const refused = { org_id: 3, configured: true, card_on_file: true, balance_micro: 34_900, refused_banner_below_micro: 50_000,
  autotopup: { enabled: false, disabled_reason: null } }

// The real App template over a stand-in dashboard: every name not set here is empty.
async function page(billingState: any, state: Record<string, any> = {}) {
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  const ctx: any = { authed: true, bootReady: true, view: 'tools', orgTab: 'members', canAdmin: true, activeOrgId: 3,
    pendingInvites: [], welcome: {}, share: {}, billing: billingState, moneyGlance: billing.moneyGlance, money: billing.money, ...state }
  ctx.balanceRefused = billingComputed.balanceRefused.call(ctx)
  const proxy = new Proxy(ctx, { has: () => true, get: (t, k) => (k in t ? t[k] : undefined) })
  return renderToString(createSSRApp({ render: () => renderApp.call(proxy, proxy, [], {}, proxy, {}, proxy) }))
}
const said = 'so calls that cost more than this are refused'

test('an admin of a team refused for balance with an idle card reads it, with one button to Billing', async () => {
  const html = await page(refused)
  expect(html).toContain("This team's balance is $0.03, so calls that cost more than this are refused. A card is saved, but auto top-up is off.".replaceAll("'", '&#39;'))
  expect(html).toContain('Open Billing')
})

test.each([0, -20_000])('with nothing left (%i) it says paid calls are refused, never a negative balance', async micro => {
  const html = await page({ ...refused, balance_micro: micro })
  expect(html).toContain("This team&#39;s balance is $0.00, so paid calls are refused. A card is saved, but auto top-up is off.")
  expect(html).not.toContain(said)
})

test('the banner is still there on the Billing tab, without a button to where you are', async () => {
  const html = await page(refused, { view: 'orgs', orgTab: 'billing' })
  expect(html).toContain(said)
  expect(html).not.toContain('Open Billing')
})

test.each([
  ['the limit or more left', { ...refused, balance_micro: 50_000 }, {}],
  ['the banner turned off', { ...refused, balance_micro: 0, refused_banner_below_micro: 0 }, {}],
  ['a server that does not send the limit', { ...refused, refused_banner_below_micro: undefined }, {}],
  ['auto top-up on', { ...refused, autotopup: { enabled: true, disabled_reason: null } }, {}],
  ['auto top-up switched off by a decline', { ...refused, autotopup: { enabled: false, disabled_reason: 'card_declined' } }, {}],
  ['no saved card', { ...refused, card_on_file: false }, {}],
  ['no card payments on this server', { ...refused, configured: false }, {}],
  ['a member', refused, { canAdmin: false }],
  ['billing of the team just left', { ...refused, org_id: 4 }, {}],
  ['billing not loaded', null, {}],
])('no banner with %s', async (_, state, more) => {
  expect(await page(state, more)).not.toContain('auto top-up is off.')
})
