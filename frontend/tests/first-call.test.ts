import { afterAll, afterEach, beforeEach, expect, test, vi } from 'vitest'
import * as Vue from 'vue'
import { markRaw, reactive } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { compileTemplate, parse } from '@vue/compiler-sfc'
import gettingStarted from '../src/pages/GettingStartedPage.vue?raw'
import tryItOut from '../src/agent-setup/TryItOut.vue?raw'
import onboarding from '../src/state/onboarding.js'
import tryTool from '../src/state/tryTool.js'
import resources from '../src/state/resources.js'
import catalog from '../src/state/catalog.js'
import computed from '../src/state/onboardingComputed.js'

vi.mock('../src/state/storage.js', () => ({ storageGet: vi.fn(), storageRemove: vi.fn() }))
vi.hoisted(() => vi.stubGlobal('location', { origin: 'http://localhost' }))
afterAll(() => vi.unstubAllGlobals())

function page(api: any) {
  return reactive({
    ...onboarding, api, elements: markRaw({}), view: 'start', sessionMode: true, activeOrgId: 1,
    startProgress: null, startWatching: false,
    get startStage() { return computed.startStage.call(this) },
  }) as any
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('document', { hidden: false })
})
afterEach(() => vi.useRealTimers())

test('Getting started moves from waiting to connected to the first call, then stops', async () => {
  const api = vi.fn()
    .mockResolvedValueOnce({ connected: false, first_call: null })
    .mockResolvedValueOnce({ connected: true, first_call: null })
    .mockResolvedValueOnce({ connected: true, first_call: { tool: 'alpha', at: '2026-11-09T00:00:00' } })
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(0)
  expect(vm.startStage).toBe('waiting')
  expect(vm.startWatching).toBe(true)
  await vi.advanceTimersByTimeAsync(4000)
  expect(vm.startStage).toBe('connected')
  await vi.advanceTimersByTimeAsync(4000)
  expect(vm.startStage).toBe('first')
  expect(vm.startProgress.first_call.tool).toBe('alpha')
  expect(vm.startWatching).toBe(false)
  await vi.advanceTimersByTimeAsync(60000)
  expect(api).toHaveBeenCalledTimes(3)
  expect(api.mock.calls[0][0]).toBe('/orgs/1/first-call')
  expect(api.mock.calls[0][1].cache).toBe('no-store')
})

test('leaving the page or switching teams stops the poll; the round is bounded', async () => {
  const api = vi.fn().mockResolvedValue({ connected: false, first_call: null })
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(8000)
  expect(api).toHaveBeenCalledTimes(3)
  vm.view = 'catalog'
  await vi.advanceTimersByTimeAsync(20000)
  expect(api).toHaveBeenCalledTimes(3)
  expect(vm.startWatching).toBe(false)

  vm.view = 'start'
  vm.pollFirstCall()
  vm.activeOrgId = 2
  expect(vm.startStage).toBeNull()  // the old team's answer is never shown for another team
  api.mockClear()
  await vi.advanceTimersByTimeAsync(20000)
  expect(api).not.toHaveBeenCalled()
  expect(vm.startStage).toBeNull()

  api.mockClear()
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(10 * 60 * 1000)
  expect(api).toHaveBeenCalledTimes(75)
  expect(vm.startWatching).toBe(false)
  expect(vm.startStage).toBe('waiting')
  vm.resumeFirstCallPoll()
  expect(vm.startWatching).toBe(true)
  await vi.advanceTimersByTimeAsync(10 * 60 * 1000)
  expect(api).toHaveBeenCalledTimes(150)
  expect(vm.startWatching).toBe(false)
})

test('a team that already made a call is answered once, with no polling', async () => {
  const api = vi.fn().mockResolvedValue({ connected: true, first_call: { tool: null, at: '2026-11-01T00:00:00' } })
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(20000)
  expect(api).toHaveBeenCalledTimes(1)
  expect(vm.startStage).toBe('first')
  vm.resumeFirstCallPoll()
  vm.pollFirstCall()
  expect(api).toHaveBeenCalledTimes(1)
  vm.activeOrgId = 2
  vm.resumeFirstCallPoll()
  expect(api.mock.calls[1][0]).toBe('/orgs/2/first-call')
})

test('visibility changes only start a poll on a visible, signed-in team setup page', () => {
  const vm = page(vi.fn())
  const poll = vi.spyOn(vm, 'pollFirstCall')
  vi.stubGlobal('document', { hidden: true })
  vm.resumeFirstCallPoll()
  vi.stubGlobal('document', { hidden: false })
  vm.view = 'catalog'
  vm.resumeFirstCallPoll()
  vm.view = 'start'
  vm.sessionMode = false
  vm.resumeFirstCallPoll()
  vm.sessionMode = true
  vm.activeOrgId = null
  vm.resumeFirstCallPoll()
  expect(poll).not.toHaveBeenCalled()
})

