import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { markRaw, reactive, watch } from 'vue'
import controller from '../src/state/controller.js'
import { retryAfter } from '../src/state/consoleRequest'
import { TIKTOK_PUBLISH } from '../src/tiktokPost'

vi.hoisted(() => vi.stubGlobal('location', { origin: '' }))

const id = 'a'.repeat(32)
const history = '/calls/' + id
const saved = history + '/result?limit=20000'
const url = '/call/demo.run?q=a%20b%26c'
const endpoint = {
  id: 'demo.run', method: 'POST',
  input: { queryParams: { q: { example: 'a b&c' } }, headers: {
    'Idempotency-Key': { example: 'static' }, 'X-Note': { example: 'data' },
  } },
  test_request: { body: { value: 'sample' }, headers: { 'IDEMPOTENCY-KEY': 'example' } },
}
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } })
const progress = (after?: string) => json({ detail: { error: 'idempotency_in_progress', call_id: id } }, 409,
  { 'X-Treg-Call-Id': 'b'.repeat(32), ...(after ? { 'Retry-After': after } : {}) })
const done = () => json({ call: { status_code: 200, cost_charged_micro: 1200 } })
const replayHeaders = { 'X-Treg-Idempotent-Replay': 'true', 'X-Treg-Original-Cost-Micro': '1200', 'X-Treg-Cost-Micro': '0' }
const replay = () => json({ _treg: {}, output: 'answer' }, 200, replayHeaders)
const archive = () => json({ stored: true, response: { status_code: 200, body_text: '{"answer":"saved"}' } })
const offline = new Error('private network failure details')
const fetchMock = vi.fn<typeof fetch>()
const inputs = (n = 0) => fetchMock.mock.calls[n]![1]!
const header = (n = 0, name = 'Idempotency-Key') => new Headers(inputs(n).headers).get(name)
const paths = () => fetchMock.mock.calls.map(c => c[0])
const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms)
const cleanup: Array<() => void> = []

