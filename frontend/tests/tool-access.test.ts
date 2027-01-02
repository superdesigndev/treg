import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import ToolAccessPicker from '../src/components/ToolAccessPicker.vue'
import agents from '../src/state/agents.js'
import catalog from '../src/state/catalog.js'
import connectionsComputed from '../src/state/connectionsComputed.js'
import sessionComputed from '../src/state/sessionComputed.js'
import team from '../src/state/team.js'
import {
  addCatalogItem, catalogItemLabel, createCatalogSearch, groupCatalogItems, matchProviders,
  parseToolAccess, removeCatalogItem, removeStaleOwn, serializeToolAccess, setOwnTools,
  toolAccessFooterSummary, toolAccessSummary, typedCatalogItem, unchosenToolAccess, withheldTeamKeys,
  type CatalogRow, type CatalogSearchResult, type CatalogSearchState, type ToolAccess, type ToolAccessDraft,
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
    ['excluded provider and tool', ['catalog:all', 'catalog:except:exa', 'catalog:except:treg.companies.search', 'crm']],
    ['unknown former exclusions', ['catalog:all', 'catalog:except:gone', 'catalog:except:gone.old.search']],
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
      mode: 'custom', own: { crm: true, mailer: false }, catalogMode: 'include',
      includedCatalog: ['catalog:apollo', 'exa.web.search'], excludedCatalog: [], staleOwn: ['old-tool'],
    })
    expect(parseToolAccess(['crm'], OWN).catalogMode).toBe('include')
    expect(parseToolAccess(['catalog:all'], OWN).catalogMode).toBe('all')
  })

  test('an own tool named like a catalog id is an own tool', () => {
    expect(parseToolAccess(['my.own.tool'], ['my.own.tool'])).toMatchObject({ own: { 'my.own.tool': true }, catalogMode: 'include' })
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
      catalogMode: 'include',
      includedCatalog: ['exa.web.search'],
    })
    expect(serializeToolAccess({ ...draft, includedCatalog: [] })).toEqual(['my.own.tool'])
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
    expect(serializeToolAccess({ ...draft, includedCatalog: [] })).toEqual([])
    expect(addCatalogItem(parseToolAccess([], OWN), 'catalog:all').catalogMode).toBe('all')
  })

  test('switching modes never turns permissions into exclusions or exclusions into permissions', () => {
    const picked = parseToolAccess(['catalog:exa', 'crm', 'treg.companies.search'], OWN)
    const empty: ToolAccessDraft = { ...picked, catalogMode: 'exclude' }
    expect(serializeToolAccess(empty)).toEqual(['catalog:all', 'crm'])
    const blocked = addCatalogItem(addCatalogItem(empty, 'catalog:hunter'), 'exa.web.search')
    const saved = ['catalog:all', 'catalog:except:exa.web.search', 'catalog:except:hunter', 'crm']
    expect(serializeToolAccess(blocked)).toEqual(saved)
    expect(parseToolAccess(saved, OWN)).toMatchObject({
      catalogMode: 'exclude', excludedCatalog: ['exa.web.search', 'catalog:hunter'], includedCatalog: [],
    })
    expect(serializeToolAccess({ ...blocked, catalogMode: 'include' })).toEqual(serializeToolAccess(picked))
    expect(serializeToolAccess({ ...blocked, catalogMode: 'all' })).toEqual(['catalog:all', 'crm'])
    expect(serializeToolAccess(removeCatalogItem(blocked, 'catalog:hunter'))).toEqual(saved.filter(i => !i.endsWith('hunter')))
    expect(serializeToolAccess({ ...blocked, mode: 'all' })).toBeNull()
  })

  test('only the exclude mode accepts pasted exclusions', () => {
    expect(typedCatalogItem('catalog:except:exa')).toBeNull()
    expect(typedCatalogItem('catalog:except:exa', 'exclude')).toBe('catalog:exa')
    expect(typedCatalogItem('catalog:except:exa.web.search', 'exclude')).toBe('exa.web.search')
    expect(typedCatalogItem('catalog:exa', 'exclude')).toBe('catalog:exa')
    expect(typedCatalogItem('exa.web.search', 'exclude')).toBe('exa.web.search')
    expect(typedCatalogItem('catalog:all', 'exclude')).toBeNull()
    expect(typedCatalogItem('catalog:except:', 'exclude')).toBeNull()
  })

  test('groups picks by provider, and a whole provider hides the ids it covers without dropping them', () => {
    const items = ['hunter.people.email.find', 'exa.web.search', 'catalog:exa', 'exa.people.search']
    expect(groupCatalogItems(items)).toEqual([
      { provider: 'exa', whole: true, items: ['catalog:exa'] },
      { provider: 'hunter', whole: false, items: ['hunter.people.email.find'] },
    ])
    const draft = parseToolAccess(items, OWN)
    expect(groupCatalogItems(removeCatalogItem(draft, 'catalog:exa').includedCatalog)[0].items).toEqual(['exa.people.search', 'exa.web.search'])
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
  expect(toolAccessSummary(['catalog:all', 'catalog:except:exa', 'catalog:except:treg.jobs.search'], OWN)).toEqual({
    label: 'Catalog except 2', title: 'Catalog except: All exa tools, treg.jobs.search',
  })
  expect(toolAccessSummary(['crm', 'catalog:exa'], OWN).title).toBe('Your own tools: crm\nCatalog: All exa tools')
  const many = Array.from({ length: 12 }, (_, i) => 'tool-' + String(i).padStart(2, '0'))
  expect(toolAccessSummary(many, many).title).toMatch(/tool-09 and 2 more$/)
})

