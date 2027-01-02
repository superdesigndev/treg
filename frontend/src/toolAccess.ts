/** Null grants every tool. A list grants named tools and may exclude catalog entries from catalog:all. */
export type ToolAccess = string[] | null

export interface ToolAccessDraft {
  /** null: not chosen yet (a new agent). */
  mode: 'all' | 'custom' | null
  own: Record<string, boolean>
  catalogMode: 'all' | 'include' | 'exclude'
  includedCatalog: string[]
  excludedCatalog: string[]
  /** Stored own-tool names that are not in the current list. Kept until someone removes them. */
  staleOwn: string[]
}

export interface CatalogRow {
  id: string
  provider: string
  name?: string
  summary?: string
  kind?: string
  job_reader?: boolean
}

export const CATALOG_ALL = 'catalog:all'
const GRANT = 'catalog:'
const EXCEPT = 'catalog:except:'
const CATALOG_ID = /^[a-z0-9_-]+(\.[a-z0-9_-]+)+$/i
const PROVIDER_GRANT = /^catalog:[a-z0-9_-]+$/

const sorted = (names: Iterable<string>) => [...new Set(names)].sort()
const without = (names: string[], name: string) => names.filter(n => n !== name)

/** A new agent starts with nothing chosen and nothing granted. */
export function unchosenToolAccess(ownNames: string[]): ToolAccessDraft {
  return { ...parseToolAccess([], ownNames), mode: null }
}

/** A stored value as an editable draft. From null the custom half starts with everything on, so
 * switching to it withholds nothing until something is unchecked. */
export function parseToolAccess(access: ToolAccess | undefined, ownNames: string[]): ToolAccessDraft {
  if (access == null) {
    return { mode: 'all', own: Object.fromEntries(ownNames.map(n => [n, true])), catalogMode: 'all', includedCatalog: [], excludedCatalog: [], staleOwn: [] }
  }
  const known = new Set(ownNames), granted = new Set(access)
  const includedCatalog: string[] = [], excludedCatalog: string[] = [], staleOwn: string[] = []
  for (const name of sorted(granted)) {
    if (known.has(name) || name === CATALOG_ALL) continue
    if (name.startsWith(EXCEPT)) excludedCatalog.push(exclusionItem(name))
    else if (name.startsWith(GRANT) || CATALOG_ID.test(name)) includedCatalog.push(name)
    else staleOwn.push(name)
  }
  return {
    mode: 'custom',
    own: Object.fromEntries(ownNames.map(n => [n, granted.has(n)])),
    catalogMode: !granted.has(CATALOG_ALL) ? 'include' : excludedCatalog.length ? 'exclude' : 'all',
    includedCatalog, excludedCatalog, staleOwn,
  }
}

/** Only "All tools" is null: a list that names every current tool stays a list, because null also
 * grants the catalog and every tool added later. */
export function serializeToolAccess(draft: ToolAccessDraft): ToolAccess {
  if (draft.mode === 'all') return null
  if (draft.mode !== 'custom') throw new Error('Tool access has not been chosen')
  const own = Object.keys(draft.own).filter(n => draft.own[n])
  const catalog = draft.catalogMode === 'include' ? draft.includedCatalog
    : draft.catalogMode === 'exclude' ? [CATALOG_ALL, ...draft.excludedCatalog.map(exclusionEntry)]
    : [CATALOG_ALL]
  return sorted([...own, ...draft.staleOwn, ...catalog])
}

export function setOwnTools(draft: ToolAccessDraft, names: string[], on: boolean): ToolAccessDraft {
  return { ...draft, own: { ...draft.own, ...Object.fromEntries(names.map(n => [n, on])) } }
}

export function removeStaleOwn(draft: ToolAccessDraft, name: string): ToolAccessDraft {
  return { ...draft, staleOwn: without(draft.staleOwn, name) }
}

export const providerGrant = (provider: string) => GRANT + provider
export const exclusionEntry = (item: string) => EXCEPT + item.replace(/^catalog:/, '')

function exclusionItem(entry: string): string {
  const target = entry.slice(EXCEPT.length)
  return target.includes('.') ? target : providerGrant(target)
}

