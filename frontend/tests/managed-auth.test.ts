import { expect, test } from 'vitest'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import ManagedAuth from '../src/pages/team/ManagedAuth.vue'
import { amountOf, hostsOf, limitOf, wireOf } from '../src/pages/team/managedAuth'
import navigation from '../src/state/navigation.js'
import catalog from '../src/state/catalog.js'
import { provideDashboard } from '../src/state/context'
import endUsers from '../src/state/endUsers.js'

async function page(state: Record<string, unknown>, canRegister = true, enabled = true) {
  const data = {
    canRegister, endUsersOn: enabled,
    providers: [], endUsers: { list: [], page: 0, cursors: [null], next: null, total: 0, loading: false, loaded: true, err: '', open: {}, confirm: null, q: '', provider: '', attention: false, ...state },
  }
  const methods = {
    provName: (s: string) => ({ 'google-search-console': 'Google Search Console' } as Record<string, string>)[s] || s,
    endUserStatus: endUsers.endUserStatus,
    toggleEndUser: () => {}, confirmEndUserRemoval: () => {}, loadEndUsers: () => {}, filterEndUsers: () => {}, go: () => {},
  }
  const vm = { ...data, ...methods, $data: data, $options: { methods }, $nextTick: () => {} }
  return renderToString(createSSRApp({ provide: provideDashboard(vm as any), render: () => h(ManagedAuth) }).directive('dialog', {}))
}

test('an empty team is told how an end user gets on the list', async () => {
  expect(await page({})).toContain('/end-users/&lt;your-user-id&gt;/connect')
})

test('a team without Managed Auth turned on is told to ask for it', async () => {
  const html = await page({}, true, false)
  expect(html).toContain('not turned on for this team')
  expect(html).not.toContain('/end-users/')
})

test('each end user shows its connected providers, and an opened one its connections', async () => {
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

test('the dialog names the end user and the account that goes', async () => {
  const user = { end_user: 'cust_42', label: 'Ana Bakery', created_at: '2026-11-30T13:40:04', providers: ['google-search-console', 'instagram'] }
  const open = { cust_42: [{ provider: 'google-search-console', authorization_method: '', account: 'sc-domain:example.com' }] }
  const ask = async (provider: string) => (await page({ list: [user], open, confirm: { user, provider } })).split('role="dialog"')[1]
  const one = await ask('google-search-console')
  expect(one).toContain('Disconnect Google Search Console from “Ana Bakery”?')
  expect(one).toContain('cust_42')
  expect(one).toContain('sc-domain:example.com')
  expect(one).not.toContain('instagram')
  const all = await ask('')
  expect(all).toContain('Remove “Ana Bakery”?')
  expect(all).toContain('instagram')
})

test('a viewer sees end users but no remove buttons', async () => {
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

test('a labelled end user shows the label, its id, who added it and a flag when it needs attention', async () => {
  const html = await page({
    total: 1, open: { cust_42: [] },
    list: [{ end_user: 'cust_42', label: 'Acme Corp', created_by: 'backend@acme.test', needs_attention: true,
      created_at: '2026-11-30T13:40:04', providers: ['google-search-console'] }],
  })
  expect(html).toContain('Acme Corp')
  expect(html).toContain('cust_42')
  expect(html).toContain('Added by backend@acme.test')
  expect(html).toContain('Needs attention</span>')
  expect(html).toContain('1–1 of 1')
})

test('filters that match nobody offer to clear them instead of the getting-started text', async () => {
  const html = await page({ q: 'nobody' })
  expect(html).toContain('No end user matches')
  expect(html).not.toContain('No end users yet')
})

test('switching teams clears the previous team\'s end users and drops its late answers', async () => {
  let answer: (v: unknown) => void = () => {}
  const loads: string[] = []
  const vm: any = {
    view: 'orgs', orgTab: 'auth', endUsersOn: true, authed: true,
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
  expect(loads.at(-1)).toBe('/end-users?limit=20')  // the open view reloads for the new team
})

test('a connection waiting for its account choice is not shown as connected', () => {
  expect(endUsers.endUserStatus({ status: 'setup_required', needs_reconnect: false, expiry_state: 'fresh' })).toBe('Needs setup')
})

test('a removal answered after a team switch leaves the new team\'s end users alone', async () => {
  let answer = (_: unknown) => {}
  const mine = { end_user: 'cust_42', providers: ['instagram'] }
  const vm: any = {
    authed: true, view: 'connections',
    endUsers: { list: [mine], total: 1, open: {}, confirm: null, q: '', provider: '', err: '' },
    api: () => new Promise(r => { answer = r }),
    ...endUsers,
  }
  for (const provider of ['', 'instagram']) {
    vm.endUsers.confirm = { user: mine, provider }
    const removing = vm.confirmEndUserRemoval()
    vm.resetEndUsers()
    Object.assign(vm.endUsers, { list: [mine], total: 1 })
    answer({})
    await removing
    expect(vm.endUsers).toMatchObject({ list: [mine], total: 1, open: {} })
  }
})

test('the old address of the page opens the Managed Auth tab', () => {
  const vm: any = { ...catalog }
  globalThis.location = { hash: '#customers' } as any
  expect(vm.viewFromHash()).toBe('orgs')
  expect(vm.orgTab).toBe('auth')
  expect((navigation as any).tabUrl.call(vm, 'orgs')).toBe('/app#orgs/managed-auth')
})

test('a switch to a team without Managed Auth leaves the tab', () => {
  const vm: any = { view: 'orgs', orgTab: 'auth', endUsersOn: false, endUsers: {}, ...endUsers }
  vm.resetEndUsers()
  expect(vm.orgTab).toBe('members')
})

test('a limit reads from and writes to the wire', () => {
  for (const wire of [null, -1, 0, 2_500_000]) expect(wireOf(limitOf(wire, 1e6), 1e6)).toBe(wire)
  expect(wireOf({ mode: 'own', value: '' }, 1)).toBeNaN()  // custom with no number is not "no limit"
  expect(amountOf('', 1)).toBe(null)
  expect(amountOf('1.5', 1)).toBeNaN()
  expect(amountOf('-1', 1e6)).toBeNaN()
  expect(hostsOf(' app.example.com,\nexample.org ')).toEqual(['app.example.com', 'example.org'])
})

test('Next and Previous ask for the page each bookmark starts, and a filter starts again', async () => {
  const loads: string[] = []
  const vm: any = {
    authed: true, endUsers: { list: [], page: 0, cursors: [null], next: null, total: 0, open: {}, q: '', provider: '', attention: false },
    api: async (path: string) => {
      loads.push(path.split('limit=20')[1])
      const after = Number(new URLSearchParams(path.split('?')[1]).get('after') || 0)
      return { end_users: [{ end_user: 'cust_' + after }], next: after < 40 ? after + 20 : null, total: 43 }
    },
    ...endUsers,
  }
  for (const page of [0, 1, 2, 1, 0]) await vm.loadEndUsers(page)
  expect(loads).toEqual(['', '&after=20', '&after=40', '&after=20', ''])
  await vm.loadEndUsers(1)
  await vm.loadEndUsers()
  expect(vm.endUsers).toMatchObject({ page: 0, next: 20 })
})
