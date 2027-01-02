import { expect, test, vi } from 'vitest'
import { ApiError } from '../src/api'
import connections from '../src/state/connections.js'

test('YouTube quota exhaustion gets customer-facing copy without the upstream error', async () => {
  const vm: any = {
    resPick: null,
    connErr: '',
    connProvider: () => ({ resource_label: 'channel', resource_plural: 'channels' }),
    api: vi.fn().mockRejectedValue(new ApiError(502, { code: 'youtube_quota_exceeded' })),
  }

  await connections.openResources.call(vm, { id: 12, provider: 'youtube' })

  expect(vm.resPick.loading).toBe(false)
  expect(vm.resPick.err).toContain('We’ve requested a higher limit')
  expect(vm.resPick.err).not.toContain('403')
  expect(vm.resPick.err).not.toContain('quotaExceeded')
})

const levels = (tiers: Record<string, string[]>) => ({
  service: 'x', capabilities: Object.keys(tiers).sort(), default_capability: 'write',
  scope_detail: Object.fromEntries(Object.entries(tiers).map(([cap, scopes]) => [cap, scopes.map(scope => ({ scope, label: scope }))])),
})
const reconnectAsksFor = async (provider: any, connection: any) => {
  const vm: any = { providers: [provider], ...connections, connectProvider: vi.fn() }
  await connections.reconnect.call(vm, { id: 7, provider: 'x', ...connection })
  return vm.connectProvider.mock.calls[0][1]
}

test('reconnecting never asks for less than the connection holds', async () => {
  const x = levels({ read: ['tweet.read'], write: ['tweet.read', 'tweet.write', 'bookmark.read'] })

  expect(await reconnectAsksFor(x, { scopes: ['tweet.read'], capabilities: ['read'] })).toBe('read')
  // granted before `write` gained bookmark.read, so only `read` still counts as satisfied
  expect(await reconnectAsksFor(x, { scopes: ['tweet.read', 'tweet.write'], capabilities: ['read'] })).toBe('write')
  expect(await reconnectAsksFor(x, { scopes: ['tweet.read', 'tweet.write', 'bookmark.read'], capabilities: ['read', 'write'] })).toBe('write')
  expect(await reconnectAsksFor(x, { scopes: ['tweet.read', 'implied.extra'], capabilities: ['read'] })).toBe('read')
})

test('reconnecting one sign-in method stays within its levels', async () => {
  const provider = {
    ...levels({ read: ['basic'], manage: ['basic', 'publish'], 'page-tools': ['pages'] }),
    authorization_methods: [{ name: 'login', capabilities: ['read', 'manage'] }],
  }

  expect(await reconnectAsksFor(provider, { authorization_method: 'login', scopes: ['basic', 'publish'], capabilities: ['read'] })).toBe('manage')
})

test('a failed OAuth renewal overrides the last successful probe', () => {
  const row = { kind: 'oauth', health: 'ok', expiry_state: 'fresh', last_error: 'token endpoint answered 400' }
  expect(connections.connState(row).label).toBe('Renewal failed')
  expect(connections.connState({ ...row, needs_reconnect: true }).label).toBe('Reconnect needed')
  expect(connections.connState({ ...row, last_error: '' }).label).toBe('Working')
})

test('handle labels group only matching IDs on the same sign-in method', async () => {
  const { default: computed } = await import('../src/state/connectionsComputed.js')
  const account = { provider: 'instagram', resource_ref: '123', account_handle: 'one', authorization_method: 'instagram-login' }
  const rows = computed.connAccounts.call({
    ...connections, namedKeys: [], providerIndex: new Map([['instagram', { display_name: 'Instagram' }]]),
    connections: [
      { ...account, id: 1, name: 'original' },
      { ...account, id: 2, name: 'copy', account_handle: 'renamed' },
      { ...account, id: 3, name: 'page', authorization_method: 'facebook-page' },
      { ...account, id: 4, name: 'other', resource_ref: '456' },
      { ...account, id: 5, name: 'unknown', resource_ref: '', account_handle: '' },
    ],
  })
  expect(rows.map((row: any) => [row.handle, row.duplicates])).toEqual([
    ['@one', ['copy']], ['@renamed', ['original']], ['@one', []], ['@one', []], ['', []],
  ])
})

test('enabling access targets the original connection', async () => {
  const provider = { service: 'google-search-console' }
  const conn = { provider: provider.service, id: 5 }
  const vm = { providers: [provider], connectProvider: vi.fn() }
  await connections.enableCapability.call(vm, conn, 'write')
  expect(vm.connectProvider).toHaveBeenCalledWith(provider, 'write', conn)
})

test('display names never become handles or determine which accounts match', async () => {
  const { default: computed } = await import('../src/state/connectionsComputed.js')
  const account = { provider: 'linkedin', account_identity: true, resource_name: 'Sam', resource_ref: 'urn:li:person:1' }
  const rows = computed.connAccounts.call({
    ...connections, namedKeys: [], providerIndex: new Map([['linkedin', { display_name: 'LinkedIn' }]]),
    connections: [
      { ...account, id: 1, name: 'first' },
      { ...account, id: 2, name: 'copy', resource_name: 'Samuel' },
      { ...account, id: 3, name: 'other', resource_ref: 'urn:li:person:2' },
    ],
  })
  expect(rows.map((row: any) => [row.handle, row.duplicates])).toEqual([
    ['', ['copy']], ['', ['first']], ['', []],
  ])
})

test('X renewals preserve the selected level even when the token omits media access', async () => {
  const write = ['tweet.read', 'tweet.write', 'bookmark.read', 'bookmark.write']
  const provider = levels({ read: ['tweet.read'], write: [...write, 'media.write'], messages: [...write, 'media.write', 'dm.read', 'dm.write'] })
  expect(await reconnectAsksFor(provider, { scopes: write })).toBe('write')
  expect(await reconnectAsksFor(provider, { scopes: [...write, 'dm.read', 'dm.write'] })).toBe('messages')
  const conn = { scopes: ['tweet.read', 'dm.read'], missing_capabilities: ['messages', 'write'] }
  expect(connections.capOptions({ provider, conn })).toEqual(['messages'])
})
