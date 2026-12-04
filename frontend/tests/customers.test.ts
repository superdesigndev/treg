import { expect, test } from 'vitest'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import CustomersPage from '../src/pages/CustomersPage.vue'
import { provideDashboard } from '../src/state/context'
import endUsers from '../src/state/endUsers.js'

async function page(state: Record<string, unknown>, canRegister = true, enabled = true) {
  const data = {
    canRegister, endUsersOn: enabled,
    providers: [], endUsers: { list: [], next: null, total: 0, loading: false, loaded: true, err: '', open: {}, confirm: null, q: '', provider: '', attention: false, ...state },
  }
  const methods = {
    provName: (s: string) => ({ 'google-search-console': 'Google Search Console' } as Record<string, string>)[s] || s,
    endUserStatus: endUsers.endUserStatus,
    toggleEndUser: () => {}, removeEndUser: () => {}, removeEndUserConnection: () => {}, loadEndUsers: () => {}, filterEndUsers: () => {}, go: () => {},
  }
  const vm = { ...data, ...methods, $data: data, $options: { methods }, $nextTick: () => {} }
  return renderToString(createSSRApp({ provide: provideDashboard(vm as any), render: () => h(CustomersPage) }))
}

test('an empty team is told how a customer gets on the list', async () => {
  expect(await page({})).toContain('/end-users/&lt;your-customer-id&gt;/connect')
})

test('a team without customers turned on is told to ask for it', async () => {
  const html = await page({}, true, false)
  expect(html).toContain('not turned on for this team')
  expect(html).not.toContain('/end-users/')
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

test('a labelled customer shows the label, its id, who added it and a flag when it needs attention', async () => {
  const html = await page({
    total: 1,
    list: [{ end_user: 'cust_42', label: 'Acme Corp', created_by: 'backend@acme.test', needs_attention: true,
      created_at: '2026-11-30T13:40:04', providers: ['google-search-console'] }],
  })
  expect(html).toContain('Acme Corp')
  expect(html).toContain('cust_42')
  expect(html).toContain('added by backend@acme.test')
  expect(html).toContain('Needs attention</span>')
  expect(html).toContain('Showing 1 of 1')
})

test('filters that match nobody offer to clear them instead of the getting-started text', async () => {
  const html = await page({ q: 'nobody' })
  expect(html).toContain('No customer matches')
  expect(html).not.toContain('No customers yet')
})

test('switching teams clears the previous team\'s customers and drops its late answers', async () => {
  let answer: (v: unknown) => void = () => {}
  const loads: string[] = []
  const vm: any = {
    view: 'customers', authed: true,
    endUsers: { list: [{ end_user: 'cust_42' }], next: '9', total: 3, loading: false, loaded: true, err: '',
      open: {}, confirm: 'cust_42', q: '', provider: '', attention: false },
    api: (path: string) => { loads.push(path); return path.startsWith('/end-users/') ? new Promise(r => { answer = r }) : Promise.resolve({ end_users: [], next: null, total: 0 }) },
    ...endUsers,
  }
  const opening = vm.toggleEndUser('cust_42')   // asked on the old team
  vm.resetEndUsers()
  expect(vm.endUsers.list).toEqual([])
  expect(vm.endUsers.confirm).toBe(null)
  answer({ connections: [{ provider: 'old-team' }] })
  await opening
  expect(vm.endUsers.open).toEqual({})
  expect(loads.at(-1)).toBe('/end-users?limit=50')  // the open view reloads for the new team
})

test('a connection waiting for its account choice is not shown as connected', () => {
  expect(endUsers.endUserStatus({ status: 'setup_required', needs_reconnect: false, expiry_state: 'fresh' })).toBe('Needs setup')
})

test('a removal answered after a team switch leaves the new team\'s customers alone', async () => {
  let answer = (_: unknown) => {}
  const mine = { end_user: 'cust_42', providers: ['instagram'] }
  const vm: any = {
    authed: true, view: 'connections',
    endUsers: { list: [mine], total: 1, open: {}, confirm: null, q: '', provider: '', err: '' },
    api: () => new Promise(r => { answer = r }),
    ...endUsers,
  }
  for (const remove of [() => vm.removeEndUser('cust_42'), () => vm.removeEndUserConnection('cust_42', 'instagram')]) {
    await remove()           // the first click arms
    const removing = remove()
    vm.resetEndUsers()
    Object.assign(vm.endUsers, { list: [mine], total: 1 })
    answer({})
    await removing
    expect(vm.endUsers).toMatchObject({ list: [mine], total: 1, open: {} })
  }
})
