import { expect, test, vi } from 'vitest'
import billing from '../src/state/billing.js'
import resources from '../src/state/resources.js'
import computed from '../src/state/resourcesComputed.js'

function page(statusRows: unknown[] | Error) {
  const asked: string[] = []
  const ctx: any = {
    ...resources, activeOrgId: 4, teamResources: [], teamResourceStatus: {}, teamResourcePage: 1,
    teamResourcePageSize: 10, q: '', teamResourceProvider: '', teamResourceKind: '',
    ticket: () => () => true,
    api: async (path: string) => {
      asked.push(path)
      if (path.endsWith('/status')) { if (statusRows instanceof Error) throw statusRows; return statusRows }
      return [{ id: 7, provider: 'agentline', kind: 'number', upstream_id: 'num_1', display_name: '' }]
    },
  }
  return { ctx, asked }
}

const number = {
  id: 7, name: '+12015550100', expires_at: '2027-01-20T13:22:34Z', expires_label: 'Renews',
  balance: '0.05', balance_total: '5.00', currency: 'USD', balance_label: 'Inbound credit',
  alerts: [{ level: 'danger', text: 'Inbound credit: used up, incoming calls are blocked' }], error: null,
}

test('the status of the team resources loads after the list', async () => {
  const { ctx, asked } = page([number])
  await ctx.loadTeamResources()
  await Promise.resolve()
  expect(asked).toEqual(['/orgs/4/provider-resources?source=platform&include_ended=true', '/orgs/4/provider-resources/status'])
  expect(ctx.teamResourceStatus[7].name).toBe('+12015550100')
})

test('a status read that fails leaves the list as it was', async () => {
  const { ctx } = page(new Error('boom'))
  await ctx.loadTeamResources()
  await Promise.resolve()
  expect(ctx.teamResources).toHaveLength(1)
  expect(ctx.teamResourceStatus).toEqual({})
})

test('a status reads as its renewal date and balance', () => {
  expect(resources.teamResourceStatusLines(number)).toEqual([
    'Renews Jan 20, 2027', 'Inbound credit $0.05 of $5.00'])
  expect(resources.teamResourceStatusLines({ id: 7, error: 'not found at the provider' })).toEqual([])
})

test('a resource can be found by the name its provider reports', () => {
  const ctx: any = {
    q: '+1201', teamResourceProvider: '', teamResourceKind: '', teamResourceStatus: { 7: number },
    teamResources: [{ id: 7, provider: 'agentline', kind: 'number', upstream_id: 'num_1', display_name: '' }],
  }
  expect(computed.filteredTeamResources.call(ctx)).toHaveLength(1)
})

const NOW = Date.parse('2026-12-23T10:00:00Z')
const sandbox = (over: object = {}) => ({
  id: 9, provider: 'computesdk', kind: 'sandbox', upstream_id: 'sbx_1', display_name: 'tests', status: 'active',
  state: 'running', expires_at: '2026-12-23T10:42:30Z', paid_micro: 43500,
  details: { runs_on: 'e2b', size: 'small', cpus: 1, memory_mb: 2048, lifetime_ms: 3600000 }, ...over,
})
const board = (resource: any, over: object = {}): any => ({
  ...resources, money: billing.money, teamResources: [resource], teamResourceStatus: {}, teamResourceNow: NOW, q: '',
  teamResourceProvider: '', teamResourceKind: '', teamResourceShowEnded: false, headers: () => ({}), ...over,
})
const listed = (ctx: any) => computed.filteredTeamResources.call(ctx)

test('a sandbox shows its time left, its machine and what it cost', () => {
  const ctx = board(sandbox())
  expect(ctx.teamResourceLifeText(sandbox())).toBe('Ends in 42 min')
  expect(ctx.teamResourceLifeText(sandbox({ expires_at: '2026-12-23T12:05:00Z' }))).toBe('Ends in 2 h 5 min')
  expect(ctx.teamResourceFacts(sandbox())).toEqual(['small · 1 vCPU, 2 GB', 'Paid $0.0435'])
  expect(listed(ctx)).toHaveLength(1)
})

