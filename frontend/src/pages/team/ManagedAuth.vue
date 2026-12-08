<script>
import { useDashboard } from '../../state/context'
import ProviderLogo from '../../components/ProviderLogo.vue'
import FilterBox from '../../components/FilterBox.vue'
import SelectMenu from '../../components/ui/SelectMenu.vue'
import { END_USERS_PAGE } from '../../state/endUsers.js'
import EndUserLimits from './EndUserLimits.vue'
import ManagedAuthSettings from './ManagedAuthSettings.vue'

const STATUS_OPTIONS = [
  { value: '', label: 'Any status' },
  { value: 'attention', label: 'Needs attention', hint: 'broken, or expiring within 7 days' },
]

// Managed Auth: the team's end users and the accounts each connected through treg's apps. The team's
// backend makes their connect links and calls as them with X-Treg-End-User; here an admin sets the
// rules, and a person finds an end user, sees what they connected and removes them.
export default {
  components: { ProviderLogo, FilterBox, SelectMenu, EndUserLimits, ManagedAuthSettings },
  data: () => ({ statusOptions: STATUS_OPTIONS, maPane: 'settings' }),
  setup: useDashboard,
  computed: {
    // Platforms an end user can connect: the OAuth providers treg holds its own app for.
    platformOptions() {
      const platforms = (this.providers || []).filter(p => p.auth_kind === 'oauth' && p.configured !== false)
        .map(p => ({ value: p.service, label: p.display_name }))
        .sort((a, b) => a.label.localeCompare(b.label))
      return [{ value: '', label: 'All platforms' }, ...platforms]
    },
    status: {
      get() { return this.endUsers.attention ? 'attention' : '' },
      set(v) { this.endUsers.attention = v === 'attention' },
    },
    // The admins' rules sit on their own pane; everyone else has the list alone.
    maAdmin() { return this.canAdmin && this.endUsersOn },
    range() {
      const first = this.endUsers.page * END_USERS_PAGE + 1
      return `${first}–${first + this.endUsers.list.length - 1} of ${this.endUsers.total}`
    },
    // What the dialog names: who, and the accounts that go (one platform's, or all of them).
    asked() {
      const c = this.endUsers.confirm
      if (!c) return null
      const known = this.endUsers.open[c.user.end_user] || []
      return {
        who: c.user.label || c.user.end_user, id: c.user.end_user, one: !!c.provider,
        accounts: (c.provider ? [c.provider] : c.user.providers).map(provider => ({
          provider, names: known.filter(k => k.provider === provider && k.account).map(k => k.account).join(', '),
        })),
      }
    },
    filtered() { return !!(this.endUsers.q.trim() || this.endUsers.provider || this.endUsers.attention) },
  },
  unmounted() { this.endUsers.confirm = null },
  mounted() { this.loadEndUsers(); if (!this.providers.length) this.loadConnections() },
  watch: {
    'endUsers.q'() { this.filterEndUsers() },
    'endUsers.provider'() { this.loadEndUsers() },
    'endUsers.attention'() { this.loadEndUsers() },
  },
  methods: {
    when(iso) { return iso ? new Date(iso + (iso.endsWith('Z') ? '' : 'Z')).toLocaleDateString() : '-' },
    async turnPage(page) {
      await this.loadEndUsers(page)
      this.$refs.list?.scrollIntoView({ block: 'start' })
    },
    clearFilters() { Object.assign(this.endUsers, { q: '', provider: '', attention: false }) },
  },
}
</script>

