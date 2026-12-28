import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import ToolAccessPicker from '../src/components/ToolAccessPicker.vue'
import agents from '../src/state/agents.js'
import sessionComputed from '../src/state/sessionComputed.js'
import team from '../src/state/team.js'
import {
  addCatalogItem, catalogItemLabel, createCatalogSearch, parseToolAccess, removeCatalogItem, removeStaleOwn,
  serializeToolAccess, setOwnTools, toolAccessSummary, typedCatalogItem, unchosenToolAccess,
  type CatalogRow, type CatalogSearchState, type ToolAccess, type ToolAccessDraft,
} from '../src/toolAccess'

const OWN = ['crm', 'mailer']

describe('parse and serialize', () => {
  test.each<[string, ToolAccess]>([
    ['everything', null],
    ['nothing', []],
    ['some own tools', ['crm']],
    ['every own tool, which stays a list', ['crm', 'mailer']],
    ['the whole catalog', ['catalog:all']],
    ['one provider', ['catalog:exa']],
    ['every routed tool', ['catalog:treg']],
    ['an exact id', ['exa.web.search']],
    ['a routed id', ['treg.companies.search']],
    ['a deleted own tool', ['old-tool']],
    ['a retired catalog id', ['gone.old.search']],
    ['the whole catalog beside a retired id', ['catalog:all', 'gone.old.search']],
    ['a mix', ['catalog:exa', 'crm', 'old-tool', 'treg.companies.search']],
  ])('%s survives opening and saving unchanged', (_, access) => {
    expect(serializeToolAccess(parseToolAccess(access, OWN))).toEqual(access)
  })

  test('sorts and removes duplicates', () => {
    expect(serializeToolAccess(parseToolAccess(['mailer', 'exa.web.search', 'crm', 'crm'], OWN)))
      .toEqual(['crm', 'exa.web.search', 'mailer'])
  })

  test('puts each entry in its own part of the draft', () => {
    expect(parseToolAccess(['crm', 'old-tool', 'exa.web.search', 'catalog:apollo'], OWN)).toEqual({
      mode: 'custom', own: { crm: true, mailer: false }, catalogMode: 'custom',
      catalogItems: ['catalog:apollo', 'exa.web.search'], staleOwn: ['old-tool'],
    })
    expect(parseToolAccess(['crm'], OWN).catalogMode).toBe('none')
    expect(parseToolAccess(['catalog:all'], OWN).catalogMode).toBe('all')
  })

  test('an own tool named like a catalog id is an own tool', () => {
    expect(parseToolAccess(['my.own.tool'], ['my.own.tool'])).toMatchObject({ own: { 'my.own.tool': true }, catalogMode: 'none' })
  })

  test('accessNames excludes tools and recipes whose names collide with catalog ids', () => {
    const ctx = {
      tools: [{ name: 'my.own.tool', bundle_id: null }, { name: 'exa.web.search', bundle_id: null, grantable: false }],
      recipes: [{ name: 'my.recipe' }, { name: 'tomba.people.email.find', grantable: false }],
    }
    const ownNames = sessionComputed.accessNames.call(ctx as any)
    expect(ownNames).toEqual(['my.own.tool', 'my.recipe'])
    const draft = parseToolAccess(['exa.web.search', 'my.own.tool'], ownNames)
    expect(draft).toMatchObject({
      own: { 'my.own.tool': true, 'my.recipe': false },
      catalogMode: 'custom',
      catalogItems: ['exa.web.search'],
    })
    expect(serializeToolAccess({ ...draft, catalogMode: 'none' })).toEqual(['my.own.tool'])
  })

  test('narrowing "All tools" starts from everything, as a list', () => {
    expect(serializeToolAccess({ ...parseToolAccess(null, OWN), mode: 'custom' })).toEqual(['catalog:all', 'crm', 'mailer'])
  })

  test('a new agent has no choice made and nothing granted', () => {
    const draft = unchosenToolAccess(OWN)
    expect(draft.mode).toBeNull()
    expect(() => serializeToolAccess(draft)).toThrow()
    expect(serializeToolAccess({ ...draft, mode: 'custom' })).toEqual([])
  })
})

