<script lang="ts">
let uid = 0
</script>

<script setup lang="ts">
// Which tools a member, an agent or an invite may use: everything, or a list of the team's own
// tools and catalog tools. The draft's shape and rules live in toolAccess.ts.
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import AccessChecklist from './AccessChecklist.vue'
import ProviderLogo from './ProviderLogo.vue'
import {
  addCatalogItem, catalogPicks, createCatalogSearch, exclusionEntry, groupCatalogItems, matchProviders, providerGrant,
  removeCatalogItem, removeStaleOwn, ROUTED_PROVIDER, setOwnTools, typedCatalogItem,
  type CatalogRow, type CatalogSearchResult, type CatalogSearchState, type ToolAccessDraft,
} from '../toolAccess'

const props = withDefaults(defineProps<{
  ownNames: string[]
  search: (q: string, signal: AbortSignal) => Promise<CatalogSearchResult>
  requireChoice?: boolean
  /** How many tools each catalog provider has; empty until the catalog has loaded. */
  providerCounts?: Record<string, number>
  providersLoading?: boolean
  providersError?: boolean
  ownToolProviders?: string[]
  totalEndpoints?: number
  providerName?: (slug: string) => string
  /** Providers whose direct calls this draft refuses (withheldTeamKeys). */
  withheldTeamKeys?: string[]
}>(), {
  providerCounts: () => ({}), totalEndpoints: 0, providerName: (slug: string) => slug,
  withheldTeamKeys: () => [], ownToolProviders: () => [],
})
const draft = defineModel<ToolAccessDraft>({ required: true })

const id = 'tool-access-' + (++uid)
const finding = ref(false)
const expanded = ref(false)
const q = ref('')
const hint = ref('')
const found = ref<CatalogSearchState>({ phase: 'idle', rows: [], total: 0 })
const input = ref<HTMLInputElement | null>(null)
const panel = ref<HTMLElement | null>(null)
const results = ref<HTMLElement | null>(null)
const opener = ref<HTMLElement | null>(null)
const finder = createCatalogSearch((text, signal) => props.search(text, signal), state => { found.value = state })

const own = computed(() => props.ownNames.map(n => ({ key: n, label: n, on: !!draft.value.own[n] })))
const whole = computed(() => draft.value.catalogMode === 'all')
const excluding = computed(() => draft.value.catalogMode === 'exclude')
const picks = computed(() => catalogPicks(draft.value))
const groups = computed(() => groupCatalogItems(picks.value))
const withheld = computed(() => new Set(props.withheldTeamKeys))
const otherWithheld = computed(() => props.withheldTeamKeys.filter(p => !groups.value.some(g => g.provider === p)))
const searching = computed(() => !!q.value.trim())
const allProviderSlugs = computed(() => Object.keys(props.providerCounts))
const providers = computed(() => matchProviders(q.value, allProviderSlugs.value, props.providerName))
const visibleProviders = computed(() => searching.value && !expanded.value && providers.value.length > 5 ? providers.value.slice(0, 4) : providers.value)
const limited = computed(() => visibleProviders.value.length < providers.value.length)
const providerHeading = computed(() => {
  if (!searching.value) return 'All ' + number(allProviderSlugs.value.length) + ' providers, popular first'
  return limited.value ? 'Providers (4 of ' + number(providers.value.length) + ')' : 'Providers'
})
const toolHeading = computed(() => {
  const { rows, total } = found.value
  return total > rows.length ? 'Tools (top ' + rows.length + ' of ' + number(total) + ')' : 'Tools'
})
const settling = computed(() => found.value.phase === 'searching')
const noMatch = computed(() => !props.providersLoading && !props.providersError && !providers.value.length &&
  (found.value.phase === 'done' && !found.value.rows.length || found.value.phase === 'idle' && searching.value))