<template>
<section class="ma" aria-labelledby="ma-title">
  <header class="ma-head">
    <div>
      <div class="lbl">Your product</div>
      <h2 id="ma-title">Managed Auth</h2>
      <p>Your end users connect their own accounts, and your agent acts for one of them with the
        <span class="mono">X-Treg-End-User</span> header. Their accounts never serve your team's own calls.</p>
    </div>
    <div v-if="maAdmin" class="seg" role="radiogroup" aria-label="Managed Auth">
      <button role="radio" :aria-checked="maPane==='settings'" :class="{on:maPane==='settings'}" @click="maPane='settings'">Settings</button>
      <button role="radio" :aria-checked="maPane==='users'" :class="{on:maPane==='users'}" @click="maPane='users'">End users</button>
    </div>
  </header>

  <ManagedAuthSettings v-if="maAdmin && maPane==='settings'" />

  <template v-else>
    <div v-if="endUsers.err" class="banner cn-banner"><span>{{endUsers.err}}</span><button class="btn sm ico" @click="endUsers.err=''" aria-label="Dismiss">✕</button></div>

    <div class="eu-filters">
      <FilterBox v-model="endUsers.q" label="Search end users" placeholder="Search by your user id or name" />
      <SelectMenu v-model="endUsers.provider" icon="plug" label="Platform" :options="platformOptions" />
      <SelectMenu v-model="status" label="Status" :options="statusOptions" />
    </div>

    <div v-if="endUsers.loaded" ref="list" class="ma-panel eu-list">
      <p v-if="!endUsers.list.length && !filtered && !endUsersOn" class="eu-empty">
        Managed Auth is not turned on for this team. Ask treg (dev@treg.to) to turn it on.
      </p>
      <p v-else-if="!endUsers.list.length && !filtered" class="eu-empty">
        <b>No end users yet.</b> Your backend makes a connect link with
        <span class="mono">POST /end-users/&lt;your-user-id&gt;/connect</span> and sends it to the user.
      </p>
      <p v-else-if="!endUsers.list.length" class="eu-empty">
        No end user matches. <a href="#" @click.prevent="clearFilters">Clear the filters</a>
      </p>

      <div v-for="e in endUsers.list" :key="e.end_user" class="eu-row">
        <div class="eu-head">
          <button class="eu-toggle" @click="toggleEndUser(e.end_user)" :aria-expanded="!!endUsers.open[e.end_user]">
            <svg class="eu-caret" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="m6 4 4 4-4 4" stroke-linecap="round" stroke-linejoin="round"/></svg>
            <span class="eu-who"><b v-if="e.label">{{e.label}}</b><span class="mono" :class="{muted:e.label}">{{e.end_user}}</span></span>
          </button>
          <span v-if="e.needs_attention" class="eu-flag">Needs attention</span>
          <span class="eu-provs">
            <span v-for="p in e.providers" :key="p" role="img" :title="provName(p)" :aria-label="provName(p)"><ProviderLogo :service="p"/></span>
            <span v-if="!e.providers.length" class="muted">Nothing connected</span>
          </span>
          <span class="muted eu-since">{{when(e.created_at)}}</span>
          <button v-if="canRegister" class="eu-danger" @click="endUsers.confirm={user:e, provider:''}">Remove</button>
        </div>

        <div v-if="endUsers.open[e.end_user]" class="eu-more">
          <div class="lbl">Connected accounts</div>
          <table class="eu-conns">
            <tr v-for="c in endUsers.open[e.end_user]" :key="c.provider + c.authorization_method">
              <td><span class="eu-prov"><ProviderLogo :service="c.provider"/>{{provName(c.provider)}}</span></td>
              <td class="muted">{{c.account || '-'}}</td>
              <td><span :class="['eu-status', endUserStatus(c)==='Connected' ? 'ok' : 'bad']">{{endUserStatus(c)}}</span></td>
              <td class="muted">{{when(c.connected_at)}}<template v-if="c.added_by"> by {{c.added_by}}</template></td>
              <td class="eu-act"><button v-if="canRegister" class="eu-danger" @click="endUsers.confirm={user:e, provider:c.provider}">Disconnect</button></td>
            </tr>
            <tr v-if="!endUsers.open[e.end_user].length"><td class="muted" colspan="5">No connected accounts.</td></tr>
          </table>
          <template v-if="maAdmin">
            <div class="lbl">Limits</div>
            <EndUserLimits :end-user="e" />
          </template>
          <p v-if="e.created_by" class="muted eu-by">Added by {{e.created_by}}</p>
        </div>
      </div>

      <nav v-if="endUsers.list.length" class="eu-pager" aria-label="End users pages">
        <span class="muted">{{range}}</span>
        <template v-if="endUsers.page || endUsers.next">
          <button class="btn sm" :disabled="!endUsers.page || endUsers.loading" @click="turnPage(endUsers.page-1)">Previous</button>
          <button class="btn sm" :disabled="!endUsers.next || endUsers.loading" @click="turnPage(endUsers.page+1)">Next</button>
        </template>
      </nav>
    </div>
  </template>

  <div v-if="asked" class="scrim" role="dialog" aria-modal="true" aria-labelledby="eu-confirm-title" v-dialog="() => { endUsers.confirm=null }" @click.self="endUsers.confirm=null">
    <div class="modal eu-confirm">
      <h3 id="eu-confirm-title">{{asked.one ? `Disconnect ${provName(asked.accounts[0].provider)} from “${asked.who}”?` : `Remove “${asked.who}”?`}}</h3>
      <dl>
        <dt>End user</dt>
        <dd><span v-if="asked.who!==asked.id">{{asked.who}}</span><span class="mono">{{asked.id}}</span></dd>
        <dt>{{asked.accounts.length>1 ? 'Accounts' : 'Account'}}</dt>
        <dd>
          <span v-for="a in asked.accounts" :key="a.provider" class="eu-prov"><ProviderLogo :service="a.provider"/>{{provName(a.provider)}} <span v-if="a.names" class="muted">{{a.names}}</span></span>
          <span v-if="!asked.accounts.length" class="muted">Nothing connected</span>
        </dd>
      </dl>
      <p v-if="asked.one" class="sub">Your app can no longer use this account for them. To use it again, they must connect it again.</p>
      <p v-else class="sub">This removes them and every account they connected. Your app can no longer act for them until they connect again.</p>
      <footer><button class="btn sm" @click="endUsers.confirm=null">Cancel</button><button class="btn sm danger" @click="confirmEndUserRemoval">{{asked.one ? 'Disconnect' : 'Remove'}}</button></footer>
    </div>
  </div>