function dashboard(tier = 'platform', example: object = endpoint) {
  const vm: any = reactive({
    ...controller.methods, elements: markRaw({}), epTry: null, epTryAuthMethods: [], orgSequence: 0, activeOrgId: 1,
    activeSlugNow: 'test', sessionMode: true, view: 'catalog',
    headers: () => ({ 'X-Treg-Org': 'test' }), loadBilling: vi.fn(), track: vi.fn(), fmtBytes: String,
    api: vi.fn().mockResolvedValue({ tier }), resetOrgCredentials: vi.fn(), resetRenameForm: vi.fn(), resumeCredentialIssue: vi.fn(),
    get epTryVisibleParams() { return controller.computed.epTryVisibleParams.call(this) },
  })
  vm.openEpTry(example)
  vm.epTryAccess = { tier }
  const { credentialScope, view } = controller.watch
  cleanup.push(watch(() => controller.computed.credentialScope.call(vm),
    (a, b) => credentialScope.handler.call(vm, a, b), { flush: 'sync' }))
  cleanup.push(watch(() => vm.view, () => view.handler.call(vm), { flush: 'sync' }))
  cleanup.push(() => vm.closeEpTry())
  return vm
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('document', Object.assign(new EventTarget(), { visibilityState: 'visible' }))
  vi.stubGlobal('fetch', fetchMock.mockReset())
})
afterEach(() => {
  cleanup.splice(0).forEach(fn => fn())
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

test.each(['GET', 'POST'])('%s locks before preparation, ignores example keys and rotates after any final answer', async method => {
  const vm = dashboard('platform', { ...endpoint, method })
  fetchMock.mockResolvedValueOnce(json({}, 200, { 'X-Treg-Cost-Micro': '123' }))
    .mockResolvedValueOnce(json({ error: 'conflict' }, 409)).mockResolvedValueOnce(json({}))
  expect(vm.epTryParams.map((p: any) => p.name)).toEqual(['q', 'X-Note'])
  const first = vm.runEpTry()
  expect(vm.epTryBusy).toBe(true)
  await Promise.all([first, vm.runEpTry()])
  expect(paths()).toEqual([url])
  expect(inputs().method).toBe(method)
  expect(inputs().body).toBe(method === 'GET' ? undefined : vm.epTryBody)
  expect(header(0, 'X-Note')).toBe('data')
  expect(header()).toBeTruthy()
  expect(header()).not.toBe('static')
  expect(vm.epTryCost).toBe(123)
  expect(vm.elements.epCall).toBeNull()
  expect(vm.loadBilling).toHaveBeenCalledTimes(1)
  await vm.runEpTry()
  expect(vm.epTryResp).toContain('conflict')
  expect(vm.epTryRecovery).toBeNull()
  await vm.runEpTry()
  expect(new Set([header(), header(1), header(2)]).size).toBe(3)
  expect(vm.track).not.toHaveBeenCalled()
  await tick(30000)
  expect(vm.api).toHaveBeenCalledTimes(1)
})

test('a plain HTTP dashboard uses secure random bytes, never a catalog or user key', async () => {
  const getRandomValues = vi.fn(crypto.getRandomValues.bind(crypto))
  vi.stubGlobal('crypto', { getRandomValues })
  const vm = dashboard()
  vm.epTryParams.push({ name: 'iDeMpOtEnCy-KeY', location: 'header', value: 'example' })
  fetchMock.mockResolvedValueOnce(json({}))
  await vm.runEpTry()
  expect(getRandomValues).toHaveBeenCalledOnce()
  expect(header()).toMatch(/^[0-9a-f]{32}$/)
})

test('multipart retries keep the boundary, file bytes, auth method and original team headers', async () => {
  const vm = dashboard('metered', { ...endpoint, input: { bodyType: 'multipart', body: { upload: {}, title: { example: 'sample' } } },
    test_request: { files: { upload: true } } })
  vm.epTryAuthMethod = 'selected'
  vm.epTryFiles = { upload: [new File(['file-data'], 'demo.txt')] }
  fetchMock.mockRejectedValueOnce(offline).mockResolvedValueOnce(replay())
  await vm.runEpTry()
  vm.headers = () => ({})
  await vm.runEpTry('retry')
  expect(header()).toBe(header(1))
  expect(header(0, 'Content-Type')).toMatch(/multipart\/form-data; boundary=/)
  expect(header(0, 'Content-Type')).toBe(header(1, 'Content-Type'))
  expect(header(1, 'X-Treg-Authorization-Method')).toBe('selected')
  expect(header(1, 'X-Treg-Org')).toBe('test')
  const text = await (inputs().body as Blob).text()
  expect(text).toContain('file-data')
  expect(text).toContain('sample')
  expect(await (inputs(1).body as Blob).text()).toBe(text)
  expect(vm.epTryCost).toBe(1200)
})

test.each(['body', 'query', 'headers', 'auth', 'files', 'multipart'])('editing %s invalidates the previous retry, even after reverting', async field => {
  const vm = dashboard()
  fetchMock.mockRejectedValueOnce(offline).mockResolvedValueOnce(json({}))
  await vm.runEpTry()
  expect(vm.epTryRecovery.retry).toBe(true)
  if (field === 'body') { const old = vm.epTryBody; vm.epTryBody = ''; vm.epTryBody = old }
  if (field === 'headers') vm.epTryParams[1].value = 'changed'
  if (field === 'query') vm.epTryParams[0].value = 'changed'
  if (field === 'auth') vm.epTryAuthMethod = 'other'
  if (field === 'files') vm.epTryFiles = { upload: [new File([], 'new')] }
  if (field === 'multipart') vm.epTryMultipart.push({ name: 'file' })
  expect(vm.elements.epCall).toBeNull()
  await vm.runEpTry('retry')
  await vm.runEpTry('new')
  expect(fetchMock).toHaveBeenCalledOnce()
  vm.epTryConfirm = true
  await vm.runEpTry('new')
  expect(fetchMock).toHaveBeenCalledTimes(2)
  expect(header(1)).not.toBe(header())
})

test('network failure sends nothing automatically, and retries share one telemetry pair with bounded properties', async () => {
  const vm = dashboard()
  fetchMock.mockRejectedValueOnce(offline).mockRejectedValueOnce(offline).mockResolvedValueOnce(progress('1'))
    .mockResolvedValueOnce(done()).mockResolvedValueOnce(replay())
  await vm.runEpTry()
  expect(vm.epTryRecovery.message).toContain('may still finish and be charged')
  await tick(60000)
  expect(paths()).toEqual([url])
  await vm.runEpTry('retry')
  const run = vm.runEpTry('retry')
  await tick(1000)
  await run
  expect(paths()).toEqual([url, url, url, history, url])
  expect([header(1), header(2), header(4)]).toEqual(Array(3).fill(header()))
  expect(vm.track.mock.calls).toEqual([
    ['console_call_recovery_started', { stage: 'network', access_tier: 'platform', had_call_id: false }],
    ['console_call_recovery_finished', { stage: 'network', outcome: 'recovered', elapsed_bucket: '30_120s',
      poll_count_bucket: 'one', idempotent_replay: true }],
  ])
  expect(vm.loadBilling).toHaveBeenCalledOnce()
  expect(vm.epTryReceipt.replay).toBe(true)
})

test('a replay can be the first visible answer', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(replay())
  await vm.runEpTry()
  expect(vm.epTryResp).toContain('"_treg"')
  expect(vm.epTryReceipt.replay).toBe(true)
  expect(vm.epTryCost).toBe(1200)
  expect(vm.track).toHaveBeenCalledTimes(2)
  expect(vm.track.mock.calls[0][1].stage).toBe('replay')
})

test.each([null, '', 'bad/path', '1', 'f'.repeat(33)])('a typed conflict with owner %j never polls the rejected attempt', async call_id => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({ detail: { call_id } }, 409,
    { 'X-Treg-Error-Code': 'idempotency_in_progress', 'X-Treg-Call-Id': id }))
  await vm.runEpTry()
  expect(vm.epTryRecovery).toMatchObject({ check: false, retry: true })
  expect(vm.epTryRecovery.message).toContain('ID is unavailable')
  expect(paths()).toEqual([url])
})