const number = (n: number) => n.toLocaleString('en-US')
const tools = (n: number) => number(n) + (n === 1 ? ' tool' : ' tools')
const label = (slug: string) => slug === ROUTED_PROVIDER ? 'Routed tools' : props.providerName(slug)
const allOf = (slug: string) => 'All ' + (slug === ROUTED_PROVIDER ? 'routed' : props.providerName(slug)) + ' tools'
const everyTool = (slug: string) => (props.providerCounts[slug] ? 'All ' + tools(props.providerCounts[slug]) : allOf(slug)) + ', including ones added later'
const wholeNote = computed(() => (props.totalEndpoints ? tools(props.totalEndpoints) : 'Every catalog tool') + ', including ones added later')
const countNote = (slug: string) => tools(props.providerCounts[slug]) + (slug === ROUTED_PROVIDER ? ' that pick a provider for each call' : '')
const refused = (slug: string) => `Direct calls are refused because your team connected its own ${props.providerName(slug)} key.`

const modes = [
  { mode: 'all', label: 'Whole catalog' },
  { mode: 'include', label: 'Only selected' },
  { mode: 'exclude', label: 'All except selected' },
] as const
const action = computed(() => excluding.value ? 'Exclude' : 'Allow')
const picked = computed(() => excluding.value ? 'Excluded' : 'Allowed')
const has = (item: string) => picks.value.includes(item)
const stateOf = (r: CatalogRow) => excluding.value && r.job_reader ? 'Job reader'
  : has(providerGrant(r.provider)) ? (excluding.value ? 'Excluded' : 'Included')
  : has(r.id) ? picked.value : action.value

const isTouch = () => !!window.matchMedia?.('(pointer: coarse)').matches

function type(text: string) {
  q.value = text
  expanded.value = false
  if (results.value) results.value.scrollTop = 0
  hint.value = ''
  finder.type(text)
}

function focusSearch() {
  if (!isTouch()) nextTick(() => input.value?.focus({ preventScroll: true }))
}

function openFind({ focus = true, scroll = true } = {}) {
  finding.value = true
  nextTick(() => {
    if (scroll) panel.value?.scrollIntoView({ block: 'nearest' })
    if (focus && !isTouch()) input.value?.focus({ preventScroll: true })
  })
}

function chooseTools() {
  draft.value = { ...draft.value, mode: 'custom' }
  if (!whole.value && !picks.value.length) openFind({ focus: false, scroll: false })
}

function chooseCatalog(mode: ToolAccessDraft['catalogMode'], event: MouseEvent) {
  if (mode === draft.value.catalogMode) return
  const next = { ...draft.value, catalogMode: mode }
  draft.value = next
  if (mode !== 'all' && !catalogPicks(next).length) openFind({ focus: event.detail > 0, scroll: true })
  else finding.value = false
}

function showAllProviders() {
  expanded.value = true
  nextTick(() => {
    const rows = results.value?.querySelectorAll<HTMLButtonElement>('.ta-opt[data-provider]')
    rows?.[4]?.focus({ preventScroll: true })
  })
}

/** Closes the find panel and says whether it was open, so Escape in a dialog can close it first. */
function closeFind(): boolean {
  if (!finding.value) return false
  finding.value = false
  nextTick(() => opener.value?.focus({ preventScroll: true }))
  return true
}
function add(item: string) {
  draft.value = addCatalogItem(draft.value, item)
  focusSearch()
}
function remove(item: string) {
  draft.value = removeCatalogItem(draft.value, item)
  if (finding.value) focusSearch()
  else nextTick(() => opener.value?.focus({ preventScroll: true }))
}
function addTyped(event: KeyboardEvent) {
  if (event.isComposing || !q.value.trim()) return
  const item = typedCatalogItem(q.value, draft.value.catalogMode)
  if (!item) { hint.value = 'Pick a result, or enter a full tool id or catalog:<provider>.'; return }
  add(item)
  type('')
}
watch(finding, on => { if (!on) type('') })
watch(() => draft.value.mode === 'custom' && !whole.value, picking => { if (!picking) finding.value = false })
onBeforeUnmount(finder.stop)
defineExpose({ closeFind })
</script>