export function catalogPicks(draft: ToolAccessDraft): string[] {
  if (draft.catalogMode === 'all') return []
  return draft.catalogMode === 'exclude' ? draft.excludedCatalog : draft.includedCatalog
}

export function addCatalogItem(draft: ToolAccessDraft, item: string): ToolAccessDraft {
  if (item === CATALOG_ALL) return { ...draft, catalogMode: 'all' }
  const key = draft.catalogMode === 'exclude' ? 'excludedCatalog' : 'includedCatalog'
  return { ...draft, [key]: sorted([...draft[key], item]) }
}

export function removeCatalogItem(draft: ToolAccessDraft, item: string): ToolAccessDraft {
  const key = draft.catalogMode === 'exclude' ? 'excludedCatalog' : 'includedCatalog'
  return { ...draft, [key]: without(draft[key], item) }
}

export function typedCatalogItem(text: string, mode: ToolAccessDraft['catalogMode'] = 'include'): string | null {
  let typed = text.trim()
  if (mode === 'exclude' && typed.toLowerCase().startsWith(EXCEPT)) typed = exclusionItem(typed)
  if (/^catalog:/i.test(typed)) {
    const grant = typed.toLowerCase()
    if (mode === 'exclude' && grant === CATALOG_ALL) return null
    return PROVIDER_GRANT.test(grant) ? grant : null
  }
  return CATALOG_ID.test(typed) ? typed : null
}

export const itemProvider = (item: string) => item.startsWith(GRANT) ? item.slice(GRANT.length) : item.split('.')[0]

export interface CatalogGroup {
  provider: string
  /** A provider selection hides its individual tools until removed. */
  whole: boolean
  items: string[]
}

export function groupCatalogItems(items: string[]): CatalogGroup[] {
  const granted = new Set(items)
  return sorted(items.map(itemProvider)).map(provider => {
    const whole = granted.has(providerGrant(provider))
    return { provider, whole, items: whole ? [providerGrant(provider)] : sorted(items.filter(i => itemProvider(i) === provider)) }
  })
}

/** treg's own provider holds the routed tools, which are not one vendor's. */
export const ROUTED_PROVIDER = 'treg'
const POPULAR = [ROUTED_PROVIDER, 'exa', 'firecrawl', 'harvestapi', 'hunter', 'dataforseo']

export function matchProviders(text: string, slugs: string[], name: (slug: string) => string): string[] {
  const q = text.trim().toLowerCase().replace(/^catalog:(except:)?/, '')
  const byName = (a: string, b: string) => name(a).localeCompare(name(b), undefined, { sensitivity: 'base' }) || a.localeCompare(b)
  if (!q) return [
    ...POPULAR.filter(slug => slugs.includes(slug)),
    ...slugs.filter(slug => !POPULAR.includes(slug)).sort(byName),
  ]
  const names = (slug: string) => [slug, name(slug).toLowerCase(), ...(slug === ROUTED_PROVIDER ? ['routed'] : [])]
  const at = (slug: string) => names(slug).some(n => n.startsWith(q)) ? 0 : 1
  return slugs.filter(slug => names(slug).some(n => n.includes(q))).sort((a, b) => at(a) - at(b) || byName(a, b))
}

/** A catalog provider the team holds its own credential for, and the own tools that use it. */
export interface TeamKey { provider: string, tools: string[] }

/** The providers whose direct calls this list refuses: a team's own credential always serves them, and
 * a limited caller reaches that credential only through one of the team's own tools. */
export function withheldTeamKeys(keys: TeamKey[], draft: ToolAccessDraft): string[] {
  return keys.filter(k => !k.tools.some(name => draft.own[name])).map(k => k.provider)
}

export function catalogItemLabel(item: string): string {
  if (item === CATALOG_ALL) return 'All catalog tools'
  return item.startsWith(GRANT) ? 'All ' + item.slice(GRANT.length) + ' tools' : item
}