test('a sandbox past its end is behind Show ended, also when it ended with the page open', () => {
  const ctx = board(sandbox(), { teamResourceNow: Date.parse('2026-12-23T10:43:00Z') })
  expect(listed(ctx)).toHaveLength(0)
  expect(computed.endedTeamResources.call(ctx)).toHaveLength(1)
  expect(ctx.isRunningSandbox(sandbox())).toBe(false)
  ctx.teamResourceShowEnded = true
  expect(listed(ctx)).toHaveLength(1)
})

test('the live status wins over the listed end', () => {
  const ctx = board(sandbox(), { teamResourceStatus: { 9: { id: 9, ended: true, expires_at: '2026-12-23T09:59:00Z' } } })
  expect(ctx.teamResourceLife(sandbox()).over).toBe(true)
})

test('a resource without a lifetime never ends', () => {
  const voice = { id: 1, provider: 'fishaudio', kind: 'voice', upstream_id: 'v', status: 'active' }
  const ctx = board(voice)
  expect(ctx.teamResourceLife(voice)).toBe(null)
  expect(listed(ctx)).toHaveLength(1)
  expect(computed.endedTeamResources.call(ctx)).toHaveLength(0)
})

test('extending asks for the new total lifetime, four hours at most', async () => {
  const sent: any[] = []
  const ctx = board(sandbox(), { sandboxDialog: null, loadTeamResources: async () => {} })
  vi.stubGlobal('fetch', async (url: string, init: any) => { sent.push([url, init.method, init.body]); return { ok: true } })
  ctx.beginExtendSandbox(sandbox())
  expect(ctx.sandboxDialog.choices).toEqual([15, 30, 60, 120, 180])
  expect(ctx.sandboxExtraCost(ctx.sandboxDialog)).toBe('about $0.02175')
  const later = (minutes: number) => ctx.sandboxNewEnd({ ...ctx.sandboxDialog, minutes })
  expect([later(15), later(75)].map(end => Date.parse(end + ' 2026'))).toEqual([15, 75].map(m => new Date(sandbox().expires_at).setSeconds(0, 0) + m * 60000))
  expect([15, 60, 180, 210].map(ctx.sandboxMinutesText)).toEqual(['15 minutes', '1 hour', '3 hours', '3 h 30 min'])
  await ctx.submitSandboxDialog()
  expect(sent).toEqual([['/call/computesdk.sandboxes.extend?id=sbx_1', 'POST', '{"timeoutMs":5400000}']])
  expect(ctx.sandboxDialog).toBe(null)
  expect(ctx.sandboxMinutesToAdd(sandbox({ details: { lifetime_ms: 14400000 } }))).toEqual([])
  vi.unstubAllGlobals()
})

test('a refused destroy says why and keeps the dialog open', async () => {
  const ctx = board(sandbox(), { sandboxDialog: null })
  vi.stubGlobal('fetch', async () => ({ ok: false, status: 403, text: async () =>
    '{"detail":{"error":"provider_resource_not_owned","message":"resource is not owned by this organization"}}' }))
  ctx.beginDestroySandbox(sandbox())
  await ctx.submitSandboxDialog()
  expect(ctx.sandboxDialog).toMatchObject({ busy: false, error: 'resource is not owned by this organization' })
  vi.unstubAllGlobals()
})

test('a sandbox the provider does not find is destroyed only once the list says it is over', async () => {
  vi.stubGlobal('fetch', async () => ({ ok: false, status: 404, text: async () => '{"error":"Sandbox not found"}' }))
  const destroy = async (after: any) => {
    const ctx = board(sandbox(), { sandboxDialog: null })
    ctx.loadTeamResources = async () => { ctx.teamResources = [after] }
    ctx.beginDestroySandbox(sandbox())
    await ctx.submitSandboxDialog()
    return ctx.sandboxDialog
  }
  expect(await destroy(sandbox({ state: 'ended', expires_at: '2026-12-23T10:00:00Z' }))).toBe(null)
  expect(await destroy(sandbox())).toMatchObject({
    busy: false, error: 'The provider did not find this sandbox, so it was not destroyed. Ends in 42 min.' })
  vi.unstubAllGlobals()
})
