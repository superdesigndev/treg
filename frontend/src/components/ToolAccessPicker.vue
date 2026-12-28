<script lang="ts">
let uid = 0
</script>

<script setup lang="ts">
// Which tools a member, an agent or an invite may use: everything, or a list of the team's own
// tools and catalog tools. The draft's shape and rules live in toolAccess.ts.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  addCatalogItem, catalogItemLabel, createCatalogSearch, providerGrant, removeCatalogItem, removeStaleOwn,
  serializeToolAccess, setOwnTools, typedCatalogItem,
  type CatalogRow, type CatalogSearchState, type ToolAccessDraft,
} from '../toolAccess'

const props = defineProps<{
  ownNames: string[]
  search: (q: string, signal: AbortSignal) => Promise<CatalogRow[]>
  requireChoice?: boolean
}>()
const draft = defineModel<ToolAccessDraft>({ required: true })

const id = 'tool-access-' + (++uid)
const q = ref('')
const hint = ref('')
const found = ref<CatalogSearchState>({ phase: 'idle', rows: [] })
const finder = createCatalogSearch((text, signal) => props.search(text, signal), state => { found.value = state })

// A provider's first result also offers the whole provider.
const leads = computed(() => {
  const seen = new Set<string>()
  return new Set(found.value.rows.filter(r => !seen.has(r.provider) && seen.add(r.provider)).map(r => r.id))
})
const nothing = computed(() => draft.value.mode === 'custom' && !serializeToolAccess(draft.value)!.length)
const picking = computed(() => draft.value.mode === 'custom' && draft.value.catalogMode === 'custom')

function clearSearch() {
  finder.stop()
  q.value = ''
  hint.value = ''
  found.value = { phase: 'idle', rows: [] }
}
function type(text: string) {
  q.value = text
  hint.value = ''
  finder.type(text)
}
function has(item: string) { return draft.value.catalogItems.includes(item) }
function add(item: string) { draft.value = addCatalogItem(draft.value, item) }
function addTyped(event: KeyboardEvent) {
  if (event.isComposing || !q.value.trim()) return
  const item = typedCatalogItem(q.value)
  if (!item) { hint.value = 'Pick a result, or enter a full tool id or catalog:<provider>.'; return }
  add(item)
  clearSearch()
}
watch(picking, on => { if (!on) clearSearch() })
onBeforeUnmount(finder.stop)
</script>

