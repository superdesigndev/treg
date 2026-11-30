import { expect, test } from 'vitest'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import CustomersPage from '../src/pages/CustomersPage.vue'
import { provideDashboard } from '../src/state/context'
import endUsers from '../src/state/endUsers.js'

async function page(state: Record<string, unknown>, canRegister = true) {
  const data = {
    canRegister,
    endUsers: { list: [], next: null, loading: false, loaded: true, err: '', open: {}, confirm: null, ...state },
  }
  const methods = {
    provName: (s: string) => ({ 'google-search-console': 'Google Search Console' } as Record<string, string>)[s] || s,
    endUserStatus: endUsers.endUserStatus,
    toggleEndUser: () => {}, removeEndUser: () => {}, removeEndUserConnection: () => {}, loadEndUsers: () => {}, go: () => {},
  }
  const vm = { ...data, ...methods, $data: data, $options: { methods }, $nextTick: () => {} }
  return renderToString(createSSRApp({ provide: provideDashboard(vm as any), render: () => h(CustomersPage) }))
}

test('an empty team is told how a customer gets on the list', async () => {
  expect(await page({})).toContain('/end-users/&lt;your-customer-id&gt;/connect')
})

test('each customer shows its connected providers, and an opened one its connections', async () => {
  const html = await page({
    list: [{ end_user: 'cust_42', created_at: '2026-11-30T13:40:04', providers: ['google-search-console'] }],
    open: { cust_42: [{ provider: 'google-search-console', authorization_method: '', account: 'sc-domain:example.com',
      status: 'unknown', expiry_state: 'fresh', needs_reconnect: false, connected_at: '2026-11-30T13:41:38' }] },
  })
  expect(html).toContain('cust_42')
  expect(html).toContain('Google Search Console')
  expect(html).toContain('sc-domain:example.com')
  expect(html).toContain('Connected')
  expect(html).toContain('Disconnect')
})

test('a viewer sees customers but no remove buttons', async () => {
  const html = await page({ list: [{ end_user: 'cust_42', created_at: '2026-11-30T13:40:04', providers: [] }] }, false)
  expect(html).toContain('cust_42')
  expect(html).not.toContain('Remove')
})

test('a connection that cannot renew reads as needing a reconnect', () => {
  expect(endUsers.endUserStatus({ needs_reconnect: true, expiry_state: 'expiring', status: 'ok' })).toBe('Needs reconnect')
  expect(endUsers.endUserStatus({ needs_reconnect: false, expiry_state: 'expired', status: 'ok' })).toBe('Needs reconnect')
  expect(endUsers.endUserStatus({ needs_reconnect: false, expiry_state: 'fresh', status: 'invalid' })).toBe('Not working')
  expect(endUsers.endUserStatus({ needs_reconnect: false, expiry_state: 'fresh', status: 'unknown' })).toBe('Connected')
})
