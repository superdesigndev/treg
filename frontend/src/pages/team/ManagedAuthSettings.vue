<script>
import { useDashboard } from '../../state/context'
import ProviderLogo from '../../components/ProviderLogo.vue'
import InfoTip from '../../components/ui/InfoTip.vue'
import { resetNote } from '../../resetNote'
import { amountOf, hostsOf } from './managedAuth'

// The team's rules for its end users: the platforms they may connect, what each may use per day,
// and where a connect link may send them back to. Admins only. Each panel saves its own part.
const DRAFTS = {
  platforms: s => ({ on: [...s.end_user_providers] }),
  limits: s => ({ calls: s.end_user_calls_per_day ?? '', usd: s.end_user_daily_cap_micro == null ? '' : s.end_user_daily_cap_micro / 1e6 }),
  domains: s => ({ hosts: s.connect_return_hosts.join('\n') }),
}

const TIPS = {
  limits: 'Each end user gets these limits; they are not shared. Empty means no limit.',
  usd: 'What one end user\'s calls may take from your team\'s treg balance in a day: paid calls on treg\'s keys, and X calls on their own X account, because X charges for each call. Calls on their other connected accounts are free. 0 stops paid calls.',
  domains: 'Every page on a listed domain works, over https. A subdomain needs its own line: app.example.com does not allow www.example.com. With an empty list, a connect link cannot send people back to your app.',
}

