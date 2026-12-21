import { expect, test } from 'vitest'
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
  expect(asked).toEqual(['/orgs/4/provider-resources?source=platform', '/orgs/4/provider-resources/status'])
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
