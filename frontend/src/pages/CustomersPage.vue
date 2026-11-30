<script>
import { useDashboard } from '../state/context'
import ProviderLogo from '../components/ProviderLogo.vue'

// The team's own customers ("end users") and the accounts each connected through treg's apps.
// The team's backend makes their connect links and calls as them with X-Treg-End-User; this page
// is where a person sees who they are and removes one.
export default {
  components: { ProviderLogo },
  setup: useDashboard,
  methods: {
    when(iso) { return iso ? new Date(iso + (iso.endsWith('Z') ? '' : 'Z')).toLocaleDateString() : '-' },
  },
}
</script>

<template>
<div class="pl cn">
  <header class="pl-hero">
    <h1>Your customers</h1>
    <p class="pl-lede">People who connected their own accounts through your connect links. Your agent acts
      for one of them with the <span class="mono">X-Treg-End-User</span> header; their accounts never serve your team's own calls.</p>
  </header>

  <div v-if="endUsers.err" class="banner cn-banner"><span>{{endUsers.err}}</span><button class="btn sm ico" @click="endUsers.err=''" aria-label="Dismiss">✕</button></div>

  <section class="pl-sec">
    <h2 class="pl-h"><span>Customers</span><i></i><em v-if="endUsers.loaded">{{endUsers.list.length}}{{endUsers.next?'+':''}}</em></h2>

    <p v-if="endUsers.loaded && !endUsers.list.length" class="pl-card muted eu-empty">
      No customers yet. Your backend makes a connect link with
      <span class="mono">POST /end-users/&lt;your-customer-id&gt;/connect</span> and sends it to the customer.
    </p>

    <div v-for="e in endUsers.list" :key="e.end_user" class="pl-card eu-row">
      <div class="eu-head">
        <button class="eu-toggle" @click="toggleEndUser(e.end_user)" :aria-expanded="!!endUsers.open[e.end_user]">
          <span class="eu-caret">{{endUsers.open[e.end_user] ? '▾' : '▸'}}</span>
          <b class="mono">{{e.end_user}}</b>
        </button>
        <span class="eu-provs">
          <span v-for="p in e.providers" :key="p" class="eu-prov" :title="provName(p)"><ProviderLogo :service="p"/>{{provName(p)}}</span>
          <span v-if="!e.providers.length" class="muted">nothing connected yet</span>
        </span>
        <span class="muted eu-since">since {{when(e.created_at)}}</span>
        <span v-if="canRegister" class="cn-links"><button class="cn-del" :class="{armed:endUsers.confirm===e.end_user}" @click="removeEndUser(e.end_user)">
          {{endUsers.confirm===e.end_user ? 'Click again to remove' : 'Remove'}}</button></span>
      </div>

      <table v-if="endUsers.open[e.end_user]" class="eu-conns">
        <tr v-for="c in endUsers.open[e.end_user]" :key="c.provider + c.authorization_method">
          <td><span class="eu-prov"><ProviderLogo :service="c.provider"/>{{provName(c.provider)}}</span></td>
          <td class="muted">{{c.account || '-'}}</td>
          <td><span :class="['eu-status', endUserStatus(c)==='Connected' ? 'ok' : 'bad']">{{endUserStatus(c)}}</span></td>
          <td class="muted">connected {{when(c.connected_at)}}</td>
          <td class="eu-act"><span v-if="canRegister" class="cn-links"><button class="cn-del" :class="{armed:endUsers.confirm===e.end_user+'/'+c.provider}"
              @click="removeEndUserConnection(e.end_user, c.provider)">
              {{endUsers.confirm===e.end_user+'/'+c.provider ? 'Click again to disconnect' : 'Disconnect'}}</button></span></td>
        </tr>
        <tr v-if="!endUsers.open[e.end_user].length"><td class="muted" colspan="5">No connected accounts.</td></tr>
      </table>
    </div>

    <button v-if="endUsers.next" class="pl-btn ghost" :disabled="endUsers.loading" @click="loadEndUsers(true)">{{endUsers.loading ? '…' : 'Show more'}}</button>
  </section>
</div>
</template>

<style scoped>
.eu-row { margin-bottom: 8px; padding: 10px 14px; }
.eu-head { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.eu-toggle { background: none; border: 0; padding: 0; cursor: pointer; display: flex; align-items: center; gap: 6px; color: inherit; font: inherit; }
.eu-caret { width: 12px; opacity: .6; }
.eu-provs { display: flex; gap: 10px; flex: 1; flex-wrap: wrap; }
.eu-prov { display: inline-flex; align-items: center; gap: 6px; }
.eu-prov :deep(.pl-logo) { width: 20px; height: 20px; }
.eu-since { font-size: 12px; }
.eu-conns { width: 100%; margin-top: 10px; border-collapse: collapse; font-size: 13px; }
.eu-conns td { padding: 6px 8px; border-top: 1px solid var(--line, rgba(127,127,127,.2)); }
.eu-act { text-align: right; }
.eu-status.ok { color: var(--ok, #1a7f37); }
.eu-status.bad { color: var(--bad, #c2410c); }
.eu-empty { padding: 14px; }
</style>