test('Retry-After supports HTTP dates, seconds and a default', () => {
  const now = Math.floor(Date.now() / 1000) * 1000
  vi.setSystemTime(now)
  expect(retryAfter(new Date(now + 7000).toUTCString())).toBe(7000)
  expect(retryAfter('6')).toBe(6000)
  expect(retryAfter('invalid')).toBe(5000)
  expect(retryAfter(null)).toBe(5000)
})

test('sequential no-store checks wait through a 404, a slow reserve-only read and a hidden tab, then recover from the ledger', async () => {
  const vm = dashboard()
  const pending = Promise.withResolvers<Response>()
  fetchMock.mockResolvedValueOnce(progress()).mockResolvedValueOnce(json({}, 404))
    .mockReturnValueOnce(pending.promise).mockResolvedValueOnce(json({ call: null, ledger: [{ kind: 'settle', amount_micro: -1200 }] }))
    .mockResolvedValueOnce(replay())
  const run = vm.runEpTry()
  await tick(4999)
  expect(paths()).toEqual([url])
  await tick(1)
  expect(paths()).toEqual([url, history])
  expect(inputs(1)).toMatchObject({ credentials: 'include', cache: 'no-store', headers: { 'X-Treg-Org': 'test' } })
  expect(header(1)).toBeNull()
  expect(header(1, 'X-Note')).toBeNull()
  await tick(40000)
  expect(paths()).toEqual([url, history, history])
  pending.resolve(json({ ledger: [{ kind: 'reserve' }] }))
  Object.assign(document, { visibilityState: 'hidden' })
  await tick(20000)
  expect(paths()).toHaveLength(3)
  Object.assign(document, { visibilityState: 'visible' })
  document.dispatchEvent(new Event('visibilitychange'))
  await run
  expect(paths()).toEqual([url, history, history, history, url])
  expect(vm.epTryResp).toContain('answer')
  expect(vm.epTryCost).toBe(1200)
  expect(vi.getTimerCount()).toBe(0)
})

test.each(['credential', 'tool', 'byok', 'own_key', 'anonymous', 'public', 'sponsored', 'unrecognized'])(
  '%s can only read the archive automatically, even if history reports platform', async tier => {
    const vm = dashboard(tier)
    fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(json({
      call: { status_code: 200, credential_tier: 'platform' }, charged_micro: 234,
    })).mockResolvedValueOnce(archive())
    const run = vm.runEpTry()
    await tick(1000)
    await run
    expect(paths()).toEqual([url, history, saved])
    expect(vm.epTryResp).toContain('"saved"')
    expect(vm.epTryCost).toBe(234)
    expect(vm.epTryReceipt.recovered).toBe(true)
    expect(vm.loadBilling).toHaveBeenCalledOnce()
  })

