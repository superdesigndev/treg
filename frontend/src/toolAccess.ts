// `tool_access` on a member, an agent and an invite: null is every tool, now and later; a list is
// exactly what it names. An entry is one of the team's own tools or skills, an exact catalog tool id
// (`exa.web.search`), every tool of one provider (`catalog:exa`) or the whole catalog (`catalog:all`).
export type ToolAccess = string[] | null

export interface ToolAccessDraft {
  /** null: not chosen yet (a new agent). */
  mode: 'all' | 'custom' | null
  own: Record<string, boolean>
  catalogMode: 'none' | 'all' | 'custom'
  catalogItems: string[]
  /** Stored own-tool names that are not in the current list. Kept until someone removes them. */
  staleOwn: string[]
}

export interface CatalogRow {
  id: string
  provider: string
  name?: string
  summary?: string
  kind?: string
}

export const CATALOG_ALL = 'catalog:all'
const GRANT = 'catalog:'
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
    return { mode: 'all', own: Object.fromEntries(ownNames.map(n => [n, true])), catalogMode: 'all', catalogItems: [], staleOwn: [] }
  }
  const known = new Set(ownNames), granted = new Set(access)
  const catalogItems: string[] = [], staleOwn: string[] = []
  for (const name of sorted(granted)) {
    if (known.has(name) || name === CATALOG_ALL) continue
    ;(name.startsWith(GRANT) || CATALOG_ID.test(name) ? catalogItems : staleOwn).push(name)
  }
  return {
    mode: 'custom',
    own: Object.fromEntries(ownNames.map(n => [n, granted.has(n)])),
    catalogMode: granted.has(CATALOG_ALL) ? 'all' : catalogItems.length ? 'custom' : 'none',
    catalogItems, staleOwn,
  }
}

/** Only "All tools" is null: a list that names every current tool stays a list, because null also
 * grants the catalog and every tool added later. */
export function serializeToolAccess(draft: ToolAccessDraft): ToolAccess {
  if (draft.mode === 'all') return null
  if (draft.mode !== 'custom') throw new Error('Tool access has not been chosen')
  const own = Object.keys(draft.own).filter(n => draft.own[n])
  // The whole catalog covers its single entries, but they stay stored: one may be a retired id.
  const catalog = draft.catalogMode === 'none' ? [] : draft.catalogItems
  return sorted([...own, ...draft.staleOwn, ...catalog, ...(draft.catalogMode === 'all' ? [CATALOG_ALL] : [])])
}

export function setOwnTools(draft: ToolAccessDraft, names: string[], on: boolean): ToolAccessDraft {
  return { ...draft, own: { ...draft.own, ...Object.fromEntries(names.map(n => [n, on])) } }
}

export function removeStaleOwn(draft: ToolAccessDraft, name: string): ToolAccessDraft {
  return { ...draft, staleOwn: without(draft.staleOwn, name) }
}

export function addCatalogItem(draft: ToolAccessDraft, item: string): ToolAccessDraft {
  if (item === CATALOG_ALL) return { ...draft, catalogMode: 'all' }
  return { ...draft, catalogMode: 'custom', catalogItems: sorted([...draft.catalogItems, item]) }
}

export function removeCatalogItem(draft: ToolAccessDraft, item: string): ToolAccessDraft {
  return { ...draft, catalogItems: without(draft.catalogItems, item) }
}

/** The switch over the whole catalog. The entries picked before stay in the draft either way. */
export function setWholeCatalog(draft: ToolAccessDraft, on: boolean): ToolAccessDraft {
  return { ...draft, catalogMode: on ? 'all' : draft.catalogItems.length ? 'custom' : 'none' }
}

/** Typed text as a catalog entry (an exact id or a provider grant), or null when it is neither. */
export function typedCatalogItem(text: string): string | null {
  const typed = text.trim()
  if (/^catalog:/i.test(typed)) {
    const grant = typed.toLowerCase()
    return PROVIDER_GRANT.test(grant) ? grant : null
  }
  return CATALOG_ID.test(typed) ? typed : null
}

export const providerGrant = (provider: string) => GRANT + provider