/** The Members table's Tools button: a few words for the cell, the names in its hover text. */
export function toolAccessSummary(access: ToolAccess | undefined, ownNames: string[]): { label: string, title: string } {
  if (access == null) return { label: 'All', title: 'Every tool, including tools added later' }
  const draft = parseToolAccess(access, ownNames)
  const own = sorted([...ownNames.filter(n => draft.own[n]), ...draft.staleOwn])
  const items = catalogPicks(draft)
  const excluding = draft.catalogMode === 'exclude'
  const catalog = excluding ? 'catalog except ' + items.length : draft.catalogMode === 'all' ? 'all catalog'
    : items.length ? items.length + ' catalog' : ''
  const label = [own.length ? own.length + ' own' : '', catalog].filter(Boolean).join(', ')
  if (!label) return { label: 'None', title: 'No tools' }
  const details = items.length ? listed(items.map(catalogItemLabel)) : 'all tools'
  return {
    label: label[0].toUpperCase() + label.slice(1),
    title: [
      own.length ? 'Your own tools: ' + listed(own) : '',
      catalog ? (excluding ? 'Catalog except: ' : 'Catalog: ') + details : '',
    ].filter(Boolean).join('\n'),
  }
}

function joined(parts: string[]): string {
  const labels = parts.filter(Boolean)
  return labels.length > 1 ? labels.slice(0, -1).join(', ') + ' and ' + labels.at(-1) : labels[0] || ''
}

export function toolAccessFooterSummary(draft: ToolAccessDraft): string {
  const spends = ' Catalog calls spend team balance.'
  if (!draft.mode) return 'Choose which tools this agent can use.'
  if (draft.mode === 'all') return 'Every tool, now and later.' + spends
  const count = (n: number, what: string) => n ? n + ' ' + what + (n === 1 ? '' : 's') : ''
  const own = count(Object.values(draft.own).filter(Boolean).length + draft.staleOwn.length, 'own tool')
  const groups = groupCatalogItems(catalogPicks(draft))
  const providers = groups.filter(g => g.whole).length
  const tools = groups.filter(g => !g.whole).reduce((n, g) => n + g.items.length, 0)
  if (draft.catalogMode === 'include') {
    if (!groups.length) return own ? own + '. Catalog calls are refused.' : 'No tools selected, so every call will be refused.'
    return joined([own, count(providers, 'full provider'), count(tools, 'catalog tool')]) + '.' + spends
  }
  const except = joined([count(providers, 'provider'), count(tools, 'tool')])
  const catalog = except ? 'the whole catalog except ' + except : 'the whole catalog'
  const summary = joined([own, catalog])
  return summary[0].toUpperCase() + summary.slice(1) + '.' + spends
}

function listed(names: string[], most = 10): string {
  return names.length > most ? names.slice(0, most).join(', ') + ' and ' + (names.length - most) + ' more' : names.join(', ')
}

export type CatalogSearchResult = CatalogRow[] | { rows: CatalogRow[], total?: number }

export interface CatalogSearchState {
  phase: 'idle' | 'searching' | 'done' | 'error'
  rows: CatalogRow[]
  total: number
}

/** Search as you type: waits for a pause, aborts the request a newer one replaces, and drops an
 * answer that arrives after it was replaced. */
export function createCatalogSearch(
  search: (q: string, signal: AbortSignal) => Promise<CatalogSearchResult>,
  show: (state: CatalogSearchState) => void,
  waitMs = 350,
) {
  let timer: ReturnType<typeof setTimeout> | undefined
  let running: AbortController | undefined
  const stop = () => { clearTimeout(timer); running?.abort(); running = undefined }
  return {
    stop,
    type(text: string) {
      stop()
      const q = text.trim()
      if (q.length < 2 || /^catalog:/i.test(q)) { show({ phase: 'idle', rows: [], total: 0 }); return }
      show({ phase: 'searching', rows: [], total: 0 })
      timer = setTimeout(async () => {
        const mine = running = new AbortController()
        try {
          const result = await search(q, mine.signal)
          const { rows, total } = Array.isArray(result) ? { rows: result, total: result.length } : result
          if (!mine.signal.aborted) show({ phase: 'done', rows, total: total ?? rows.length })
        } catch {
          if (!mine.signal.aborted) show({ phase: 'error', rows: [], total: 0 })
        }
      }, waitMs)
    },
  }
}
