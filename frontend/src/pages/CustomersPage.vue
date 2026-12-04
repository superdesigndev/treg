<script>
import { useDashboard } from '../state/context'
import ProviderLogo from '../components/ProviderLogo.vue'
import FilterBox from '../components/FilterBox.vue'
import ConnectionsHeader from '../components/ConnectionsHeader.vue'
import SelectMenu from '../components/ui/SelectMenu.vue'

const STATUS_OPTIONS = [
  { value: '', label: 'Any status' },
  { value: 'attention', label: 'Needs attention', hint: 'broken, or expiring within 7 days' },
]

// The team's own customers ("end users") and the accounts each connected through treg's apps.
// The team's backend makes their connect links and calls as them with X-Treg-End-User; this page
// is where a person finds one, sees what they connected and removes them.
export default {
  components: { ProviderLogo, FilterBox, ConnectionsHeader, SelectMenu },
  data: () => ({ statusOptions: STATUS_OPTIONS }),
  setup: useDashboard,
  computed: {
    // Platforms a customer can connect: the OAuth providers treg holds its own app for.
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
    filtered() { return !!(this.endUsers.q.trim() || this.endUsers.provider || this.endUsers.attention) },
  },
  watch: {
    'endUsers.q'() { this.filterEndUsers() },
    'endUsers.provider'() { this.loadEndUsers() },
    'endUsers.attention'() { this.loadEndUsers() },
  },
  methods: {
    when(iso) { return iso ? new Date(iso + (iso.endsWith('Z') ? '' : 'Z')).toLocaleDateString() : '-' },
    clearFilters() { Object.assign(this.endUsers, { q: '', provider: '', attention: false }) },
  },
}
</script>

<template>
<div class="pl cn">
  <ConnectionsHeader current="customers">People who connected their own accounts through your connect links. Your
    agent acts for one of them with the <span class="mono">X-Treg-End-User</span> header; their accounts never
    serve your team's own calls.</ConnectionsHeader>

  <div v-if="endUsers.err" class="banner cn-banner"><span>{{endUsers.err}}</span><button class="btn sm ico" @click="endUsers.err=''" aria-label="Dismiss">✕</button></div>

  <div class="eu-filters">
    <FilterBox v-model="endUsers.q" label="Search customers" placeholder="Search by your customer id or name" />
    <SelectMenu v-model="endUsers.provider" icon="plug" label="Platform" :options="platformOptions" />
    <SelectMenu v-model="status" label="Status" :options="statusOptions" />
  </div>

  <section class="pl-sec">
    <h2 class="pl-h"><span>Customers</span><i></i><em v-if="endUsers.loaded">{{endUsers.total}}</em></h2>

    <p v-if="endUsers.loaded && !endUsers.list.length && !filtered && !endUsersOn" class="pl-card muted eu-empty">
      Connecting your customers' accounts is not turned on for this team. Ask treg (dev@treg.to) to turn it on.
    </p>
    <p v-else-if="endUsers.loaded && !endUsers.list.length && !filtered" class="pl-card muted eu-empty">
      No customers yet. Your backend makes a connect link with
      <span class="mono">POST /end-users/&lt;your-customer-id&gt;/connect</span> and sends it to the customer.
    </p>
    <p v-else-if="endUsers.loaded && !endUsers.list.length" class="pl-card muted eu-empty">
      No customer matches. <a href="#" @click.prevent="clearFilters">Clear the filters</a>
    </p>

    <div v-for="e in endUsers.list" :key="e.end_user" class="pl-card eu-row">
      <div class="eu-head">
        <button class="eu-toggle" @click="toggleEndUser(e.end_user)" :aria-expanded="!!endUsers.open[e.end_user]">
          <span class="eu-caret">{{endUsers.open[e.end_user] ? '▾' : '▸'}}</span>
          <span class="eu-who"><b v-if="e.label">{{e.label}}</b><span class="mono" :class="{muted:e.label}">{{e.end_user}}</span></span>
        </button>
        <span v-if="e.needs_attention" class="eu-flag">Needs attention</span>
        <span class="eu-provs">
          <span v-for="p in e.providers" :key="p" class="eu-prov" :title="provName(p)"><ProviderLogo :service="p"/>{{provName(p)}}</span>
          <span v-if="!e.providers.length" class="muted">nothing connected yet</span>
        </span>
        <span class="muted eu-since">since {{when(e.created_at)}}<template v-if="e.created_by"> · added by {{e.created_by}}</template></span>
        <button v-if="canRegister" class="eu-danger" :class="{armed:endUsers.confirm===e.end_user}" @click="removeEndUser(e.end_user)">
          {{endUsers.confirm===e.end_user ? 'Click again to remove' : 'Remove'}}</button>
      </div>

      <table v-if="endUsers.open[e.end_user]" class="eu-conns">
        <tr v-for="c in endUsers.open[e.end_user]" :key="c.provider + c.authorization_method">
          <td><span class="eu-prov"><ProviderLogo :service="c.provider"/>{{provName(c.provider)}}</span></td>
          <td class="muted">{{c.account || '-'}}</td>
          <td><span :class="['eu-status', endUserStatus(c)==='Connected' ? 'ok' : 'bad']">{{endUserStatus(c)}}</span></td>
          <td class="muted">connected {{when(c.connected_at)}}<template v-if="c.added_by"> by {{c.added_by}}</template></td>
          <td class="eu-act"><button v-if="canRegister" class="eu-danger" :class="{armed:endUsers.confirm===e.end_user+'/'+c.provider}"
              @click="removeEndUserConnection(e.end_user, c.provider)">
              {{endUsers.confirm===e.end_user+'/'+c.provider ? 'Click again to disconnect' : 'Disconnect'}}</button></td>
        </tr>
        <tr v-if="!endUsers.open[e.end_user].length"><td class="muted" colspan="5">No connected accounts.</td></tr>
      </table>
    </div>

    <div v-if="endUsers.list.length" class="eu-more">
      <span class="muted">Showing {{endUsers.list.length}} of {{endUsers.total}}</span>
      <button v-if="endUsers.next" class="pl-btn ghost" :disabled="endUsers.loading" @click="loadEndUsers(true)">{{endUsers.loading ? '…' : 'Show more'}}</button>
    </div>
  </section>
