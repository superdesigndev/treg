import { expect, test } from 'vitest'
import team from '../src/state/team.js'

function member(orgTab: string, canAdmin = false) {
  const asked: string[] = []
  const ctx: any = {
    ...team, canAdmin, orgTab, activeOrgId: 4, elements: {}, activeSlugNow: 'acme',
    ticket: () => () => true,
    loadApiKeys: async () => [], loadApiKeySpend: () => {},
    api: async (path: string) => { asked.push(path); return [{ email: 'owner@acme.dev', role: 'owner' }] },
  }
  return { ctx, asked }
}

test('a member sent to #billing learns which admins can add funds', async () => {
  const { ctx, asked } = member('billing')
  await ctx.loadOrgAdmin()
  await Promise.resolve()
  expect(ctx.memberFunds).toBe(true)
  expect(ctx.orgTab).toBe('keys')
  expect(asked).toEqual(['/orgs/4/admins'])
  expect(ctx.teamAdmins).toEqual([{ email: 'owner@acme.dev', role: 'owner' }])
})

test('a member on another tab sees no funds note', async () => {
  const { ctx, asked } = member('keys')
  await ctx.loadOrgAdmin()
  expect(ctx.memberFunds).toBe(false)
  expect(asked).toEqual([])
})

function creator(api: (path: string, opts?: any) => Promise<any>, myOrgs: any[] = [{ slug: 'old', name: 'Old' }]) {
  const switched: string[] = []
  const ctx: any = {
    ...team, sessionMode: true, newOrg: true, newOrgName: 'Acme', myOrgs, cfg: { orgs: {} },
    api, loadAll: async () => {}, switchOrg: (o: any) => { switched.push(o.slug) }, save: () => {},
  }
  return { ctx, switched }
}

test('a create that never answers switches to the team the server already made', async () => {
  const posts: string[] = []
  const { ctx, switched } = creator(async (path, opts) => {
    if (opts?.method === 'POST') { posts.push(path); throw new TypeError('Failed to fetch') }
    return [{ slug: 'old', name: 'Old' }, { slug: 'acme', name: 'Acme' }]
  })
  await ctx.createOrg()
  expect(posts).toEqual(['/orgs'])
  expect(switched).toEqual(['acme'])
  expect(ctx.newOrg).toBe(false)
  expect(ctx.orgErr).toBe('')
  expect(ctx.orgBusy).toBe(false)
})

test('a create that never answers and made nothing says to check before retrying', async () => {
  const { ctx, switched } = creator(async (_path, opts) => {
    if (opts?.method === 'POST') throw new DOMException('aborted', 'AbortError')
    return [{ slug: 'old', name: 'Old' }]
  })
  await ctx.createOrg()
  expect(switched).toEqual([])
  expect(ctx.newOrg).toBe(true)
  expect(ctx.orgErr).toMatch(/may already exist/)
  expect(ctx.orgBusy).toBe(false)
})

test('a refused create still shows the server detail', async () => {
  const { ctx } = creator(async () => { throw Object.assign(new Error('x'), { status: 400, detail: 'reserved name' }) })
  await ctx.createOrg()
  expect(ctx.orgErr).toBe('Could not create: reserved name')
})
