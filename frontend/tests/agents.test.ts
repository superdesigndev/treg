import { afterAll, afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { markRaw, nextTick, reactive, watch } from 'vue'
import computed from '../src/state/agentsComputed.js'
import controller from '../src/state/controller.js'
import { credentialIssueComputed } from '../src/state/credentialIssues.js'
import keys from '../src/state/keys.js'
import team from '../src/state/team.js'
import { parseToolAccess } from '../src/toolAccess'

const stored = vi.hoisted(() => new Map<string, string>())
vi.hoisted(() => {
  vi.stubGlobal('location', { origin: 'http://localhost' })
  vi.stubGlobal('window', { localStorage: {
    getItem: (k: string) => stored.get(k) ?? null, setItem: (k: string, v: string) => { stored.set(k, v) },
    removeItem: (k: string) => { stored.delete(k) },
  } })
})
afterAll(() => vi.unstubAllGlobals())

const issued = (key = 7) => ({ user_id: 3, api_key_id: key, org_id: 1, name: 'bot', connected: false })
const deferred = <T = any>() => {
  let resolve!: (value: T) => void
  let reject!: (error: any) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
const cleanup: (() => void)[] = []

function dashboard() {
  const vm: any = reactive({
    ...controller.methods, resetEndUsers: () => {}, orgSequence: 0, keyNotices: {}, spendFilter: { key: '' },
    apiKeys: [{ ...key }], get currentAgentKeys() { return computed.currentAgentKeys.call(this) },
    elements: markRaw({}), credentialIssues: {}, activeSlug: 'team', sessionMode: true,
    view: 'orgs', canAdmin: true, orgTab: 'members',
    agents: [{ user_id: 3, connected: true }],
    agentName: 'bot', agentCap: -1, agentRole: 'member', agentAccess: parseToolAccess(null, []),
    projects: [], accessNames: [], agentProjSel: {},
    api: vi.fn().mockResolvedValue({ connected: false }),
    loadOrgAdmin: vi.fn().mockResolvedValue(undefined), loadApiKeys: vi.fn().mockResolvedValue(undefined),
    loadAll: vi.fn(), loadPlatforms: vi.fn(), intercomUpdate: vi.fn(), resetRenameForm: vi.fn(), connected: () => true,
    get activeSlugNow() { return this.activeSlug },
    get activeOrg() { return { slug: this.activeSlug, org_id: this.activeSlug === 'team' ? 1 : 2 } },
    get activeOrgId() { return this.activeOrg.org_id },
    get credentialIssue() { return credentialIssueComputed.credentialIssue.call(this) },
    get newAgent() { return credentialIssueComputed.newAgent.call(this) },
    get newApiKey() { return credentialIssueComputed.newApiKey.call(this) },
    get agentConnectionTarget() { return computed.agentConnectionTarget.call(this) },
    get agentConnected() { return computed.agentConnected.call(this) },
  })
  cleanup.push(watch(() => vm.agentConnectionTarget, () => controller.watch.agentConnectionTarget.call(vm)))
  const scope = controller.watch.credentialScope
  cleanup.push(watch(() => controller.computed.credentialScope.call(vm),
    (next, previous) => scope.handler.call(vm, next, previous), { flush: scope.flush }))
  cleanup.push(() => vm.clearCredentialIssues())
  return vm
}

function ready(vm: any, result = issued()) {
  vm.credentialIssues[vm.activeOrgId] = { org_id: vm.activeOrgId, org: vm.activeSlugNow, type: 'agent', status: 'ready', result }
}

beforeEach(() => { vi.useFakeTimers(); vi.clearAllMocks(); stored.clear() })
afterEach(() => { cleanup.splice(0).forEach(fn => fn()); vi.useRealTimers() })

test('initial Team loading still fetches the full roster; waiting polls only the new key', async () => {
  const vm = dashboard()
  vm.api.mockResolvedValue([])
  vm.loadApiKeys = keys.loadApiKeys
  await team.loadOrgAdmin.call(vm)
  expect(vm.api.mock.calls.map(([path]: [string]) => path)).toEqual(expect.arrayContaining([
    '/orgs/1/members', '/orgs/1/agents', '/orgs/1/agents/observed', '/orgs/1/api-keys/spend',
  ]))
  vm.api.mockClear().mockResolvedValue({ connected: false })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(9000)
  expect(vm.api).toHaveBeenCalledTimes(3)
  for (const [path, options] of vm.api.mock.calls) {
    expect(path).toBe('/orgs/1/agents/3/connection?api_key_id=7')
    expect(options.signal).toBeInstanceOf(AbortSignal)
    expect(options.cache).toBe('no-store')
  }
  expect(vm.loadOrgAdmin).not.toHaveBeenCalled()
})

test.each(['create', 'rotate'] as const)('%s refreshes once and detects only the issued credential', async action => {
  const vm = dashboard()
  vm.api.mockResolvedValueOnce(responseFor(action)).mockResolvedValueOnce({ connected: false }).mockResolvedValue({ connected: true })
  await issue(vm, action)
  await nextTick()
  expect(vm.loadOrgAdmin).toHaveBeenCalledTimes(1)
  expect(vm.agentConnected).toBe(false) // Lifetime roster history must not satisfy a new key.
  await vi.advanceTimersByTimeAsync(3000)
  expect(vm.agentConnected).toBe(true)
  await vi.advanceTimersByTimeAsync(120000)
  expect(vm.api).toHaveBeenCalledTimes(3)
})

test('the API Keys rotation card uses the replacement key id and stops when dismissed', async () => {
  const vm = dashboard()
  vm.api.mockResolvedValueOnce({ id: 8, secret: 'replacement' }).mockResolvedValue({ connected: false })
  await vm.keyAction(key, 'rotate')
  await nextTick()
  expect(vm.loadOrgAdmin).toHaveBeenCalledTimes(1)
  await vi.advanceTimersByTimeAsync(3000)
  expect(vm.api).toHaveBeenLastCalledWith('/orgs/1/agents/3/connection?api_key_id=8', expect.anything())
  const signal = vm.api.mock.lastCall[1].signal
  vm.dismissCredentialIssue()
  await nextTick()
  expect(signal.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(9000)
  expect(vm.api).toHaveBeenCalledTimes(3)
})

test('slow responses never overlap, even when resume is called again', async () => {
  const vm = dashboard(), response = deferred()
  vm.api.mockReturnValue(response.promise)
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(3000)
  vm.resumeAgentPoll()
  await vi.advanceTimersByTimeAsync(60000)
  expect(vm.api).toHaveBeenCalledTimes(1)
  response.resolve({ connected: false })
  await vi.advanceTimersByTimeAsync(2999)
  expect(vm.api).toHaveBeenCalledTimes(1)
  await vi.advanceTimersByTimeAsync(1)
  expect(vm.api).toHaveBeenCalledTimes(2)
})

test('leaving aborts the pending request; returning resumes and ignores the old success', async () => {
  const vm = dashboard(), old = deferred()
  vm.api.mockReturnValueOnce(old.promise).mockResolvedValue({ connected: false })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(3000)
  const signal = vm.api.mock.lastCall[1].signal
  vm.view = 'catalog'
  vm.stopAgentPoll() // TeamPage.beforeUnmount
  expect(signal.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(30000)
  expect(vm.api).toHaveBeenCalledTimes(1)
  vm.view = 'orgs'
  vm.resumeAgentPoll() // TeamPage.mounted
  old.resolve({ connected: true }) // Also safe with a transport that ignores abort.
  await vi.advanceTimersByTimeAsync(3000)
  expect(vm.agentConnected).toBe(false)
  expect(vm.api).toHaveBeenCalledTimes(2)
  vm.api.mockResolvedValue({ connected: true })
  await vi.advanceTimersByTimeAsync(3000)
  expect(vm.agentConnected).toBe(true)
})

test('switching org cancels immediately and ignores stale responses even after switching back', async () => {
  const vm = dashboard(), old = deferred()
  vm.api.mockReturnValueOnce(old.promise).mockResolvedValue({ connected: false })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(3000)
  const signal = vm.api.mock.lastCall[1].signal
  vm.switchOrg({ slug: 'other' })
  expect(signal.aborted).toBe(true)
  vm.activeSlug = 'other'
  await nextTick()
  vm.switchOrg({ slug: 'team' })
  vm.activeSlug = 'team'
  await nextTick()
  old.resolve({ connected: true })
  await vi.advanceTimersByTimeAsync(9000)
  expect(vm.newAgent?.api_key_id).toBe(7)
  expect(vm.agentConnected).toBe(false)
  expect(vm.api.mock.calls.filter(([path]: [string]) => path.includes('/connection?'))).toHaveLength(5)
})

test('automatic active-org changes cancel a poll without switchOrg', async () => {
  const vm = dashboard(), response = deferred()
  vm.api.mockReturnValue(response.promise)
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(3000)
  const signal = vm.api.mock.lastCall[1].signal
  vm.activeSlug = 'other'
  await nextTick()
  expect(signal.aborted).toBe(true)
  response.resolve({ connected: true })
  await vi.advanceTimersByTimeAsync(6000)
  expect(vm.agentConnected).toBe(false)
  expect(vm.api).toHaveBeenCalledTimes(1)
})

test('a replaced card is not updated by the previous request or stopped by its completion', async () => {
  const vm = dashboard(), old = deferred()
  vm.api.mockReturnValueOnce(old.promise).mockResolvedValue({ connected: false })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(3000)
  const signal = vm.api.mock.lastCall[1].signal
  ready(vm, issued(8))
  await nextTick()
  expect(signal.aborted).toBe(true)
  old.reject(new DOMException('Aborted', 'AbortError'))
  await vi.advanceTimersByTimeAsync(6000)
  expect(vm.agentConnected).toBe(false)
  expect(vm.api).toHaveBeenCalledTimes(3)
  expect(vm.api).toHaveBeenLastCalledWith('/orgs/1/agents/3/connection?api_key_id=8', expect.anything())
})

test.each([401, 403, 404])('status %s stops a no-longer-authorized or removed key', async status => {
  const vm = dashboard()
  vm.api.mockRejectedValue({ status })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(120000)
  expect(vm.api).toHaveBeenCalledTimes(1)
  expect(vm.agentConnected).toBe(false)
})

test.each([false, true])('unconnected/error polling is bounded at 40 attempts (error=%s)', async error => {
  const vm = dashboard()
  if (error) vm.api.mockRejectedValue({ status: 503 })
  ready(vm)
  await nextTick()
  await vi.advanceTimersByTimeAsync(240000)
  expect(vm.api).toHaveBeenCalledTimes(40)
  expect(vm.elements.agentPoll).toBeNull()
})

const actions = ['create', 'rotate', 'keyAction'] as const
type IssueAction = typeof actions[number]
const agent = { user_id: 3, name: 'bot', role: 'member', daily_call_cap: -1 }
const key = { id: 7, user_id: 3, state: 'active', can_rotate: true, kind: 'agent', assigned_type: 'agent', assigned_name: 'bot' }
const responseFor = (action: IssueAction, id = 8) => action !== 'create'
  ? { id, state: 'active', secret: `test-secret-${id}` }
  : { ...issued(id), token: `test-secret-${id}` }
function issue(vm: any, action: IssueAction, keyId = 7) {
  vm.agentAccess = parseToolAccess(null, []); vm.agentName = 'bot'
  if (action === 'rotate' && !vm.apiKeys.length) vm.apiKeys = [{ ...key }]
  return action === 'create' ? vm.createAgent() : action === 'rotate'
    ? vm.rotateAgent(agent, { org_id: vm.activeOrgId, user_id: 3, key_id: 7, state: 'active' }) : vm.keyAction({ ...key, id: keyId }, 'rotate')
}
const shown = (vm: any) => vm.newAgent?.token || vm.newApiKey?.secret
const posts = (vm: any) => vm.api.mock.calls.filter(([, options]: [string, any]) => options?.method === 'POST')
async function switchTeam(vm: any, slug: string) {
  vm.switchOrg({ slug }); await nextTick()
}

describe('key actions blocked by a retained issuance', () => {
  test.each(['disable', 'enable', 'revoke', 'hide', 'rotate'])('%s reports the guard at both request and execution boundaries', async action => {
    const vm = dashboard()
    ready(vm)
    vm.keyMenu = { key }
    vm.keyConfirm = null
    vm.requestKeyAction(key, action)
    expect(vm.keyConfirm).toBeNull()
    expect(vm.keyMenu).not.toBeNull()
    expect(vm.keyErr).toBe(vm.keyActionBlockReason())
    expect(vm.keyErr).toContain('retained key result')
    vm.keyErr = ''
    await vm.keyAction(key, action)
    expect(vm.keyErr).toBe(vm.keyActionBlockReason())
    expect(vm.api).not.toHaveBeenCalled()
  })

  test.each(['disable', 'revoke', 'hide'])('%s keeps an open confirmation when an issuance appears and requires a fresh confirmation', async action => {
    const vm = dashboard()
    vm.requestKeyAction(key, action)
    const confirmation = vm.keyConfirm
    ready(vm)
    await vm.confirmKeyAction()
    expect(vm.keyConfirm).toBe(confirmation)
    expect(vm.keyErr).toContain('retained key result')
    expect(vm.api).not.toHaveBeenCalled()
    vm.dismissCredentialIssue() // the existing explicit acknowledgement, not an automatic bypass
    await nextTick()
    expect(vm.api).not.toHaveBeenCalled()
    expect(vm.keyConfirm).toBe(confirmation)
    await vm.confirmKeyAction()
    expect(vm.keyConfirm).toBeNull()
    expect(posts(vm)).toEqual([[`/orgs/1/api-keys/7/${action}`, { method: 'POST' }]])
    expect(vm.keyErr).toBe('')
  })
})

describe('credential results survive navigation without repeating the write', () => {
  test.each(actions)('%s survives switching away and back while its POST is pending', async action => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise).mockResolvedValue({ connected: false })
    const done = issue(vm, action)
    await switchTeam(vm, 'other')
    expect(shown(vm)).toBeUndefined()
    await switchTeam(vm, 'team')
    expect(vm.credentialIssue.status).toBe('pending')
    await issue(vm, action) // returning does not unlock a duplicate rotation
    response.resolve(responseFor(action))
    await done; await nextTick()
    expect(shown(vm)).toBe('test-secret-8')
    expect(posts(vm)).toHaveLength(1)
    expect(posts(vm)[0][1].signal).toBeUndefined() // aborting a read is never cancelling a write
    expect(vm.credentialIssue.org_id).toBe(1)
    expect(JSON.stringify([...stored])).not.toContain('test-secret')
    vm.dismissCredentialIssue()
    expect(vm.credentialIssues[1]).toBeUndefined()
    expect(JSON.stringify(vm.credentialIssues)).not.toContain('test-secret')
    await switchTeam(vm, 'other'); await switchTeam(vm, 'team')
    expect(shown(vm)).toBeUndefined()
    expect(posts(vm)).toHaveLength(1)
  })

  test.each(actions)('%s keeps a late result under its origin while another org issues a key', async action => {
    const vm = dashboard(), old = deferred()
    vm.api.mockImplementation((path: string, options: any) => options?.method === 'POST'
      ? path.startsWith('/orgs/1/') ? old.promise : Promise.resolve(responseFor(action, 9))
      : Promise.resolve({ connected: false }))
    const first = issue(vm, action)
    await switchTeam(vm, 'other')
    await issue(vm, action)
    expect(shown(vm)).toBe('test-secret-9')
    old.resolve(responseFor(action))
    await first; await nextTick()
    expect(shown(vm)).toBe('test-secret-9')
    expect(vm.credentialIssues[1].result.token || vm.credentialIssues[1].result.secret).toBe('test-secret-8')
    expect(vm.credentialIssues[1].status).toBe('held')
    await switchTeam(vm, 'team'); await vi.advanceTimersByTimeAsync(0)
    expect(shown(vm)).toBe('test-secret-8')
    expect(vm.credentialIssue.org_id).toBe(1)
    expect(posts(vm)).toHaveLength(2) // exactly one user-requested POST per org
  })

  test.each(actions)('%s finishing off-page is retained and revalidated on return', async action => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise).mockResolvedValue({ connected: false })
    const done = issue(vm, action)
    vm.view = 'catalog'; vm.parkCredentialIssue()
    response.resolve(responseFor(action)); await done; await nextTick()
    await vi.advanceTimersByTimeAsync(9000)
    expect(vm.api).toHaveBeenCalledTimes(1)
    expect(vm.credentialIssue.status).toBe('held')
    expect(shown(vm)).toBeUndefined()
    vm.view = 'orgs'; await vm.resumeCredentialIssue(); await nextTick()
    expect(shown(vm)).toBe('test-secret-8')
    await vi.advanceTimersByTimeAsync(3000)
    expect(vm.api).toHaveBeenCalledTimes(3)
    expect(posts(vm)).toHaveLength(1)
  })

  test.each(actions)('%s blocks every issuance entry until its result is acknowledged', async action => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise).mockResolvedValue({ connected: false })
    const done = issue(vm, action)
    for (const next of actions) await issue(vm, next)
    response.resolve(responseFor(action)); await done
    for (const next of actions) await issue(vm, next)
    expect(posts(vm)).toHaveLength(1)
    expect(shown(vm)).toBe('test-secret-8')
    vm.dismissCredentialIssue()
    vm.api.mockResolvedValueOnce(responseFor('keyAction', 9)).mockResolvedValue({ connected: false })
    await issue(vm, 'keyAction', 8)
    expect(posts(vm)).toHaveLength(2)
    expect(posts(vm)[1][0]).toBe('/orgs/1/api-keys/8/rotate')
    expect(shown(vm)).toBe('test-secret-9')
    expect(JSON.stringify(vm.credentialIssues)).not.toContain('test-secret-8')
  })

  test.each(actions)('%s does not reveal a key already replaced before its delayed response arrives', async action => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise).mockRejectedValue({ status: 404 })
    const done = issue(vm, action)
    await switchTeam(vm, 'other')
    response.resolve(responseFor(action)); await done
    await switchTeam(vm, 'team'); await vi.advanceTimersByTimeAsync(0)
    expect(vm.credentialIssue.status).toBe('unavailable')
    expect(shown(vm)).toBeUndefined()
    expect(JSON.stringify(vm.credentialIssues)).not.toContain('test-secret')
    expect(posts(vm)).toHaveLength(1)
  })

  test.each(actions)('%s preserves the result when a restore check fails and retries only the read', async action => {
    const vm = dashboard()
    vm.api.mockResolvedValueOnce(responseFor(action)).mockRejectedValueOnce({ status: 503 })
      .mockResolvedValue({ connected: false })
    await issue(vm, action)
    expect(vm.credentialIssue.status).toBe('held')
    expect(vm.credentialIssue.error).toContain('saved in this tab')
    expect(shown(vm)).toBeUndefined()
    await vm.resumeCredentialIssue()
    expect(shown(vm)).toBe('test-secret-8')
    expect(posts(vm)).toHaveLength(1)
  })

  test('an aborted restore cannot discard the retained result or overwrite a newer restore', async () => {
    const vm = dashboard(), old = deferred()
    vm.api.mockResolvedValueOnce(responseFor('create')).mockReturnValueOnce(old.promise)
      .mockResolvedValue({ connected: false })
    const done = issue(vm, 'create')
    await nextTick()
    const signal = vm.api.mock.lastCall[1].signal
    await switchTeam(vm, 'other')
    expect(signal.aborted).toBe(true)
    await switchTeam(vm, 'team'); await vi.advanceTimersByTimeAsync(0)
    expect(shown(vm)).toBe('test-secret-8')
    old.reject({ status: 404 }) // even a transport ignoring abort cannot erase a newer result
    await done
    expect(shown(vm)).toBe('test-secret-8')
    expect(posts(vm)).toHaveLength(1)
  })

  test('a late previous poll cannot erase a subsequent, acknowledged rotation', async () => {
    const vm = dashboard(), old = deferred()
    vm.api.mockResolvedValueOnce(responseFor('create')).mockResolvedValueOnce({ connected: false })
      .mockReturnValueOnce(old.promise).mockResolvedValue({ connected: false })
    await issue(vm, 'create'); await nextTick(); await vi.advanceTimersByTimeAsync(3000)
    vm.dismissCredentialIssue()
    vm.api.mockResolvedValueOnce(responseFor('rotate', 9))
    await issue(vm, 'rotate')
    old.reject({ status: 404 }); await vi.advanceTimersByTimeAsync(0)
    expect(shown(vm)).toBe('test-secret-9')
    expect(posts(vm)).toHaveLength(2)
  })

  test('a key revoked after check-in is checked again before displaying it on return', async () => {
    const vm = dashboard()
    vm.api.mockResolvedValueOnce(responseFor('rotate')).mockResolvedValue({ connected: true })
    await issue(vm, 'rotate')
    expect(vm.agentConnected).toBe(true)
    vm.view = 'catalog'; vm.parkCredentialIssue()
    vm.api.mockRejectedValue({ status: 404 })
    vm.view = 'orgs'; await vm.resumeCredentialIssue()
    expect(vm.credentialIssue.status).toBe('unavailable')
    expect(shown(vm)).toBeUndefined()
    expect(posts(vm)).toHaveLength(1)
  })

  test('a failed write reports uncertainty in its own org and never retries automatically', async () => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise)
    const done = issue(vm, 'rotate')
    await switchTeam(vm, 'other')
    response.reject({ status: 503 }); await done
    expect(vm.credentialIssue).toBeNull()
    await switchTeam(vm, 'team'); await vi.advanceTimersByTimeAsync(120000)
    expect(vm.credentialIssue.status).toBe('failed')
    expect(vm.credentialIssue.error).toContain('may have completed')
    expect(posts(vm)).toHaveLength(1)
  })

  test('app teardown drops all secrets and ignores a subsequent write response', async () => {
    const vm = dashboard(), response = deferred()
    vm.api.mockReturnValueOnce(response.promise)
    const done = issue(vm, 'create')
    vm.clearCredentialIssues()
    response.resolve(responseFor('create')); await done
    expect(vm.credentialIssues).toEqual({})
    expect(shown(vm)).toBeUndefined()
  })

  test('additional key creation uses the same acknowledgement and return boundary', async () => {
    const vm = dashboard()
    vm.keyName = 'Extra'
    vm.api.mockResolvedValueOnce({ id: 8, kind: 'additional_human', secret: 'test-secret-8' })
      .mockResolvedValue([{ id: 8, state: 'active' }])
    await vm.createApiKey()
    expect(shown(vm)).toBe('test-secret-8')
    await switchTeam(vm, 'other'); await switchTeam(vm, 'team'); await vi.advanceTimersByTimeAsync(0)
    expect(shown(vm)).toBe('test-secret-8')
    expect(posts(vm)).toHaveLength(1)
  })

  test('a Default rotation from another session is not presented as the current token', async () => {
    const vm = dashboard()
    vm.api.mockResolvedValueOnce({ id: 7, secret: 'old-default' })
      .mockResolvedValue({ org: 'team', default_key_id: 7, default_key_state: 'active', token: 'new-default' })
    await vm.keyAction({ id: 7, can_rotate: true, kind: 'default_human', assigned_type: 'human' }, 'rotate')
    expect(shown(vm)).toBeUndefined()
    expect(vm.credentialIssue.status).toBe('unavailable')
    expect(vm.myToken).not.toBe('old-default')
  })

  test.each(['default_human', 'additional_human'])('%s rotation still reveals a verified current key', async kind => {
    const vm = dashboard()
    vm.api.mockResolvedValueOnce({ id: 8, secret: 'current-human-key' })
      .mockResolvedValue(kind === 'default_human'
        ? { org: 'team', default_key_id: 8, default_key_state: 'active', token: 'current-human-key' }
        : [{ id: 8, state: 'active' }])
    await vm.keyAction({ id: 7, can_rotate: true, kind, assigned_type: 'human' }, 'rotate')
    expect(shown(vm)).toBe('current-human-key')
    if (kind === 'default_human') {
      expect(vm.myToken).toBe('current-human-key')
      expect(vm._myTokenOrg).toBe('team')
    }
    vm.dismissCredentialIssue()
    expect(vm.newApiKey).toBeNull()
    expect(vm.credentialIssues).toEqual({})
    expect(JSON.stringify([...stored])).not.toContain('current-human-key')
  })
})