test('returning mid-round preserves the in-flight request and the remaining attempts', async () => {
  const waiting = { connected: false, first_call: null }
  let finish!: (value: typeof waiting) => void
  const api = vi.fn().mockResolvedValue(waiting)
    .mockResolvedValueOnce(waiting)
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(4000)
  const signal = api.mock.calls[1][1].signal
  vm.resumeFirstCallPoll()
  expect(signal.aborted).toBe(false)
  expect(api).toHaveBeenCalledTimes(2)
  finish(waiting)
  await vi.advanceTimersByTimeAsync(10 * 60 * 1000)
  expect(api).toHaveBeenCalledTimes(75)
  expect(vm.startWatching).toBe(false)
})

test.each([401, 403, 404])('a %i blocks visibility retries only for that team until an explicit poll', async status => {
  const api = vi.fn().mockRejectedValueOnce({ status }).mockResolvedValue({ connected: false })
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(0)
  expect(vm.startWatching).toBe(false)
  vm.resumeFirstCallPoll()
  expect(api).toHaveBeenCalledTimes(1)

  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(0)
  expect(vm.startWatching).toBe(true)
  vm.stopFirstCallPoll()
  vm.resumeFirstCallPoll()
  expect(api).toHaveBeenCalledTimes(3)
})

test('a team switch clears the previous team’s block', async () => {
  const api = vi.fn().mockRejectedValueOnce({ status: 403 }).mockResolvedValue({ connected: false })
  const vm = page(api)
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(0)
  vm.activeOrgId = 2
  vm.resumeFirstCallPoll()
  expect(api.mock.calls[1][0]).toBe('/orgs/2/first-call')
  vm.stopFirstCallPoll()
  vm.activeOrgId = 1
  vm.resumeFirstCallPoll()
  expect(api.mock.calls[2][0]).toBe('/orgs/1/first-call')
})

test('Try it out gives instructions without a static connection status', () => {
  expect(tryItOut).not.toContain('Waiting for your agent')
  expect(tryItOut).toContain('Copy an example below and send it to your agent to get your first result.')
})

const example = { id: 'tikhub.tiktok.user.profile', provider: 'tikhub', method: 'GET', cost: { usd: 0.001 },
  input: { queryParams: { uniqueId: { type: 'string', example: 'tiktok' } } }, test_request: { queryParams: { uniqueId: 'tiktok' } } }

function browserCall(status: number, state: object = {}, answer: unknown = { user: 'tiktok' }, headers: object = {}) {
  const api = vi.fn(async (path: string) => {
    if (path === '/catalog/endpoints/tikhub.tiktok.user.profile') return { endpoint: example }
    if (path.endsWith('/access')) return { tier: 'platform', estimated_cost_micro: 1000 }
    if (path.endsWith('/first-call')) return { connected: true, first_call: { tool: example.id, at: '2026-12-01T00:00:00' } }
    return []
  })
  const fetch = vi.fn(async (_url: string) => new Response(JSON.stringify(answer), { status, headers: { 'content-type': 'application/json', ...headers } }))
  vi.stubGlobal('fetch', fetch)
  const vm = page(api)
  Object.assign(vm, resources, tryTool, { paramSections: catalog.paramSections, fmtExample: String, track: vi.fn(), headers: () => ({}),
    loadBilling: vi.fn(), epTry: null, epTryFirst: false, epTryAuthMethods: [], firstCallBusy: false, firstCallErr: '', billing: null, ...state })
  Object.defineProperties(vm, {
    epTryVisibleParams: { get() { return this.epTryParams } },
    firstCallRefusal: { get: computed.firstCallRefusal as any },
    firstCallPriceMicro: { get: computed.firstCallPriceMicro as any }, firstCallShort: { get: computed.firstCallShort as any },
  })
  return { vm, api, fetch }
}

test('Run a first call here opens a priced example, calls nothing until Run, then shows the first call', async () => {
  const { vm, fetch } = browserCall(200)
  await vm.openFirstCall()
  expect([vm.epTry.id, vm.epTryTab, vm.firstCallPriceMicro]).toEqual([example.id, 'manual', 1000])
  expect(fetch).not.toHaveBeenCalled()
  expect(vm.track.mock.calls).toEqual([['onboarding_first_call_opened', { from: 'start' }]])
  await vm.runEpTry()
  expect(vm.track.mock.calls.slice(1)).toEqual([['onboarding_first_call_run', { status: 200 }]])
  expect(fetch.mock.calls[0]![0]).toBe('/call/tikhub.tiktok.user.profile?uniqueId=tiktok')
  await vi.advanceTimersByTimeAsync(0)
  expect(vm.startStage).toBe('first')
})