test.each<[string, ToolAccessDraft, string]>([
  ['nothing chosen', unchosenToolAccess(OWN), 'Choose which tools this agent can use.'],
  ['everything', parseToolAccess(null, OWN), 'Every tool, now and later. Catalog calls spend team balance.'],
  ['an empty list', parseToolAccess([], OWN), 'No tools selected, so every call will be refused.'],
  ['own tools only', parseToolAccess(OWN, OWN), '2 own tools. Catalog calls are refused.'],
  ['a mix', parseToolAccess(['crm', 'mailer', 'catalog:harvestapi', 'exa.web.search'], OWN),
    '2 own tools, 1 full provider and 1 catalog tool. Catalog calls spend team balance.'],
  ['the whole catalog', parseToolAccess(['crm', 'catalog:all', 'exa.web.search'], OWN), '1 own tool and the whole catalog. Catalog calls spend team balance.'],
  ['ids a provider covers', parseToolAccess(['catalog:exa', 'exa.web.search'], OWN), '1 full provider. Catalog calls spend team balance.'],
  ['two exclusions', parseToolAccess(['catalog:all', 'catalog:except:hunter', 'catalog:except:exa'], OWN),
    'The whole catalog except 2 providers. Catalog calls spend team balance.'],
  ['an excluded tool', parseToolAccess(['crm', 'catalog:all', 'catalog:except:exa.web.search'], OWN),
    '1 own tool and the whole catalog except 1 tool. Catalog calls spend team balance.'],
  ['no exclusions', { ...parseToolAccess([], OWN), catalogMode: 'exclude' }, 'The whole catalog. Catalog calls spend team balance.'],
])('the footer describes %s', (_, draft, text) => { expect(toolAccessFooterSummary(draft)).toBe(text) })

describe('whole providers offered for a search', () => {
  const slugs = ['apollo', 'dataforseo', 'exa', 'fiber-ai', 'firecrawl', 'harvestapi', 'hunter', 'treg']
  const name = (slug: string) => ({ harvestapi: 'HarvestAPI', 'fiber-ai': 'Fiber AI' })[slug] || slug
  test.each([
    ['', ['treg', 'exa', 'firecrawl', 'harvestapi', 'hunter', 'dataforseo', 'apollo', 'fiber-ai']],
    ['Harvest', ['harvestapi']], ['fiber a', ['fiber-ai']], ['routed', ['treg']], ['catalog:exa', ['exa']],
    ['e', ['exa', 'dataforseo', 'fiber-ai', 'firecrawl', 'harvestapi', 'hunter', 'treg']],
    ['nobody', []],
  ])('%j offers %j', (text, offered) => { expect(matchProviders(text, slugs, name)).toEqual(offered) })

  test('popular providers come once, then the rest in display name order', () => {
    expect(matchProviders('', ['hunter', 'fiber-ai', 'apollo', 'treg', 'brightdata'], slug =>
      ({ 'fiber-ai': 'Fiber AI', brightdata: 'A Bright Data' })[slug] || slug))
      .toEqual(['treg', 'hunter', 'brightdata', 'apollo', 'fiber-ai'])
  })
})