<template>
<div class="ta">
  <div class="ta-modes" role="radiogroup" aria-label="Tool access" :aria-required="requireChoice || undefined">
    <label class="ta-mode"><input type="radio" :name="id" :checked="draft.mode==='all'" @change="draft={...draft, mode:'all'}"/><span><b>All tools</b><span>Your own tools and the catalog, including ones added later</span></span></label>
    <label class="ta-mode"><input type="radio" :name="id" :checked="draft.mode==='custom'" @change="chooseTools"/><span><b>Choose tools</b><span>Pick from your own tools and the catalog</span></span></label>
  </div>

  <template v-if="draft.mode==='custom'">
    <AccessChecklist title="Your own tools" :items="own" empty="No own tools registered yet." @set="(names, on) => draft=setOwnTools(draft, names.map(String), on)">
      <template v-if="draft.staleOwn.length" #default>
        <div class="ta-stale" :class="{ first: !own.length }">
          <p>Also allowed, but not in your current list</p>
          <div v-for="n in draft.staleOwn" :key="n" class="ta-it"><span>{{n}}</span><button type="button" class="ta-rm" :aria-label="'Remove '+n" @click="draft=removeStaleOwn(draft, n)">×</button></div>
        </div>
      </template>
    </AccessChecklist>

    <section class="ta-sec">
      <div class="ta-sh">
        <h3>Catalog</h3>
        <button v-if="!whole && !finding" ref="opener" type="button" class="ta-link" @click="openFind()">{{excluding ? 'Exclude tools' : 'Add tools'}}</button>
      </div>
      <div class="ta-box">
        <div class="ta-modes ta-catalog" role="radiogroup" aria-label="Catalog access">
          <label v-for="option in modes" :key="option.mode" class="ta-mode">
            <input type="radio" :name="id+'-catalog'" :checked="draft.catalogMode===option.mode"
                   :aria-labelledby="id+'-'+option.mode"
                   @click="chooseCatalog(option.mode, $event)"/>
            <b :id="id+'-'+option.mode">{{option.label}}</b>
          </label>
        </div>
        <div v-if="whole" class="ta-empty">{{wholeNote}}</div>

        <div v-if="finding" ref="panel" class="ta-find">
          <div class="ta-q">
            <input ref="input" class="ta-in" type="text" :value="q" aria-label="Search the catalog" placeholder="Search providers or tools" autocomplete="off" spellcheck="false"
                   @input="type(($event.target as HTMLInputElement).value)" @keydown.enter.prevent="addTyped"/>
            <button type="button" class="ta-link" @click="closeFind">Done</button>
          </div>
          <p v-if="hint" class="ta-hint" role="status">{{hint}}</p>
          <div ref="results" class="ta-res" :class="{ settling }">
            <p v-if="providersLoading" class="ta-gh" role="status">Loading providers…</p>
            <p v-else-if="providersError" class="ta-gh" role="status">Couldn’t load providers. Reload to try again.</p>
            <template v-else-if="providers.length">
              <div class="ta-gh ta-heading">{{providerHeading}}</div>
              <button v-for="p in visibleProviders" :key="p" data-provider type="button" class="ta-opt" :disabled="has(providerGrant(p))" @click="add(providerGrant(p))">
                <ProviderLogo :service="p" initial /><span class="ta-t"><span>{{allOf(p)}}</span><small>{{countNote(p)}}</small></span><span class="ta-a">{{has(providerGrant(p)) ? picked : action}}</span>
              </button>
              <button v-if="limited" class="ta-link ta-more" type="button" @click="showAllProviders">Show all {{number(providers.length)}} providers</button>
            </template>
            <template v-if="found.rows.length">
              <div class="ta-gh ta-heading">{{toolHeading}}</div>
              <button v-for="r in found.rows" :key="r.id" type="button" class="ta-opt" :disabled="stateOf(r)!==action"
                      :title="excluding && r.job_reader ? 'Checks jobs other tools start. Exclude the starter instead.' : undefined" @click="add(r.id)">
                <ProviderLogo :service="r.provider" initial /><span class="ta-t"><span class="mono">{{r.id}}</span>
                  <small v-if="excluding && r.job_reader">Checks jobs other tools start — exclude the starter instead</small>
                  <small v-else-if="r.name || r.summary">{{r.name || r.summary}}</small>
                </span><span class="ta-a">{{stateOf(r)}}</span>
              </button>
            </template>
            <p v-if="settling" class="ta-gh" role="status">Searching tools…</p>
            <p v-else-if="found.phase==='error'" class="ta-gh" role="status">The tool search did not go through. Try again.</p>
            <p v-else-if="noMatch" class="ta-gh" role="status">Nothing matches “{{q.trim()}}”.</p>
          </div>
        </div>

        <div v-if="excluding && groups.length" class="ta-sub">Excluded</div>
        <div v-for="g in groups" :key="g.provider" class="ta-prov">
          <ProviderLogo :service="g.provider" initial />
          <div class="ta-m">
            <b>{{label(g.provider)}}</b>
            <div v-for="item in g.items" :key="item" class="ta-it">
              <span v-if="g.whole" :title="excluding ? exclusionEntry(item) : item">{{everyTool(g.provider)}}</span><span v-else class="mono">{{item}}</span>
              <button type="button" class="ta-rm" :aria-label="'Remove '+(g.whole ? allOf(g.provider) : item)" @click="remove(item)">×</button>
            </div>
            <p v-if="withheld.has(g.provider) && !(excluding && g.whole)" class="ta-warn">{{refused(g.provider)}}</p>
            <p v-else-if="excluding && ownToolProviders.includes(g.provider)" class="ta-warn">Your selected own tools still work with your team’s key.</p>
          </div>
        </div>
        <div v-if="!whole && !groups.length" class="ta-empty">{{excluding ? 'No excluded catalog tools yet.' : 'No catalog tools selected.'}}</div>
        <template v-if="whole || excluding">
          <div v-for="p in otherWithheld" :key="p" class="ta-prov">
            <ProviderLogo :service="p" initial /><div class="ta-m"><b>{{label(p)}}</b><p class="ta-warn">{{refused(p)}}</p></div>
          </div>
        </template>
      </div>
    </section>
  </template>