test('the recorded credential can veto a platform replay, and archive-only recovery shows pending reservations', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(json({
    call: { status_code: 202, credential_tier: 'credential' }, async_task: { status: 'pending', reserved_micro: 1234 },
  })).mockResolvedValueOnce(archive())
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(paths()).toEqual([url, history, saved])
  expect(vm.epTryCost).toBeNull()
  expect(vm.epTryReceipt).toMatchObject({ reserved: 1234, pending: true })
})

test('a reservation is not a charge', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({}, 202, { 'X-Treg-Cost-Micro': '600', 'X-Treg-Reserved-Micro': '600' }))
  await vm.runEpTry()
  expect(vm.epTryCost).toBeNull()
  expect(vm.epTryReceipt).toMatchObject({ reserved: 600, pending: true })
})

test.each(['text', 'blob'] as const)('an interrupted %s stream recovers using the header ID and preserves the original cost', async method => {
  const vm = dashboard()
  const type = method === 'blob' ? 'audio/mpeg' : 'application/json'
  const cut = new Response('partial', { headers: { 'Content-Type': type, 'X-Treg-Call-Id': id, 'X-Treg-Cost-Micro': '432' } })
  vi.spyOn(cut, method).mockRejectedValue(offline)
  fetchMock.mockResolvedValueOnce(cut).mockResolvedValueOnce(json({ call: { status_code: 200 } }))
    .mockResolvedValueOnce(new Response('full answer', { headers: { 'Content-Type': type, 'X-Treg-Idempotent-Replay': 'true', 'X-Treg-Cost-Micro': '0' } }))
  const revoke = vi.spyOn(URL, 'revokeObjectURL')
  const run = vm.runEpTry()
  await tick(1)
  await run
  expect(paths()).toEqual([url, history, url])
  expect(header(2)).toBe(header())
  expect(vm.epTryCost).toBe(432)
  expect(vm.track.mock.calls[0][1]).toMatchObject({ stage: 'body', had_call_id: true })
  if (method === 'blob') {
    expect(vm.epTryAudioName).toBe('speech.mp3')
    const blob = vm.epTryAudioUrl
    expect(blob).toMatch(/^blob:/)
    vm.closeEpTry()
    expect(revoke).toHaveBeenCalledWith(blob)
  } else expect(vm.epTryResp).toBe('full answer')
})

test.each([['release', null], ['failure', 500]] as const)('%s does not send a new provider call', async (kind, status) => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(json({
    call: status ? { status_code: status, cost_charged_micro: 0 } : null, ledger: [{ kind: 'release' }],
  }))
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(paths()).toEqual([url, history])
  expect(vm.epTryCost).toBe(0)
  expect(vm.epTryRecovery.message).toMatch(/failed|released/)
  expect(vm.elements.epCall).toBeNull()
})

test('a charged routed failure can be replayed once', async () => {
  const vm = dashboard('routed')
  fetchMock.mockResolvedValueOnce(progress('1'))
    .mockResolvedValueOnce(json({ call: { status_code: 502, cost_charged_micro: 1200 } }))
    .mockResolvedValueOnce(json({ error: 'failed route' }, 502, replayHeaders))
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(paths()).toEqual([url, history, url])
  expect(vm.epTryResp).toContain('failed route')
  expect(vm.epTryStatus).toBe(502)
  expect(vm.epTryCost).toBe(1200)
})

test('a second conflict ends automatic replay, and Check saved result only reads', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(done())
    .mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(done()).mockResolvedValueOnce(archive())
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(vm.epTryRecovery.check).toBe(true)
  const check = vm.runEpTry('check')
  await tick(1000)
  await check
  expect(paths()).toEqual([url, history, url, history, saved])
  expect(vm.epTryResp).toContain('saved')
})

test('503 uses the owner for archive recovery and does not automatically retry /call/', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({ detail: { error: 'idempotency_response_unavailable', call_id: id } }, 503,
    { 'Retry-After': '2', 'X-Treg-Call-Id': 'b'.repeat(32) })).mockResolvedValueOnce(done()).mockResolvedValueOnce(archive())
  const run = vm.runEpTry()
  await tick(2000)
  await run
  expect(paths()).toEqual([url, history, saved])
  expect(vm.epTryCost).toBe(1200)
})