<template>
<div class="ta">
  <div class="ta-row" role="radiogroup" aria-label="Tool access">
    <label class="tgl"><input type="radio" :name="id+'-mode'" :checked="draft.mode==='all'" @change="draft={...draft, mode:'all'}"/><span>All tools</span><span class="muted">(including tools added later)</span></label>
    <label class="tgl"><input type="radio" :name="id+'-mode'" :checked="draft.mode==='custom'" @change="draft={...draft, mode:'custom'}"/><span>Only these</span></label>
    <span v-if="requireChoice && !draft.mode" class="ta-need">Choose access before creating.</span>
  </div>

  <div v-if="draft.mode==='custom'" class="ta-body">
    <div class="ta-row">
      <b>Your own tools</b>
      <template v-if="ownNames.length">
        <button type="button" class="btn sm" @click="draft=setOwnTools(draft, ownNames, true)">Check all</button>
        <button type="button" class="btn sm" @click="draft=setOwnTools(draft, ownNames, false)">Uncheck all</button>
      </template>
      <span v-else class="muted">None registered yet.</span>
    </div>
    <div v-if="ownNames.length" class="ta-grid">
      <label v-for="n in ownNames" :key="n" class="tgl"><input type="checkbox" :checked="!!draft.own[n]" @change="draft=setOwnTools(draft, [n], !draft.own[n])"/><span>{{n}}</span></label>
    </div>
    <div v-if="draft.staleOwn.length" class="ta-row">
      <span class="muted">Also granted, but not in your current list:</span>
      <span v-for="n in draft.staleOwn" :key="n" class="chip ta-chip">{{n}}<button type="button" :aria-label="'Remove '+n" @click="draft=removeStaleOwn(draft, n)">×</button></span>
    </div>

    <div class="ta-row ta-catalog" role="radiogroup" aria-label="Catalog access">
      <b>Catalog</b>
      <label class="tgl"><input type="radio" :name="id+'-catalog'" :checked="draft.catalogMode==='none'" @change="draft={...draft, catalogMode:'none'}"/><span>None</span></label>
      <label class="tgl"><input type="radio" :name="id+'-catalog'" :checked="draft.catalogMode==='all'" @change="draft={...draft, catalogMode:'all'}"/><span>All catalog</span></label>
      <label class="tgl"><input type="radio" :name="id+'-catalog'" :checked="draft.catalogMode==='custom'" @change="draft={...draft, catalogMode:'custom'}"/><span>Only these</span></label>
    </div>
    <template v-if="picking">
      <div v-if="draft.catalogItems.length" class="ta-row">
        <span v-for="item in draft.catalogItems" :key="item" class="chip ta-chip" :class="{mono:catalogItemLabel(item)===item}" :title="item">{{catalogItemLabel(item)}}<button type="button" :aria-label="'Remove '+catalogItemLabel(item)" @click="draft=removeCatalogItem(draft, item)">×</button></span>
      </div>
      <div class="field ta-search">
        <input :value="q" aria-label="Search the catalog" placeholder="Search the catalog, or enter a tool id" autocomplete="off" spellcheck="false"
               @input="type(($event.target as HTMLInputElement).value)" @keydown.enter.prevent="addTyped" @keydown.esc="clearSearch"/>
      </div>
      <p v-if="hint" class="ta-need" role="status">{{hint}}</p>
      <p v-if="found.phase==='searching'" class="muted" role="status">Searching…</p>
      <p v-else-if="found.phase==='error'" class="ta-need" role="status">The search did not go through. Try again.</p>
      <p v-else-if="found.phase==='done' && !found.rows.length" class="muted" role="status">No catalog tool matches “{{q.trim()}}”.</p>
      <ul v-else-if="found.rows.length" class="ta-found" aria-label="Catalog search results">
        <li v-for="r in found.rows" :key="r.id">
          <span><span class="mono">{{r.id}}</span><span v-if="r.name || r.summary" class="muted ta-what">{{r.name || r.summary}}</span></span>
          <span class="ta-adds">
            <button v-if="leads.has(r.id)" type="button" class="btn sm" :disabled="has(providerGrant(r.provider))" @click="add(providerGrant(r.provider))">{{has(providerGrant(r.provider))?'Added':'Add'}} all {{r.provider}} tools</button>
            <button type="button" class="btn sm" :disabled="has(r.id) || has(providerGrant(r.provider))" :aria-label="'Add '+r.id" @click="add(r.id)">{{has(r.id)?'Added':has(providerGrant(r.provider))?'Included':'Add'}}</button>
          </span>
        </li>
      </ul>
    </template>
    <p v-if="draft.catalogMode!=='none'" class="muted">Catalog tools never use an account your team connected.</p>
    <p v-if="nothing" class="ta-need" role="status">Nothing is selected, so no tool can be used.</p>
  </div>
</div>
</template>

<style scoped>
.ta{max-width:640px;font-size:12px}
.ta-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px 16px}
.ta-body{display:grid;gap:8px;margin-top:8px}
.ta-body p{margin:0;font-size:12px}
.ta-catalog{margin-top:6px}
.ta-need{color:var(--accent)}
.ta-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px 16px;max-height:220px;overflow:auto}
.ta-grid .tgl{min-width:0}
.ta-grid .tgl span{overflow-wrap:anywhere}
.ta-chip{display:inline-flex;align-items:center;gap:4px;max-width:100%;overflow-wrap:anywhere}
.ta-chip.mono{font-family:var(--mono)}
.ta-chip button{padding:0 2px;border:0;background:none;color:inherit;font-size:13px;line-height:1}
.ta-chip button:hover,.ta-chip button:focus-visible{color:var(--ink)}
.ta-search{margin:0}
.ta-search input{width:100%}
.ta-found{margin:0;padding:0;list-style:none;border:1px solid var(--line);border-radius:var(--rb);max-height:260px;overflow:auto}
.ta-found li{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 12px;padding:6px 10px}
.ta-found li + li{border-top:1px solid var(--line)}
.ta-found li > span:first-child{flex:1 1 220px;min-width:0;overflow-wrap:anywhere}
.ta-adds{display:flex;flex-wrap:wrap;gap:6px;margin-left:auto}
.ta-what{overflow:hidden;display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical}
</style>