</div>
</template>

<style>
/* Shared by the picker, AccessChecklist and the dialogs around them (AccessDialog). */
.ta-modes{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.ta-mode{display:flex;gap:10px;padding:12px 14px;border:1px solid var(--line2);border-radius:12px;cursor:pointer;transition:background-color .18s var(--ease)}
.ta-catalog{grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;padding:6px}
.ta-catalog .ta-mode{align-items:center;gap:8px;padding:9px 10px;border-color:transparent;border-radius:8px}
.ta-catalog .ta-mode input{margin:0}
.ta-mode:hover{background:var(--hover)}
.ta-modes .ta-mode:has(:checked){border-color:var(--ink);box-shadow:inset 0 0 0 1px var(--ink)}
.ta-modes.ta-catalog .ta-mode:has(:checked){border-color:var(--line2);background:var(--panel2);box-shadow:none}
.ta-mode:has(:focus-visible){outline:2px solid var(--ink);outline-offset:2px}
.ta-mode input:focus-visible{outline:none}
.ta-mode input{margin:3px 0 0}
.ta-mode b{display:block;font-weight:600}
.ta-mode span span{display:block;color:var(--muted);font-size:12.5px}
.ta-modes input,.ta-own input{width:15px;height:15px;flex:none}
.ta-sec{margin-top:24px}
.ta-sh{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:8px}
.ta-sh h3{margin:0;font-size:13.5px;font-weight:600;letter-spacing:0}
.ta-sh div{display:flex;gap:14px}
.ta-link{flex:none;padding:4px 0;border:0;background:none;color:var(--muted);font-family:var(--sans);font-size:13px}
.ta-link:hover{color:var(--ink);text-decoration:underline;text-underline-offset:3px}
.ta-link:disabled{opacity:.45;text-decoration:none;color:var(--muted);cursor:default}
.ta-box{border:1px solid var(--line2);border-radius:12px;overflow:hidden}
.ta-own{display:grid;grid-template-columns:1fr 1fr;padding:6px}
.ta-own label{display:flex;align-items:center;gap:9px;min-width:0;padding:7px 9px;border-radius:8px;cursor:pointer}
.ta-own label:hover{background:var(--hover)}
.ta-own label span{min-width:0;overflow-wrap:anywhere}
.ta-own input{margin:0}
.ta-none{margin:0;padding:14px;border:1px solid var(--line2);border-radius:12px;color:var(--muted)}
.ta-note{margin:8px 0 0;color:var(--muted);font-size:12.5px}
.ta-stale{padding:10px 14px;border-top:1px solid var(--line)}
.ta-stale.first{border-top:0}
.ta-stale p{margin:0 0 2px;color:var(--muted);font-size:12.5px}
.ta-whole{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:12px 14px;cursor:pointer}
.ta-whole b{display:block;font-weight:500}
.ta-whole small{display:block;color:var(--muted);font-size:12.5px}
.ta-sw{appearance:none;position:relative;flex:none;width:34px;height:20px;margin:0;border-radius:20px;background:var(--line2);cursor:pointer;transition:background-color .12s}
.ta-sw::after{content:"";position:absolute;left:2px;top:2px;width:16px;height:16px;border-radius:50%;background:#fff;box-shadow:0 1px 2px #0004;transition:left .12s}
.ta-sw:checked{background:var(--green)}
.ta-sw:checked::after{left:16px}
.ta-sw:disabled{opacity:.5;cursor:not-allowed}
.ta-sub{padding:8px 14px 4px;border-top:1px solid var(--line);color:var(--muted);font-size:12px;font-weight:500}
.ta-sub+.ta-prov{border-top:0;padding-top:4px}
.ta-prov{display:flex;align-items:flex-start;gap:11px;padding:10px 14px;border-top:1px solid var(--line)}
.ta-prov .ta-m{flex:1;min-width:0}
.ta-prov b{font-weight:500}
.ta-it{display:flex;align-items:center;gap:6px;min-height:26px}
.ta-it>span{min-width:0;overflow-wrap:anywhere}
.ta-it .mono,.ta-opt .mono{font-size:12.5px}
.ta-rm{flex:none;width:26px;height:26px;margin-left:auto;padding:0;border:0;border-radius:7px;background:none;color:var(--muted);font-size:15px;line-height:1}
.ta-rm:hover{background:var(--hover);color:var(--ink)}
.ta-warn{margin:3px 0 0;color:var(--amber);font-size:12.5px}
.ta-empty{padding:14px;border-top:1px solid var(--line);color:var(--muted)}
.ta-find{padding:10px;border-top:1px solid var(--line);background:var(--panel2)}
.ta-q{display:flex;gap:10px}
.ta-in{flex:1;min-width:0;height:36px;padding:0 11px;border:1px solid var(--line2);border-radius:var(--rb);background-color:var(--surface);color:var(--ink);font-family:var(--sans);font-size:13.5px}
.ta-in::placeholder{color:var(--muted2)}
.ta-hint{margin:6px 6px 0;color:var(--amber);font-size:12.5px}
.ta-res{scroll-padding-top:32px;max-height:264px;margin-top:8px;overflow:auto}
.ta-res.settling{min-height:264px}  /* the rows below hold still while results are replaced */
.ta-gh{overflow-wrap:anywhere;margin:0;padding:8px 6px 3px;color:var(--muted);font-size:12px}
.ta-heading{position:sticky;top:0;z-index:1;padding-block:6px;background:var(--panel2);font-weight:500}
.ta-more{width:100%;padding:9px 6px;text-align:left}
.ta-opt{display:flex;align-items:center;gap:10px;width:100%;padding:7px 6px;border:0;border-radius:8px;background:none;color:var(--ink);font-family:var(--sans);text-align:left}
.ta-opt:hover:not(:disabled){background:var(--hover)}
.ta-opt:disabled{cursor:default}
.ta-opt:disabled .ta-a{color:var(--muted)}
.ta-opt:focus-visible{box-shadow:inset 0 0 0 2px var(--ink)}
.ta-t{flex:1;min-width:0;overflow-wrap:anywhere}
.ta-t small{display:block;overflow:hidden;color:var(--muted);font-size:12px;text-overflow:ellipsis;white-space:nowrap}
.ta-a{flex:none;font-size:12.5px}
.pl-letter{color:#444;font:600 11px/1 var(--sans)}
@media (max-width:600px){
  .ta-modes{grid-template-columns:1fr}
  .ta-in{font-size:16px}  /* iOS zooms the page into a smaller field */
}
@media (prefers-reduced-motion:reduce){.ta-mode,.ta-sw,.ta-sw::after{transition:none}}
</style>