describe('team keys a limited caller cannot use', () => {
  const held = (extra: Record<string, unknown>) => connectionsComputed.teamKeys.call({
    plats: { providerCounts: { apollo: 3, exa: 19, hunter: 35, opendata: 2, treg: 100 } },
    providerIndex: new Map([
      ['hunter', { base_url: 'https://api.hunter.io/v2', auth_kind: 'key' }], ['apollo', { base_url: 'https://api.apollo.io', auth_kind: 'key' }],
      ['opendata', { base_url: 'https://open.example', auth_kind: 'public' }],
    ]),
    connections: [], secrets: [], tools: [], ...extra,
  } as any)

  test('finds a bare key, a connection and an own tool at the provider’s address', () => {
    expect(held({ secrets: [{ id: 1, name: 'hunter' }, { id: 2, name: 'my-key' }] })).toEqual([{ provider: 'hunter', tools: [] }])
    expect(held({ connections: [{ id: 5, provider: 'exa' }], tools: [{ name: 'exa-main', base_url: 'https://api.exa.ai', bindings: [{ secret_id: 5 }] }] }))
      .toEqual([{ provider: 'exa', tools: ['exa-main'] }])
    expect(held({ tools: [{ name: 'leads', base_url: 'https://api.hunter.io' }, { name: 'near', base_url: 'https://api.hunter.io/v20' }] }))
      .toEqual([{ provider: 'hunter', tools: ['leads'] }])
  })

  test('a public provider ignores a key that shares its name, and routed tools hold none', () => {
    expect(held({ secrets: [{ id: 1, name: 'opendata' }, { id: 2, name: 'treg' }] })).toEqual([])
  })

  test('checking one of the tools that use the key lifts the refusal', () => {
    const keys = [{ provider: 'hunter', tools: ['crm'] }, { provider: 'apollo', tools: [] }]
    expect(withheldTeamKeys(keys, parseToolAccess(['mailer'], OWN))).toEqual(['hunter', 'apollo'])
    expect(withheldTeamKeys(keys, parseToolAccess(['crm'], OWN))).toEqual(['apollo'])
  })
})

test('the platform list brings the counts the picker shows, from the page or the server', async () => {
  const body = { platforms: [{ slug: 'web' }], providers: { exa: 'Exa' }, provider_counts: { exa: 19, treg: 100 }, total_endpoints: 119 }
  const page = (inline: string | null, api = vi.fn(async () => body)) => {
    vi.stubGlobal('document', { getElementById: () => inline && { textContent: inline, remove() {} } })
    return { ...catalog, api, plats: { list: [], providers: {}, providerCounts: {}, totalEndpoints: 0, loaded: false, loading: false } } as any
  }
  try {
    for (const vm of [page(JSON.stringify(body)), page(null)]) {
      await vm.loadPlatforms()
      expect(vm.plats).toMatchObject({ providers: { exa: 'Exa' }, providerCounts: { exa: 19, treg: 100 }, totalEndpoints: 119, loaded: true, settled: true })
    }
    const older = page(null, vi.fn(async () => ({ platforms: [], providers: {} }) as any))
    await older.loadPlatforms()
    expect(older.plats).toMatchObject({ providerCounts: {}, totalEndpoints: 0, loaded: true })
  } finally { vi.unstubAllGlobals() }
})