test.each(['active', 'disabled'])('agent rotation binds the %s key and uses the roster identity', async state => {
  const vm = dashboard()
  vm.apiKeys = [{ ...key, state }, { ...key, id: 10, deleted_at: 'hidden' },
    { ...key, id: 11, replacement_key_id: 7 }, { ...key, id: 12, state: 'revoked' },
    { ...key, id: 13, kind: 'additional_human' }, { ...key, id: 14, user_id: 4 }]
  const binding = await vm.prepareAgentRotation(agent)
  expect(binding).toEqual({ org_id: 1, user_id: 3, key_id: 7, state })
  vm.api.mockResolvedValueOnce({ id: 8, user_id: state === 'active' ? 3 : null, name: 'Agent key', state: 'active', secret: 'issued' })
  await vm.rotateAgent(agent, binding)
  expect(posts(vm)).toEqual([['/orgs/1/api-keys/7/rotate', { method: 'POST' }]])
  expect(vm.newAgent).toMatchObject({ api_key_id: 8, token: 'issued', user_id: 3, name: 'bot', state: 'active',
    assigned_name: 'bot', assigned_type: 'agent', connected: false, rotated: true })
  expect(vm.api.mock.calls[1][0]).toBe('/orgs/1/agents/3/connection?api_key_id=8')
})

