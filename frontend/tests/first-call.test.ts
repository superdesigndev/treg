import { afterAll, afterEach, beforeEach, expect, test, vi } from 'vitest'
import { markRaw, reactive } from 'vue'
import tryItOut from '../src/agent-setup/TryItOut.vue?raw'
import onboarding from '../src/state/onboarding.js'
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