describe('catalog search', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })
  const row = (id: string): CatalogRow => ({ id, provider: id.split('.')[0] })
  function setup() {
    const calls: { q: string, signal: AbortSignal, resolve: (r: CatalogSearchResult) => void, reject: (e: Error) => void }[] = []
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
    expect(last()).toEqual({ phase: 'done', rows: [row('apollo.people.search')], total: 1 })
  })

  test('keeps the server total and falls back to the row count', async () => {
    const { calls, finder, last } = setup()
    const rows = [row('exa.web.search')]
    finder.type('exa'); await vi.advanceTimersByTimeAsync(350)
    calls[0].resolve({ rows, total: 81 }); await vi.advanceTimersByTimeAsync(0)
    expect(last()).toEqual({ phase: 'done', rows, total: 81 })
    finder.type('web'); await vi.advanceTimersByTimeAsync(350)
    calls[1].resolve({ rows }); await vi.advanceTimersByTimeAsync(0)
    expect(last()).toEqual({ phase: 'done', rows, total: 1 })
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
      loadOrgAdmin: async () => { vm.orgErr = '' }, loadPlatforms: vi.fn(),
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
    expect(vm.accessMember).toBe(m)
    await vm.saveAccess(m)
    expect(sent[0].body.tool_access).toEqual(m.tool_access)
    expect(vm.editAccess).toBeNull()
  })

  test('one dialog is open at a time, each asks for the catalog, and an owner has none', () => {
    const { vm } = page()
    const open = () => [vm.editAccess != null, vm.showAddAgent, vm.showInvite]
    vm.openAccess(member(null)); expect(open()).toEqual([true, false, false])
    vm.openAddAgent(); expect(open()).toEqual([false, true, false])
    vm.openInvite(); expect(open()).toEqual([false, false, true])
    expect(vm.loadPlatforms).toHaveBeenCalledTimes(3)
    vm.closeAccessDialogs(); expect(open()).toEqual([false, false, false])
    vm.openAccess({ ...member(null), role: 'owner' }); expect(open()).toEqual([false, false, false])
  })

  test('a refused save says why after the roster reloads', async () => {
    const { vm } = page({ api: async () => { throw { status: 422, detail: 'unknown tool' } } })
    const m = member([])
    vm.openAccess(m)
    await vm.saveAccess(m)
    expect(vm.orgErr).toBe('Set access failed: unknown tool')
    expect(vm.editAccess).toBe(9)   // the dialog stays open with the draft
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
    expect(vm.agentErr).toContain('Choose which tools')
    vm.agentAccess = setOwnTools({ ...vm.agentAccess, mode: 'custom' }, OWN, true)
    await vm.createAgent()
    expect(sent[0].body.tool_access).toEqual(OWN)
    expect(vm.agentAccess).toEqual(unchosenToolAccess(OWN))
    expect(vm.showAddAgent).toBe(false)
  })

  test('scoping a detected agent drops the choices of an earlier form', () => {
    const { vm } = page()
    vm.agentAccess = parseToolAccess(['catalog:all', 'crm'], OWN)
    vm.promoteObserved({ member: 'a@example.com', client: 'codex' })
    expect(vm.agentAccess).toEqual(unchosenToolAccess(OWN))
    expect(vm.promotePending).toEqual({ member: 'a@example.com', client: 'codex' })
  })

  test('an agent added after a cancelled scoping is not linked to that runtime', () => {
    const { vm } = page({ projects: [{ id: 3 }, { id: 4 }], agentProjSel: { 3: false } })
    vm.promoteObserved({ member: 'a@example.com', client: 'codex' })
    vm.closeAccessDialogs()
    vm.openAddAgent()
    expect(vm).toMatchObject({ promotePending: null, promoteHint: '', agentName: '', agentProjSel: { 3: true, 4: true } })
  })

  test('an invite is all tools by default and a list once narrowed', async () => {
    const { vm, sent } = page()
    vm.openInvite()
    await vm.sendInvite()
    expect(vm.showInvite).toBe(false)
    vm.inviteEmail = 'b@example.com'
    vm.inviteAccess = { ...vm.inviteAccess, mode: 'custom', catalogMode: 'include' }
    await vm.sendInvite()
    expect(sent.map(s => s.body.tool_access)).toEqual([null, OWN])
    expect(vm.inviteAccess.mode).toBe('all')
  })

  test('catalog search drops hub tools, which a list cannot grant', async () => {
    const { vm } = page({ api: async () => ({ total: 123, results: [
      { id: 'exa.web.search', provider: 'exa' }, { id: 'team/leads', provider: 'team', kind: 'hub' }, { notice: 'x' },
    ] }) })
    expect(await vm.searchCatalogTools('web', new AbortController().signal)).toEqual({ rows: [{ id: 'exa.web.search', provider: 'exa' }], total: 123 })
  })
})