test('agent rotation refreshes a missing key once and refuses ambiguous or stale confirmations', async () => {
  const vm = dashboard()
  vm.apiKeys = []
  expect(await vm.prepareAgentRotation(agent)).toBeUndefined()
  expect(vm.agentErr).toContain('unique')
  expect(vm.loadApiKeys).toHaveBeenCalledTimes(1)
  vm.loadApiKeys.mockImplementation(async () => { vm.apiKeys = [key] })
  const binding = await vm.prepareAgentRotation(agent)
  expect(binding.key_id).toBe(7)
  vm.apiKeys = [key, { ...key, id: 8 }]
  expect(await vm.prepareAgentRotation(agent)).toBeUndefined()
  expect(vm.loadApiKeys).toHaveBeenCalledTimes(2)
  for (const changed of [{ ...key, id: 8 }, { ...key, state: 'disabled' }]) {
    vm.apiKeys = [changed]
    await vm.rotateAgent(agent, binding)
    expect(vm.agentErr).toContain('confirm')
  }
  vm.switchOrg({ slug: 'other' })
  vm.apiKeys = [key]
  await vm.rotateAgent(agent, binding)
  expect(posts(vm)).toHaveLength(0)
})

test('a conflicting rotate response never shows another agent’s key or starts polling', async () => {
  const vm = dashboard()
  vm.api.mockResolvedValueOnce({ ...responseFor('rotate'), user_id: 4 })
  await issue(vm, 'rotate')
  expect(vm.credentialIssue.status).toBe('unavailable')
  expect(shown(vm)).toBeUndefined()
  expect(vm.api).toHaveBeenCalledTimes(1)
})