</section>
</template>

<style>
/* The Managed Auth tab's panels, in the SSO tab's look; the settings pane uses them too. */
.ma-panel { background: var(--surface,var(--panel)); border: 1px solid var(--line); border-radius: 18px; box-shadow: var(--shadow-sm); }
</style>
<style scoped>
.ma { display: grid; gap: 18px; margin: 8px 0 40px; }
.ma-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 20px; flex-wrap: wrap; padding: 4px 2px 2px; }
.ma-head h2 { font-size: 28px; letter-spacing: -.04em; line-height: 1.1; margin: 7px 0 8px; }
.ma-head p { max-width: 650px; margin: 0; color: var(--muted); line-height: 1.5; font-size: 13px; }
.ma-head .mono { white-space: nowrap; }
.ma-head .seg { flex: none; margin: 0; }
.ma-head .seg button { padding: 10px 16px; font-size: 13px; }
.eu-filters { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.eu-filters :deep(.cn-find) { flex: 1; min-width: 220px; margin: 0; }
/* The search box at the dropdowns' size. */
.eu-filters :deep(.cat-find) { height: 40px; min-height: 0; padding: 0 12px; gap: 9px; border: 1px solid var(--line); border-radius: 10px; box-shadow: none; }
.eu-filters :deep(.cat-find:focus-within) { border-color: var(--ink); box-shadow: 0 0 0 1px var(--ink); }
.eu-filters :deep(.cat-find input) { height: auto; padding: 0; font-size: 13.5px; }
.eu-filters :deep(.cat-find-i) { width: 15px; height: 15px; }
.eu-list { overflow: hidden; scroll-margin-top: 72px; }
.eu-row + .eu-row, .eu-pager { border-top: 1px solid var(--line); }
.eu-head { display: flex; align-items: center; gap: 10px 16px; flex-wrap: wrap; padding: 12px 18px; }
.eu-toggle { background: none; border: 0; padding: 0; cursor: pointer; display: flex; align-items: center; gap: 10px; color: inherit; font: inherit; text-align: left; min-width: 0; }
.eu-who { display: flex; flex-direction: column; line-height: 1.35; min-width: 0; overflow-wrap: anywhere; font-size: 13.5px; }
.eu-who .muted { font-size: 12px; }
.eu-caret { width: 14px; height: 14px; flex: none; color: var(--muted); transition: transform .15s; }
.eu-toggle[aria-expanded=true] .eu-caret { transform: rotate(90deg); }
.eu-flag { font-size: 11px; font-weight: 650; color: var(--red); background: color-mix(in srgb, var(--red) 8%, transparent); border-radius: 999px; padding: 3px 9px; }
.eu-provs { display: flex; justify-content: flex-end; gap: 6px; flex: 1; flex-wrap: wrap; font-size: 12.5px; }
.eu-provs :deep(.pl-logo), .eu-prov :deep(.pl-logo) { width: 22px; height: 22px; }
.eu-prov { display: inline-flex; align-items: center; gap: 8px; }
.eu-since { font-size: 12px; white-space: nowrap; }
.eu-more { padding: 4px 18px 18px 42px; overflow-x: auto; }
.eu-more .lbl { margin: 10px 0 6px; }
.eu-conns { width: 100%; border-collapse: collapse; font-size: 13px; }
.eu-conns td { padding: 7px 8px 7px 0; }
.eu-act { text-align: right; }
.eu-status.ok { color: var(--green); }
.eu-status.bad { color: var(--red); }
.eu-by { font-size: 12px; margin: 14px 0 0; }
.eu-empty { padding: 28px 22px; margin: 0; color: var(--muted); font-size: 13px; line-height: 1.6; }
.eu-empty b { color: var(--ink); }
.eu-pager { display: flex; align-items: center; gap: 8px; padding: 10px 18px; font-size: 12.5px; }
.eu-pager span { margin-right: auto; }
/* Destructive: quiet at rest, red on hover. */
.eu-danger { font: inherit; font-size: 12.5px; padding: 4px 10px; border-radius: 8px; cursor: pointer;
  background: transparent; color: var(--muted); border: 1px solid var(--line); white-space: nowrap; }
.eu-danger:hover, .eu-danger:focus-visible { color: var(--red); border-color: var(--red); }
.eu-confirm { width: min(470px, 94vw); padding: 18px 20px; }
.eu-confirm h3 { margin: 0; overflow-wrap: anywhere; }
.eu-confirm p { margin: 12px 0 0; }
.eu-confirm dl { display: grid; grid-template-columns: auto 1fr; gap: 9px 16px; align-items: center; margin: 14px 0 0; padding: 12px 14px; border: 1px solid var(--line); border-radius: 12px; font-size: 13px; }
.eu-confirm dt { color: var(--muted); }
.eu-confirm dd { margin: 0; display: flex; flex-wrap: wrap; gap: 6px 14px; min-width: 0; overflow-wrap: anywhere; }
.eu-confirm dd :deep(.pl-logo) { width: 22px; height: 22px; }
.eu-confirm footer { display: flex; justify-content: flex-end; gap: 6px; margin-top: 20px; }
@media (max-width: 620px) { .eu-since { margin-left: auto; } .eu-provs { justify-content: flex-start; flex-basis: 100%; order: 5; } .eu-more { padding-left: 18px; } }
</style>