describe('the picker', () => {
  const render = (modelValue: ToolAccessDraft, props = {}) => renderToString(createSSRApp(ToolAccessPicker, {
    modelValue, ownNames: OWN, search: async () => [], ...props,
  }))
  const catalogProps = { providerCounts: { exa: 1, harvestapi: 25, treg: 100 }, totalEndpoints: 4321, providerName: (s: string) => s === 'harvestapi' ? 'HarvestAPI' : s }

  test('shows neither list until a choice is made, and says where one is required', async () => {
    const html = await render(unchosenToolAccess(OWN), { requireChoice: true })
    expect(html).toContain('aria-required="true"')
    expect(html).not.toMatch(/ checked|Your own tools<|Whole catalog/)
    expect(await render(parseToolAccess(null, OWN))).not.toContain('aria-required')
  })

  test('groups what is granted by provider, with the raw grant in a whole provider’s hover text', async () => {
    const html = await render(parseToolAccess(['old-tool', 'catalog:harvestapi', 'harvestapi.linkedin.profile', 'treg.companies.search'], OWN), catalogProps)
    expect(html).toContain('<b>HarvestAPI</b>')
    expect(html).toContain('title="catalog:harvestapi">All 25 tools, including ones added later')
    expect(html).not.toContain('harvestapi.linkedin.profile')
    expect(html).toContain('<b>Routed tools</b>')
    expect(html).toContain('aria-label="Remove old-tool"')
    expect(html).toContain('aria-label="Remove treg.companies.search"')
    expect(await render(parseToolAccess(['catalog:all'], OWN), catalogProps)).toContain('4,321 tools, including ones added later')
  })

  test('says what is granted in words while the counts are missing', async () => {
    expect(await render(parseToolAccess(['catalog:all'], OWN))).toContain('Every catalog tool, including ones added later')
    const html = await render(parseToolAccess(['catalog:exa', 'catalog:treg'], OWN))
    expect(html).toContain('All exa tools, including ones added later')
    expect(html).toContain('All routed tools, including ones added later')
  })

  test('names empty sections', async () => {
    const html = await render(parseToolAccess([], []), { ownNames: [] })
    expect(html).toContain('No own tools registered yet.')
    expect(html).toContain('No catalog tools selected.')
  })

  test('shows exclusions separately from allowed own tools and withheld keys', async () => {
    const html = await render(parseToolAccess(['catalog:all', 'catalog:except:exa', 'crm'], OWN),
      { ...catalogProps, ownToolProviders: ['exa'], withheldTeamKeys: ['hunter'] })
    expect(html).toContain('Excluded</div>')
    expect(html).toContain('title="catalog:except:exa"')
    expect(html).toContain('Your selected own tools still work')
    expect(html).toContain('your team connected its own hunter key')
    expect(html).toContain('All except selected')
    expect(html.indexOf('title="catalog:except:exa"')).toBeLessThan(html.indexOf('your team connected its own hunter key'))
  })

  test('hides the withheld team key warning when the whole provider is excluded', async () => {
    const html = await render(parseToolAccess(['catalog:all', 'catalog:except:exa'], OWN),
      { ...catalogProps, withheldTeamKeys: ['exa'] })
    expect(html).not.toContain('your team connected its own exa key')
  })

  test('warns only for a granted provider whose team key is withheld', async () => {
    const refusal = 'Direct calls are refused because your team connected its own exa key.'
    const withheld = { withheldTeamKeys: ['exa'] }
    expect(await render(parseToolAccess(['exa.web.search'], OWN), withheld)).toContain(refusal)
    expect(await render(parseToolAccess(['catalog:all'], OWN), withheld)).toContain(refusal)
    expect(await render(parseToolAccess(['treg.companies.search'], OWN), withheld)).not.toContain(refusal)
    expect(await render(parseToolAccess(null, OWN), withheld)).not.toContain(refusal)
  })
})