test.each(['rotate', 'keyAction'] as const)('%s on conflict refreshes keys without retrying the POST', async action => {
  const vm = dashboard()
  vm.api.mockRejectedValueOnce({ status: 409, detail: 'key already replaced' })
  await issue(vm, action)
  expect(vm.credentialIssue.error).toBe('Nothing changed. key already replaced')
  expect(vm.loadApiKeys).toHaveBeenCalledTimes(1)
  expect(posts(vm)).toHaveLength(1)
  expect(vm.newAgent).toBeNull()
})

const disabledDefault = { id: 4, kind: 'default_human', state: 'disabled', can_rotate_disabled: true }
const token = (value: string) => ({ org: 'team', token: value, default_key_id: 4, default_key_state: 'active' })

test('disabled Default rotation has a notice, no secret or poll, and releases the slot', async () => {
  const vm = dashboard(), old = deferred()
  Object.assign(vm, { myToken: 'cached', startTokenShow: true, startCopied: 'gsk', tokenCopied: true })
  vm.api.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ ...disabledDefault, secret: null })
    .mockResolvedValue({ ...token('unusable'), default_key_state: 'disabled' })
  const read = vm.loadDefaultToken()
  await vm.keyAction(disabledDefault, 'rotate')
  old.resolve(token('stale')); await read
  expect(vm).toMatchObject({ myToken: null, defaultKeyState: 'disabled', startTokenShow: false,
    tokenCopied: false, startCopied: '', credentialIssue: null, agentConnectionTarget: null })
  expect(vm.keyMsg.text).toBe('The Default key was rotated and stays disabled until a team admin enables it.')
  expect(vm.loadOrgAdmin).toHaveBeenCalledTimes(1)
  expect(vm.api).toHaveBeenCalledTimes(3)
  expect(vm.beginCredentialIssue('key')).toBeTruthy()
})