test('a typed mismatch stops, conceals the runtime key and never silently rotates it', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({ detail: 'private key' }, 422, { 'X-Treg-Error-Code': 'idempotency_mismatch' }))
  await vm.runEpTry()
  expect(vm.epTryRecovery.message).toContain('different request')
  expect(vm.epTryResp).toBe('')
  await vm.runEpTry('retry')
  await vm.runEpTry()
  expect(paths()).toEqual([url])
})

test.each(['too_large', 'lost'])('410 %s falls back to a saved result and keeps the original charge', async reason => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(done())
    .mockResolvedValueOnce(json({ detail: { error: 'idempotency_response_' + reason, call_id: id } }, 410, replayHeaders))
    .mockResolvedValueOnce(archive())
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(paths()).toEqual([url, history, url, saved])
  expect(vm.epTryResp).toContain('saved')
  expect(vm.epTryReceipt.note).toMatch(/too large|no longer available/)
  expect(vm.epTryCost).toBe(1200)
})

test.each(['erased', 'idempotency_response_erased', 'idempotency_response_not_retained', 'idempotency_outcome_unknown',
  'idempotency_response_outcome_unknown'])('%s shows a receipt without trying the archive or rerunning', async error => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({ detail: { error, call_id: id, charged_micro: 800 } }, 410,
    { 'X-Treg-Idempotent-Replay': 'true', 'X-Treg-Cost-Micro': '0' }))
  await vm.runEpTry()
  expect(vm.epTryRecovery.message).toMatch(/erased|not retained|unknown/)
  expect(vm.epTryCost).toBe(800)
  expect(vm.elements.epCall).toBeNull()
  expect(paths()).toEqual([url])
})

test('stop aborts an in-flight read, keeps the original key, and leaves the server call alone', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockImplementationOnce((_, options) =>
    new Promise((_, reject) => options!.signal!.addEventListener('abort', () => reject(offline))))
    .mockResolvedValueOnce(replay())
  const run = vm.runEpTry()
  await tick(1000)
  vm.stopEpTry()
  await run
  expect(inputs(1).signal!.aborted).toBe(true)
  expect(vm.epTryRecovery.message).toContain('does not cancel')
  expect(vm.epTryRecovery.check).toBe(true)
  expect(vi.getTimerCount()).toBe(0)
  await vm.runEpTry('retry')
  expect(header(2)).toBe(header())
  expect(vm.track).toHaveBeenCalledTimes(2)
})

test('waiting expires while hidden, and visibility cannot restart a timed-out poll', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress()).mockResolvedValueOnce(replay())
  Object.assign(document, { visibilityState: 'hidden' })
  const run = vm.runEpTry()
  await tick(150000)
  await run
  expect(vm.epTryRecovery.message).toContain('timed out')
  Object.assign(document, { visibilityState: 'visible' })
  document.dispatchEvent(new Event('visibilitychange'))
  await tick(10000)
  expect(paths()).toEqual([url])
  await vm.runEpTry('retry')
  expect(header(1)).toBe(header())
})

test.each(['team', 'view', 'close', 'endpoint'])('%s exit invalidates waiting and late results cannot clear a newer lock', async exit => {
  const vm = dashboard()
  const read = Promise.withResolvers<Response>(), next = Promise.withResolvers<Response>()
  fetchMock.mockResolvedValueOnce(progress('1')).mockReturnValueOnce(read.promise).mockReturnValueOnce(next.promise)
  const oldRun = vm.runEpTry()
  await tick(1000)
  if (exit === 'team') { vm.activeOrgId++; vm.activeOrgId-- }
  if (exit === 'view') vm.view = 'activity'
  if (exit === 'close') vm.closeEpTry()
  if (exit !== 'endpoint') expect(vm.epTry).toBeNull()
  vm.openEpTry(endpoint)
  const newRun = vm.runEpTry()
  expect(inputs(1).signal!.aborted).toBe(true)
  read.resolve(done())
  await oldRun
  expect(vm.epTryBusy).toBe(true)
  expect(vm.epTryResp).toBe('')
  expect(vm.loadBilling).not.toHaveBeenCalled()
  next.resolve(json({ value: 'new' }))
  await newRun
  expect(vm.epTryResp).toContain('new')
  expect(header(2)).not.toBe(header())
  expect(paths()).toEqual([url, history, url])
})