describe('edits', () => {
  test('checking and unchecking own tools leaves catalog and stale entries alone', () => {
    const draft = parseToolAccess(['crm', 'old-tool', 'exa.web.search'], OWN)
    expect(serializeToolAccess(setOwnTools(draft, OWN, true))).toEqual(['crm', 'exa.web.search', 'mailer', 'old-tool'])
    expect(serializeToolAccess(setOwnTools(draft, OWN, false))).toEqual(['exa.web.search', 'old-tool'])
    expect(serializeToolAccess(removeStaleOwn(draft, 'old-tool'))).toEqual(['crm', 'exa.web.search'])
  })

  test('adding and removing catalog entries', () => {
    let draft = parseToolAccess([], OWN)
    draft = addCatalogItem(addCatalogItem(addCatalogItem(draft, 'exa.web.search'), 'catalog:apollo'), 'exa.web.search')
    expect(serializeToolAccess(draft)).toEqual(['catalog:apollo', 'exa.web.search'])
    expect(serializeToolAccess(removeCatalogItem(draft, 'exa.web.search'))).toEqual(['catalog:apollo'])
    expect(serializeToolAccess({ ...draft, catalogMode: 'none' })).toEqual([])
    expect(addCatalogItem(parseToolAccess([], OWN), 'catalog:all').catalogMode).toBe('all')
  })

  test.each([
    [' exa.web.search ', 'exa.web.search'], ['treg.companies.search', 'treg.companies.search'],
    ['Catalog:Exa', 'catalog:exa'], ['catalog:all', 'catalog:all'],
    ['catalog:', null], ['catalog:exa.web', null], ['exa', null], ['find companies', null], ['', null],
  ])('typed %j reads as %j', (text, item) => { expect(typedCatalogItem(text)).toBe(item) })

  test('labels a provider grant in words and an exact id as itself', () => {
    expect(catalogItemLabel('catalog:harvestapi')).toBe('All harvestapi tools')
    expect(catalogItemLabel('treg.companies.search')).toBe('treg.companies.search')
  })
})

test.each<[ToolAccess, string]>([
  [null, 'All'], [[], 'None'], [['crm', 'mailer'], '2 own'], [['crm', 'old-tool'], '2 own'],
  [['exa.web.search', 'catalog:apollo'], '2 catalog'], [['catalog:all'], 'All catalog'],
  [['crm', 'exa.web.search', 'treg.companies.search'], '1 own, 2 catalog'], [['crm', 'catalog:all'], '1 own, all catalog'],
])('the Tools cell shows %j as %s', (access, label) => { expect(toolAccessSummary(access, OWN).label).toBe(label) })

test('the hover text names what is granted and stays short', () => {
  expect(toolAccessSummary(['crm', 'catalog:exa'], OWN).title).toBe('Your own tools: crm\nCatalog: All exa tools')
  const many = Array.from({ length: 12 }, (_, i) => 'tool-' + String(i).padStart(2, '0'))
  expect(toolAccessSummary(many, many).title).toMatch(/tool-09 and 2 more$/)
})

describe('catalog search', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })
  const row = (id: string): CatalogRow => ({ id, provider: id.split('.')[0] })
  function setup() {
    const calls: { q: string, signal: AbortSignal, resolve: (r: CatalogRow[]) => void, reject: (e: Error) => void }[] = []
    const shown: CatalogSearchState[] = []
    const finder = createCatalogSearch((q, signal) => new Promise((resolve, reject) => { calls.push({ q, signal, resolve, reject }) }), s => shown.push(s), 350)
    return { calls, finder, last: () => shown.at(-1)! }
  }

  test('asks once, after typing pauses', async () => {
    const { calls, finder } = setup()
    finder.type('ex'); await vi.advanceTimersByTimeAsync(200)
    finder.type('exa'); await vi.advanceTimersByTimeAsync(350)
    expect(calls.map(c => c.q)).toEqual(['exa'])
  })

  test('a late answer to older text never replaces the newer one', async () => {
    const { calls, finder, last } = setup()
    finder.type('exa'); await vi.advanceTimersByTimeAsync(350)
    finder.type('apollo'); await vi.advanceTimersByTimeAsync(350)
    expect(calls[0].signal.aborted).toBe(true)
    calls[1].resolve([row('apollo.people.search')]); await vi.advanceTimersByTimeAsync(0)
    calls[0].resolve([row('exa.web.search')]); await vi.advanceTimersByTimeAsync(0)
    expect(last()).toEqual({ phase: 'done', rows: [row('apollo.people.search')] })
  })

  test('reports a failure, but not one it caused by stopping', async () => {
    const { calls, finder, last } = setup()
    finder.type('exa'); await vi.advanceTimersByTimeAsync(350)
    calls[0].reject(new Error('down')); await vi.advanceTimersByTimeAsync(0)
    expect(last().phase).toBe('error')
    finder.type('apollo'); await vi.advanceTimersByTimeAsync(350)
    finder.stop(); calls[1].reject(new Error('aborted')); await vi.advanceTimersByTimeAsync(0)
    expect(last().phase).toBe('searching')
  })

  test('one letter or a provider grant is not searched', async () => {
    const { calls, finder } = setup()
    finder.type('e'); await vi.advanceTimersByTimeAsync(350)
    finder.type('catalog:exa'); await vi.advanceTimersByTimeAsync(350)
    expect(calls).toEqual([])
  })
})

