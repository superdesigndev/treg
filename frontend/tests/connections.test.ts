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