test('a delayed disabled rotation notice stays with the issuing team', async () => {
  const vm = dashboard(), post = deferred()
  vm.api.mockReturnValueOnce(post.promise)
  const done = vm.keyAction(disabledDefault, 'rotate')
  vm.switchOrg({ slug: 'other' }); vm.myToken = 'other-key'
  post.resolve({ ...disabledDefault, secret: null }); await done
  expect(vm.myToken).toBe('other-key')
  expect(vm.keyMsg).toBeNull()
  vm.switchOrg({ slug: 'team' })
  expect(vm.keyMsg.text).toContain('stays disabled')
  expect(vm.credentialIssue).toBeNull()
})

test.each(['resolve', 'reject'])('a read completing after rotation cannot change a verified Default (%s)', async how => {
  const vm = dashboard(), old = deferred()
  vm.api.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ id: 4, state: 'active', secret: 'new' })
    .mockResolvedValueOnce(token('new'))
  const read = vm.loadDefaultToken()
  await vm.keyAction({ ...disabledDefault, state: 'active', can_rotate: true }, 'rotate')
  if (how === 'resolve') old.resolve(token('old'))
  else old.reject({ status: 503 })
  await read
  expect(vm.myToken).toBe('new')
  expect(vm.newApiKey.secret).toBe('new')
  expect(vm.api.mock.calls[2][1].headers).toEqual({ 'X-Treg-Org': 'team' })
})