test('late access cannot replace a newer authorization method or an endpoint reopened for a different team', async () => {
  const vm = dashboard()
  const a = Promise.withResolvers<object>(), b = Promise.withResolvers<object>()
  vm.api.mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
  vm.epTryAuthMethod = 'one'
  vm.loadEpTryAccess()
  vm.epTryAuthMethod = 'two'
  vm.loadEpTryAccess()
  b.resolve({ tier: 'credential' })
  await tick()
  a.resolve({ tier: 'platform' })
  await tick()
  expect(vm.epTryAccess.tier).toBe('credential')
  const stale = Promise.withResolvers<object>()
  vm.api.mockReturnValueOnce(stale.promise)
  vm.openEpTry(endpoint)
  vm.activeOrgId++
  vm.api.mockResolvedValueOnce({ tier: 'tool' })
  vm.openEpTry(endpoint)
  stale.resolve({ tier: 'platform' })
  await tick()
  expect(vm.epTryAccess.tier).toBe('tool')
})

test('Fish voices, own tools and direct publish stay outside catalog idempotency', async () => {
  const vm = dashboard('platform', { id: 'fishaudio.voices.list' })
  fetchMock.mockResolvedValueOnce(json([])).mockResolvedValueOnce(json({}))
  await vm.runEpTry()
  vm.tryTool = { name: 'custom' }
  vm.tryPath = 'item'
  vm.tryMethod = 'POST'
  await vm.runTry()
  vm.openEpTry({ id: TIKTOK_PUBLISH })
  await vm.runEpTry()
  expect(paths()).toEqual(['/orgs/' + vm.activeOrgId + '/provider-resources?provider=fishaudio&kind=voice', '/call/custom/item'])
  expect(header()).toBeNull()
  expect(header(1)).toBeNull()
})

test('no retry identity is exposed to command snippets or storage, and expired keys cannot be sent', async () => {
  const storage = { setItem: vi.fn() }
  vi.stubGlobal('localStorage', storage)
  vi.stubGlobal('sessionStorage', storage)
  const vm = dashboard()
  fetchMock.mockRejectedValueOnce(offline)
  await vm.runEpTry()
  const cli = controller.computed.epTryCliCall.call(vm)
  const curl = controller.computed.epTryCurl.call(vm)
  expect(cli + curl).not.toMatch(/idempotency-key/i)
  expect(cli + curl).not.toContain(header()!)
  expect(storage.setItem).not.toHaveBeenCalled()
  await tick(24 * 3600 * 1000)
  await vm.runEpTry('retry')
  expect(paths()).toEqual([url])
  expect(vm.epTryRecovery.message).toContain('expired')
  expect(vm.elements.epCall).toBeNull()
})

test('a slow initial response can outlast a minute without probe requests or a local timeout', async () => {
  const vm = dashboard()
  const first = Promise.withResolvers<Response>()
  fetchMock.mockReturnValueOnce(first.promise)
  const run = vm.runEpTry()
  await tick(61000)
  expect(paths()).toEqual([url])
  expect(vm.epTryBusy).toBe(true)
  expect(inputs().signal!.aborted).toBe(false)
  first.resolve(json({ answer: 'late' }))
  await run
  expect(vm.epTryResp).toContain('late')
})

test('a body cut on the rejected attempt never promotes its header to an owner', async () => {
  const vm = dashboard()
  const cut = progress()
  vi.spyOn(cut, 'text').mockRejectedValueOnce(offline)
  fetchMock.mockResolvedValueOnce(cut)
  await vm.runEpTry()
  expect(paths()).toEqual([url])
  expect(vm.epTryRecovery).toMatchObject({ retry: true, check: false })
})

test('a 410 with a known charge keeps its receipt when the audit row is missing', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({ detail: { error: 'idempotency_response_lost', call_id: id } }, 410, replayHeaders))
    .mockResolvedValueOnce(json({}, 404)).mockResolvedValueOnce(json({ stored: false, note: 'No saved result.' }))
  const run = vm.runEpTry()
  await tick(1)
  await run
  expect(paths()).toEqual([url, history, saved])
  expect(vm.epTryRecovery.message).toContain('No saved result.')
  expect(vm.epTryCost).toBe(1200)
  expect(vm.elements.epCall).toBeNull()
})