</div>
</template>

<style scoped>
.eu-filters { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin: 0 0 18px; }
.eu-filters :deep(.cn-find) { flex: 1; min-width: 220px; margin: 0; }
.eu-row { margin-bottom: 8px; padding: 10px 14px; }
.eu-head { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.eu-toggle { background: none; border: 0; padding: 0; cursor: pointer; display: flex; align-items: center; gap: 6px; color: inherit; font: inherit; text-align: left; }
.eu-who { display: flex; flex-direction: column; line-height: 1.25; }
.eu-who .muted { font-size: 12px; }
.eu-caret { width: 12px; opacity: .6; }
.eu-flag { font-size: 11.5px; font-weight: 600; color: var(--red); border: 1px solid var(--red); border-radius: 999px; padding: 1px 8px; }
.eu-provs { display: flex; gap: 10px; flex: 1; flex-wrap: wrap; }
.eu-prov { display: inline-flex; align-items: center; gap: 6px; }
.eu-prov :deep(.pl-logo) { width: 20px; height: 20px; }
.eu-since { font-size: 12px; }
.eu-conns { width: 100%; margin-top: 10px; border-collapse: collapse; font-size: 13px; }
.eu-conns td { padding: 6px 8px; border-top: 1px solid var(--line); }
.eu-act { text-align: right; }
.eu-status.ok { color: var(--green); }
.eu-status.bad { color: var(--red); }
.eu-empty { padding: 14px; }
.eu-more { display: flex; align-items: center; gap: 14px; margin-top: 10px; }
/* Destructive: red outline at rest, filled red once armed for the confirming click. */
.eu-danger { font: inherit; font-size: 12.5px; padding: 3px 10px; border-radius: 7px; cursor: pointer;
  background: transparent; color: var(--red); border: 1px solid var(--red); white-space: nowrap; }
.eu-danger:hover { background: color-mix(in srgb, var(--red) 12%, transparent); }
.eu-danger.armed { background: var(--red); color: #fff; font-weight: 600; }
</style>