test.each(['resolve', 'reject'])('synchronous switch clears credentials and drops A-B-A late %s handlers', async how => {
  const vm = dashboard(), old = deferred()
  Object.assign(vm, { myToken: 'old', _myTokenOrg: 'team', startTokenShow: true, startCopied: 'gsk',
    tokenCopied: true, defaultKeyId: 4, defaultKeyState: 'disabled', apiKeySpend: {}, activityKey: '7',
    spendFilter: { key: '7' }, keyMenu: {}, keyConfirm: {}, editKey: {}, snipAgent: agent,
    orgMembers: [agent], observedAgents: [agent], loadApiKeys: keys.loadApiKeys })
  vm.api.mockReturnValue(old.promise)
  const reads = [vm.loadDefaultToken(), vm.loadApiKeys(), vm.loadApiKeySpend(), vm.enableDefaultKey(), team.loadOrgAdmin.call(vm)]
  vm.switchOrg({ slug: 'other' })
  expect(vm).toMatchObject({ myToken: null, _myTokenOrg: null, defaultKeyId: null, defaultKeyState: null,
    startTokenShow: false, startCopied: '', tokenCopied: false, apiKeys: [], apiKeySpend: null, activityKey: '',
    spendFilter: { key: '' }, keyMenu: null, keyConfirm: null, editKey: null, snipAgent: null, keyBusy: false,
    agents: [], observedAgents: [], orgMembers: [] })
  vm.switchOrg({ slug: 'team' })
  Object.assign(vm, { myToken: 'fresh', keyBusy: true, keyErr: 'new', apiKeySpend: { ready: true } })
  const requests = vm.api.mock.calls.length
  if (how === 'resolve') old.resolve(token('late'))
  else old.reject({ status: 403, detail: 'stale' })
  await Promise.all(reads)
  expect(vm).toMatchObject({ myToken: 'fresh', apiKeys: [], keyBusy: true, keyErr: 'new',
    apiKeySpend: { ready: true }, orgMembers: [], orgMembersLoaded: false })
  expect(vm.api).toHaveBeenCalledTimes(requests)
})