test('a pending async replay does not present the held amount as a charge', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(json({}, 200, { ...replayHeaders, 'X-Treg-Async': 'true' }))
  await vm.runEpTry()
  expect(vm.epTryCost).toBeNull()
  expect(vm.epTryReceipt).toMatchObject({ replay: true, pending: true, reserved: 1200 })
})

test('a closed dialog drops a late initial response, including its audio and telemetry', async () => {
  const vm = dashboard()
  const late = Promise.withResolvers<Response>()
  const create = vi.spyOn(URL, 'createObjectURL')
  fetchMock.mockReturnValueOnce(late.promise)
  const run = vm.runEpTry()
  await tick()
  vm.closeEpTry()
  late.resolve(new Response('late', { headers: { ...replayHeaders, 'Content-Type': 'audio/mpeg' } }))
  await run
  expect(create).not.toHaveBeenCalled()
  expect(vm.epTryResp).toBe('')
  expect(vm.track).not.toHaveBeenCalled()
  expect(vm.loadBilling).not.toHaveBeenCalled()
})

test('signing out cancels recovery before the logout request completes', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress()).mockResolvedValueOnce(json({}, 500))
  const run = vm.runEpTry()
  await tick()
  await vm.logout()
  await run
  await tick(10000)
  expect(paths()).toEqual([url, '/auth/logout'])
  expect(vm.epTry).toBeNull()
  expect(vi.getTimerCount()).toBe(0)
})

test.each([502, 504, 524])('an edge %d without X-Treg-Call-Id keeps the key for explicit same-request retry', async status => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(new Response('<html>gateway error</html>', { status, headers: { 'Content-Type': 'text/html' } }))
    .mockResolvedValueOnce(replay())
  await vm.runEpTry()
  expect(vm.epTryStatus).toBe(status)
  expect(vm.epTryRecovery).toMatchObject({ retry: true, check: false, billed: true })
  expect(vm.epTryRecovery.message).toContain('may still finish and be charged')
  await vm.runEpTry('retry')
  expect(header(1)).toBe(header())
  expect(vm.epTryResp).toContain('answer')
})

test('a subsequent conflict without detail.call_id preserves an already known owner id', async () => {
  const vm = dashboard()
  fetchMock.mockResolvedValueOnce(progress('1')).mockResolvedValueOnce(done())
    .mockResolvedValueOnce(json({ detail: { error: 'idempotency_in_progress' } }, 409, { 'X-Treg-Call-Id': 'b'.repeat(32) }))
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(vm.epTryRecovery).toMatchObject({ retry: true, check: true })
  expect(vm.elements.epCall.id).toBe(id)
})

test('BYOK archive recovery does not display $0 treg charge when no platform settlement occurred', async () => {
  const vm = dashboard('credential')
  fetchMock.mockResolvedValueOnce(progress('1'))
    .mockResolvedValueOnce(json({ call: { status_code: 200, credential_tier: 'credential', cost_charged_micro: 0 }, charged_micro: 0, ledger: [] }))
    .mockResolvedValueOnce(archive())
  const run = vm.runEpTry()
  await tick(1000)
  await run
  expect(vm.epTryResp).toContain('"saved"')
  expect(vm.epTryCost).toBeNull()
})

test('background access policy resolution does not overwrite auth method or abort an active run', async () => {
  const vm = dashboard()
  const slowPolicy = Promise.withResolvers<object>()
  vm.epTryAuthMethods = ['oauth', 'api_key']
  vm.epTryAuthMethod = 'oauth'
  Object.defineProperty(vm, 'epTryConnectedMethods', { get: () => ['api_key'], configurable: true })
  vm.api.mockReturnValueOnce(slowPolicy.promise).mockResolvedValueOnce({ tier: 'platform' })
  const policy = vm.loadEpTryAccessPolicy()
  const callRes = Promise.withResolvers<Response>()
  fetchMock.mockReturnValueOnce(callRes.promise)
  const run = vm.runEpTry()
  slowPolicy.resolve({ tier: 'platform' })
  await policy
  expect(vm.epTryAuthMethod).toBe('oauth')
  expect(vm.epTryBusy).toBe(true)
  expect(inputs().signal!.aborted).toBe(false)
  callRes.resolve(json({ ok: true }))
  await run
  expect(vm.epTryResp).toContain('"ok": true')
})