test('a refused browser call does not start the first-call watch', async () => {
  const { vm, api } = browserCall(402)
  await vm.openFirstCall()
  await vm.runEpTry()
  expect(vm.epTryStatus).toBe(402)
  expect(api.mock.calls.some(([path]) => path.endsWith('/first-call'))).toBe(false)
})

test('the example says when the team cannot pay for it, and only then', async () => {
  const billing = { org_id: 1, balance_micro: 0, autotopup: { enabled: false } }
  const { vm } = browserCall(200, { billing })
  await vm.openFirstCall()
  await vi.advanceTimersByTimeAsync(0)
  expect(vm.firstCallShort).toBe(true)
  vm.billing = { ...billing, balance_micro: 1000 }
  expect(vm.firstCallShort).toBe(false)
  vm.billing = { ...billing, autotopup: { enabled: true } }
  expect(vm.firstCallShort).toBe(false)
  vm.billing = billing
  vm.epTryAccess = { tier: 'credential' }   // the team's own key pays
  expect([vm.firstCallPriceMicro, vm.firstCallShort]).toEqual([null, false])
})

test('an example that cannot be read says so, and a team switch while it loads opens nothing', async () => {
  const { vm } = browserCall(200)
  const read = vm.api
  vm.api = vi.fn().mockRejectedValue({ status: 500 })
  await vm.openFirstCall()
  expect([vm.epTry, vm.firstCallErr, vm.firstCallBusy]).toEqual([null, 'The example could not be opened. Try again.', false])
  vm.api = vi.fn().mockRejectedValue({ status: 404 })
  await vm.openFirstCall()
  expect(vm.firstCallErr).toBe('This server does not offer the example.')
  vm.api = read
  const opening = vm.openFirstCall()
  vm.activeOrgId = 2
  await opening
  expect(vm.epTry).toBeNull()
  expect(vm.track).not.toHaveBeenCalled()
})

test.each([
  ['a balance refusal', 402, { detail: { error: 'insufficient_balance', message: 'would cost more' } }, 'insufficient_balance', 'would cost more'],
  ['a spend limit', 429, { detail: { error: 'member_spend_cap_reached', message: 'Ask a team admin.' } }, 'member_spend_cap_reached', 'Ask a team admin.'],
  ['a policy rule', 403, { detail: 'blocked by a policy rule on you' }, '', 'blocked by a policy rule on you'],
  ['a provider error', 500, { message: 'no' }, '', ''],
])('%s keeps the server\'s own reason', async (_, status, answer, error, reason) => {
  const { vm } = browserCall(status, {}, answer)
  await vm.openFirstCall()
  await vm.runEpTry()
  expect(vm.firstCallRefusal).toEqual({ error, reason })
  expect(vm.track).toHaveBeenLastCalledWith('onboarding_first_call_run', { status })
})

test('an answer with no match is marked, and the next run clears the mark', async () => {
  const { vm } = browserCall(200, {}, {}, { 'X-Treg-Result-State': 'empty' })
  await vm.openFirstCall()
  await vm.runEpTry()
  expect(vm.epTryEmpty).toBe(true)
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')))
  await vm.runEpTry()
  expect(vm.epTryEmpty).toBe(false)
  expect(vm.track).toHaveBeenLastCalledWith('onboarding_first_call_run', { status: 0 })
})

test('a member without access to the tool reads that, not a request for a key', () => {
  const detail = 'a registered tool exists but your access is restricted — ask an admin'
  expect(catalog.tryUnavailableMessage.call({ mkOauth: () => false } as any, example, { tier: 'restricted', detail })).toBe(detail)
})

test.each([
  ['a free first call', { tool: null, at: '2026-12-01T00:00:00', free: true },
    'First call made', 'It was a free call. Free calls are not listed in Activity.', 'See every call in'],
  ['a paid first call', { tool: 'alpha', at: '2026-12-01T00:00:00' },
    'First call made: alpha', 'See every call in', 'Free calls are not listed'],
])('%s ends the watch and says where to see it', async (_, first_call, title, says, never) => {
  const vm = page(vi.fn().mockResolvedValue({ connected: true, first_call }))
  vm.pollFirstCall()
  await vi.advanceTimersByTimeAsync(20000)
  expect(vm.api).toHaveBeenCalledTimes(1)
  const { descriptor } = parse(gettingStarted)
  const status = descriptor.template!.content.match(/<section v-if="startStage" [\s\S]*?<\/section>/)![0]
  const { code } = compileTemplate({ source: status, filename: 'status.vue', id: 'fc', compilerOptions: { mode: 'function' } })
  const render = new Function('Vue', code)(Vue)
  vi.useRealTimers()
  const html = await renderToString(Vue.createSSRApp({ render: () => render(vm, [], {}, vm, {}, vm) }))
  expect(html).toContain(`</span>${title}</p>`)
  expect(html).toContain(says)
  expect(html).not.toContain(never)
})