test('a same-id slug change parks and rechecks the card before revealing it with the new team name', async () => {
  const vm = dashboard(), old = deferred()
  vm.activeSlug = 'other'
  ready(vm, { ...issued(), org_id: 2 })
  vm.myToken = 'previous'
  vm.api.mockReturnValueOnce(old.promise)
  vm.activeSlug = 'renamed'
  expect(vm.myToken).toBeNull()
  expect(vm.newAgent).toBeNull()
  old.resolve({ connected: false }); await nextTick()
  expect(vm.newAgent.org).toBe('renamed')
})

test('a wrong-team recheck holds the committed Default and retries only the read', async () => {
  const vm = dashboard()
  vm.api.mockResolvedValueOnce({ id: 4, state: 'active', secret: 'new' })
    .mockResolvedValueOnce({ ...token('new'), org: null }).mockResolvedValueOnce(token('new'))
  await vm.keyAction({ ...disabledDefault, state: 'active', can_rotate: true }, 'rotate')
  expect(vm.credentialIssue.status).toBe('held')
  expect(vm.myToken).toBeNull()
  expect(vm.newApiKey).toBeNull()
  await vm.resumeCredentialIssue()
  expect(vm.newApiKey.secret).toBe('new')
  expect(posts(vm)).toHaveLength(1)
})