export const itemProvider = (item: string) => item.startsWith(GRANT) ? item.slice(GRANT.length) : item.split('.')[0]

export interface CatalogGroup {
  provider: string
  /** Every tool of the provider is granted, so `items` holds that one grant and not the ids it covers. */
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

/** The providers offered whole for a search text: the best known ones before anything is typed, then
 * the ones it names, a name that starts with it first. */
export function matchProviders(text: string, slugs: string[], name: (slug: string) => string): string[] {
  const q = text.trim().toLowerCase().replace(/^catalog:/, '')
  if (!q) return POPULAR.filter(slug => slugs.includes(slug))
  const names = (slug: string) => [slug, name(slug).toLowerCase(), ...(slug === ROUTED_PROVIDER ? ['routed'] : [])]
  const at = (slug: string) => names(slug).some(n => n.startsWith(q)) ? 0 : 1
  return slugs.filter(slug => names(slug).some(n => n.includes(q))).sort((a, b) => at(a) - at(b) || a.localeCompare(b)).slice(0, 4)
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
  const all = draft.catalogMode === 'all', items = draft.catalogItems
  if (!own.length && !all && !items.length) return { label: 'None', title: 'No tools' }
  const catalog = all ? 'all catalog' : items.length ? items.length + ' catalog' : ''
  const label = [own.length ? own.length + ' own' : '', catalog].filter(Boolean).join(', ')
  return {
    label: label[0].toUpperCase() + label.slice(1),
    title: [
      own.length ? 'Your own tools: ' + listed(own) : '',
      all ? 'Catalog: all tools' : items.length ? 'Catalog: ' + listed(items.map(catalogItemLabel)) : '',
    ].filter(Boolean).join('\n'),
  }
}

/** What the draft allows, as the sentence beside the dialog's buttons. */
export function toolAccessFooterSummary(draft: ToolAccessDraft): string {
  const spends = ' Catalog calls spend team balance.'
  if (!draft.mode) return 'Choose which tools this agent can use.'
  if (draft.mode === 'all') return 'Every tool, now and later.' + spends
  const count = (n: number, what: string) => n ? n + ' ' + what + (n === 1 ? '' : 's') : ''
  const groups = draft.catalogMode === 'custom' ? groupCatalogItems(draft.catalogItems) : []
  const whole = draft.catalogMode === 'all'
  const parts = [
    count(Object.values(draft.own).filter(Boolean).length + draft.staleOwn.length, 'own tool'),
    whole ? 'the whole catalog' : '',
    count(groups.filter(g => g.whole).length, 'full provider'),
    count(groups.filter(g => !g.whole).reduce((n, g) => n + g.items.length, 0), 'catalog tool'),
  ].filter(Boolean)
  if (!parts.length) return 'No tools selected, so every call will be refused.'
  const last = parts.pop()!
  const text = parts.length ? parts.join(', ') + ' and ' + last : last
  return text[0].toUpperCase() + text.slice(1) + '.' + (whole || groups.length ? spends : '')
}

function listed(names: string[], most = 10): string {
  return names.length > most ? names.slice(0, most).join(', ') + ' and ' + (names.length - most) + ' more' : names.join(', ')
}

export interface CatalogSearchState {
  phase: 'idle' | 'searching' | 'done' | 'error'
  rows: CatalogRow[]
}

/** Search as you type: waits for a pause, aborts the request a newer one replaces, and drops an
 * answer that arrives after it was replaced. */
export function createCatalogSearch(
  search: (q: string, signal: AbortSignal) => Promise<CatalogRow[]>,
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
      if (q.length < 2 || /^catalog:/i.test(q)) { show({ phase: 'idle', rows: [] }); return }
      show({ phase: 'searching', rows: [] })
      timer = setTimeout(async () => {
        const mine = running = new AbortController()
        try {
          const rows = await search(q, mine.signal)
          if (!mine.signal.aborted) show({ phase: 'done', rows })
        } catch {
          if (!mine.signal.aborted) show({ phase: 'error', rows: [] })
        }
      }, waitMs)
    },
  }
}