describe('what the Team page sends', () => {
  function page(extra: Record<string, unknown> = {}) {
    const sent: { path: string, body: any }[] = []
    const vm: any = {
      ...agents, ...team, accessNames: OWN, projects: [], activeOrgId: 4, editAccess: null, orgErr: '',
      agentName: 'bot', agentRole: 'member', agentCap: -1, inviteEmail: 'a@example.com', inviteRole: 'member', inviteLocalRun: true,
      ticket: () => () => true, beginCredentialIssue: () => ({ org_id: 4 }),
      finishCredentialIssue: async () => {}, failCredentialIssue: async () => {},
      loadOrgAdmin: async () => { vm.orgErr = '' },
      api: async (path: string, options: any) => { if (options?.body) sent.push({ path, body: JSON.parse(options.body) }); return {} },
      ...extra,
    }
    return { vm, sent }
  }
  const member = (tool_access: ToolAccess) => ({ user_id: 9, role: 'member', name: 'bot', tool_access, project_access: [3], local_run_enabled: true })

  test('saving an editor nobody changed sends the stored list, catalog and stale entries included', async () => {
    const { vm, sent } = page()
    const m = member(['catalog:exa', 'crm', 'mailer', 'old-tool'])
    vm.openAccess(m)
    await vm.saveAccess(m)
    expect(sent[0].body.tool_access).toEqual(m.tool_access)
  })

  test('a refused save says why after the roster reloads', async () => {
    const { vm } = page({ api: async () => { throw { status: 422, detail: 'unknown tool' } } })
    const m = member([])
    vm.openAccess(m)
    await vm.saveAccess(m)
    expect(vm.orgErr).toBe('Set access failed: unknown tool')
  })

  test('the local-run switch sends the stored tool access and never names projects', async () => {
    const { vm, sent } = page()
    await vm.setLocalRun(member(['catalog:exa', 'old-tool']), false)
    expect(sent[0].body).toEqual({ tool_access: ['catalog:exa', 'old-tool'], local_run_enabled: false })
  })

  test('an agent needs a choice, then sends every checked own tool as a list', async () => {
    const { vm, sent } = page()
    vm.openAddAgent()
    await vm.createAgent()
    expect(sent).toEqual([])
    expect(vm.agentErr).toContain('Only these')
    vm.agentAccess = setOwnTools({ ...vm.agentAccess, mode: 'custom' }, OWN, true)
    await vm.createAgent()
    expect(sent[0].body.tool_access).toEqual(OWN)
    expect(vm.agentAccess).toEqual(unchosenToolAccess(OWN))
  })

  test('scoping a detected agent drops the choices of an earlier form', () => {
    const { vm } = page()
    vm.agentAccess = parseToolAccess(['catalog:all', 'crm'], OWN)
    vm.promoteObserved({ member: 'a@example.com', client: 'codex' })
    expect(vm.agentAccess).toEqual(unchosenToolAccess(OWN))
  })

  test('an invite is all tools by default and a list once narrowed', async () => {
    const { vm, sent } = page()
    vm.openInvite()
    await vm.sendInvite()
    vm.inviteEmail = 'b@example.com'
    vm.inviteAccess = { ...vm.inviteAccess, mode: 'custom', catalogMode: 'none' }
    await vm.sendInvite()
    expect(sent.map(s => s.body.tool_access)).toEqual([null, OWN])
    expect(vm.inviteAccess.mode).toBe('all')
  })

  test('catalog search drops hub tools, which a list cannot grant', async () => {
    const { vm } = page({ api: async () => ({ results: [
      { id: 'exa.web.search', provider: 'exa' }, { id: 'team/leads', provider: 'team', kind: 'hub' }, { notice: 'x' },
    ] }) })
    expect(await vm.searchCatalogTools('web', new AbortController().signal)).toEqual([{ id: 'exa.web.search', provider: 'exa' }])
  })
})

describe('the picker', () => {
  const render = (modelValue: ToolAccessDraft, props = {}) => renderToString(createSSRApp(ToolAccessPicker, {
    modelValue, ownNames: OWN, search: async () => [], ...props,
  }))

  test('asks for a choice only where one is required', async () => {
    expect(await render(unchosenToolAccess(OWN), { requireChoice: true })).toContain('Choose access before creating.')
    expect(await render(parseToolAccess(null, OWN), { requireChoice: true })).not.toContain('Choose access before creating.')
  })

  test('shows stored entries, with the raw grant in a provider chip’s hover text', async () => {
    const html = await render(parseToolAccess(['old-tool', 'catalog:harvestapi', 'treg.companies.search'], OWN))
    expect(html).toContain('All harvestapi tools')
    expect(html).toContain('title="catalog:harvestapi"')
    expect(html).toContain('Remove old-tool')
    expect(html).toContain('Remove treg.companies.search')
    expect(html).toContain('Catalog tools never use an account your team connected.')
  })

  test('warns about an empty list, not about a team with no own tools', async () => {
    const warning = 'no tool can be used'
    expect(await render(parseToolAccess(['catalog:exa'], []), { ownNames: [] })).not.toContain(warning)
    expect(await render(parseToolAccess([], []), { ownNames: [] })).toContain(warning)
  })
})