export default {
  components: { ProviderLogo, InfoTip },
  setup: useDashboard,
  data: () => ({ maRules: null, maDraft: {}, maErr: {}, maBusy: '', maSaved: '', TIPS }),
  computed: { limitsTip: () => TIPS.limits + ' ' + resetNote() },
  watch: { activeOrgId() { this.maLoad() } },
  mounted() { this.maLoad() },
  methods: {
    maReset(part) { this.maDraft = { ...this.maDraft, [part]: DRAFTS[part](this.maRules) } },
    async maLoad() {
      const org = this.activeOrgId
      this.maRules = null; this.maErr = {}; this.maSaved = ''
      try {
        const rules = await this.api(`/orgs/${org}/settings`)
        if (org !== this.activeOrgId) return
        this.maRules = rules
        Object.keys(DRAFTS).forEach(this.maReset)
      } catch (e) { if (org === this.activeOrgId) this.maErr = { load: this._errMsg(e, 'Could not load the settings.') } }
    },
    maBody(part) {
      const d = this.maDraft[part]
      if (part === 'platforms') return { end_user_providers: d.on }
      if (part === 'domains') return { connect_return_hosts: hostsOf(d.hosts) }
      return { end_user_calls_per_day: amountOf(d.calls, 1), end_user_daily_cap_micro: amountOf(d.usd, 1e6) }
    },
    async maSave(part) {
      const org = this.activeOrgId, body = this.maBody(part)
      this.maErr = {}; this.maSaved = ''
      if (Object.values(body).some(Number.isNaN)) { this.maErr = { [part]: 'A limit is a number from 0 up. Leave it empty for no limit.' }; return }
      this.maBusy = part
      try {
        const rules = await this.api(`/orgs/${org}/settings`, { method: 'PATCH', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
        if (org === this.activeOrgId) { this.maRules = rules; this.maReset(part); this.maSaved = part }
      } catch (e) { if (org === this.activeOrgId) this.maErr = { [part]: this._errMsg(e, 'Could not save the settings.') } }
      finally { this.maBusy = '' }
    },
    maLabel(part) { return this.maBusy === part ? '…' : this.maSaved === part ? 'Saved' : 'Save' },
  },
}
</script>

<template>
<div v-if="maRules" class="ma-grid">
  <form class="ma-panel ma-card ma-wide" aria-labelledby="ma-platforms" @submit.prevent="maSave('platforms')" @input="maSaved=''">
    <h3 id="ma-platforms">Platforms</h3>
    <p>What your end users can connect. If you turn one off, calls on accounts already connected stop too.</p>
    <div class="ma-provs">
      <label v-for="p in maRules.end_user_providers_allowed" :key="p" class="ma-prov" :class="{on:maDraft.platforms.on.includes(p)}">
        <ProviderLogo :service="p"/><span class="ma-name">{{provName(p)}}</span><input v-model="maDraft.platforms.on" type="checkbox" :value="p">
      </label>
      <span v-if="!maRules.end_user_providers_allowed.length" class="muted">treg has not turned on any platform for this team. Ask dev@treg.to.</span>
    </div>
    <footer><span v-if="maErr.platforms" class="ma-err" role="alert">{{maErr.platforms}}</span><button class="btn" :disabled="!!maBusy">{{maLabel('platforms')}}</button></footer>
  </form>

  <form class="ma-panel ma-card" aria-labelledby="ma-limits" @submit.prevent="maSave('limits')" @input="maSaved=''">
    <h3><span id="ma-limits">Daily limits</span> <InfoTip title="Daily limits" :text="limitsTip" /></h3>
    <p>For each end user. You can give one person their own limits in the list.</p>
    <div class="ma-fields">
      <div><label for="ma-calls">Calls</label><input id="ma-calls" v-model="maDraft.limits.calls" type="number" min="0" step="1" placeholder="No limit"></div>
      <div><span><label for="ma-usd">Dollars from your balance</label> <InfoTip title="Dollars from your balance" :text="TIPS.usd" /></span><input id="ma-usd" v-model="maDraft.limits.usd" type="number" min="0" step="any" placeholder="No limit"></div>
    </div>
    <footer><span v-if="maErr.limits" class="ma-err" role="alert">{{maErr.limits}}</span><button class="btn" :disabled="!!maBusy">{{maLabel('limits')}}</button></footer>
  </form>

  <form class="ma-panel ma-card" aria-labelledby="ma-domains" @submit.prevent="maSave('domains')" @input="maSaved=''">
    <h3><span id="ma-domains">Allowed redirect domains</span> <InfoTip title="Allowed redirect domains" :text="TIPS.domains" /></h3>
    <p>Where a connect link may send people back to. One domain per line.</p>
    <div class="ma-fields"><textarea v-model="maDraft.domains.hosts" rows="3" aria-labelledby="ma-domains" placeholder="app.example.com"></textarea></div>
    <footer><span v-if="maErr.domains" class="ma-err" role="alert">{{maErr.domains}}</span><button class="btn" :disabled="!!maBusy">{{maLabel('domains')}}</button></footer>
  </form>
</div>
<div v-else-if="maErr.load" class="banner" role="alert">{{maErr.load}}</div>
</template>

<style scoped>
.ma-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.ma-wide { grid-column: 1 / -1; }
.ma-card { display: flex; flex-direction: column; padding: 20px 22px; min-width: 0; }
.ma-card h3 { font-size: 15px; letter-spacing: -.01em; margin: 0 0 5px; }
.ma-card :deep(.it) { margin: -3px 0 -3px 3px; font-weight: 400; letter-spacing: 0; }
.ma-card p { color: var(--muted); font-size: 13px; line-height: 1.5; margin: 0 0 16px; }
.ma-card footer { display: flex; justify-content: flex-end; align-items: center; gap: 12px; margin-top: auto; padding-top: 16px; }
.ma-err { color: var(--red); font-size: 12.5px; margin-right: auto; }
.ma-provs { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px; font-size: 13px; }
.ma-prov { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border: 1px solid var(--line); border-radius: 12px; cursor: pointer; color: var(--muted); transition: border-color .15s, color .15s; }
.ma-prov:hover { border-color: var(--muted2); }
.ma-prov.on { color: var(--ink); background: var(--panel2); }
.ma-name { flex: 1; min-width: 0; }
.ma-prov input { accent-color: var(--ink); margin: 0; }
.ma-prov :deep(.pl-logo) { width: 22px; height: 22px; }
.ma-fields { display: flex; gap: 12px; }
.ma-fields > div { flex: 1; min-width: 0; display: grid; align-content: end; gap: 6px; font-size: 12.5px; color: var(--muted); }
.ma-fields input, .ma-fields textarea { width: 100%; font: inherit; font-size: 13px; color: var(--ink); background: var(--bg); border: 1px solid var(--line); border-radius: 10px; padding: 9px 11px; }
.ma-fields textarea { font-family: var(--mono); resize: vertical; }
.ma-fields input:focus, .ma-fields textarea:focus { outline: none; border-color: var(--ink); }
@media (max-width: 720px) {
  .ma-grid { grid-template-columns: 1fr; }
  .ma-card { padding: 17px; }
  /* The popover hangs from the heading or the fields, not the icon, so it stays on a phone's screen. */
  .ma-card h3, .ma-fields { position: relative; }
  .ma-card :deep(.it) { position: static; }
}
</style>
