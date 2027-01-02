<script>
import { useDashboard } from '../state/context'
import { vRevealCurrent } from '../components/ui/revealCurrent'
import InfoTip from '../components/ui/InfoTip.vue'
import { resetNote } from '../resetNote'
import Money from '../components/ui/Money.vue'
import Avatar from '../components/ui/Avatar.vue'
import TeamShowcase from './team/TeamShowcase.vue'
import ManagedAuth from './team/ManagedAuth.vue'
import TeamSettings from './team/TeamSettings.vue'
import EnterpriseSSO from '../components/EnterpriseSSO.vue'
import AccessDialogs from './team/AccessDialogs.vue'
import { DataTable } from '../components/ui/table'
import { NO_KEY } from '../state/constants.js'
import stripeSlate from '../assets/stripe-wordmark-slate.svg'
import stripeWhite from '../assets/stripe-wordmark-white.svg'
// The new agent's check-in poll lives as long as this page (state/agents.js).
const TIPS = {
  today: 'Every call and run tried today, including calls a limit refused, so it can be higher than the Calls / day limit counts.',
  calls: 'How many calls and runs this member may make per day, on any key. Empty = no limit.',
  spend: "The most a member or agent may spend per day on treg's keys. Calls with your own keys don't count.",
  setAll: 'Set one daily spend limit for every member and agent',
  tools: 'Which tools this member may call or run. The owner always has all of them.',
  local: 'Whether this member may run CLIs on their own machine. Off = server only.',
}
const CREDIT_COLUMNS = [
  { key: 'date', header: 'Date' },
  { key: 'amount', header: 'Amount' },
  { key: 'note', header: 'Reason', wrap: true, width: '100%', mobile: 'wide' },
]
export default {
  directives: { revealCurrent: vRevealCurrent },
  components: { DataTable, InfoTip, Money, Avatar, TeamShowcase, ManagedAuth, TeamSettings, EnterpriseSSO, AccessDialogs },
  data: () => ({ NO_KEY, TIPS, CREDIT_COLUMNS, stripeSlate, stripeWhite, memberSsoReady: false, capDraft: {}, spendCustom: {}, spendDraft: {}, spendToast: null, memberMenu: null, memberConfirm: null }),
  computed: {
    resetNote: () => resetNote(),
    teamBalanceMicro() { return this.billing && this.billing.balance_micro != null ? this.billing.balance_micro : null },
    // What really bounds a day's spend: the team's daily limit when it is set and smaller than the
    // balance, else the balance. The warnings compare with this and name which one it is.
    spendCeiling() {
      const bal = this.teamBalanceMicro
      const team = this.capCfg && this.capCfg.daily_cap_micro > 0 ? this.capCfg.daily_cap_micro : null
      if (team != null && (bal == null || team < bal)) return { micro: team, team: true }
      return bal != null ? { micro: bal, team: false } : null
    },
    // How many rows "Set for all" puts on the team amount: every member and agent, not owners or admins.
    spendLimitedCount() {
      return (this.rosterMembers || []).filter(m => m.user_id && !m.is_observed && !this.spendExempt(m)).length
    },
    // Today's spend against the limits in force. Spend is only counted for people with a limit, so the
    // people without one are reported as a number, never added in as $0.
    spendSummary() {
      const rows = (this.rosterMembers || []).filter(m => m.user_id && !m.is_observed)
      const limited = rows.filter(m => m.effective_daily_spend_cap_micro != null)
      return {
        count: limited.length,
        cap: limited.reduce((n, m) => n + m.effective_daily_spend_cap_micro, 0),
        spent: limited.reduce((n, m) => n + (m.spent_today_micro || 0), 0),
        open: rows.filter(m => m.effective_daily_spend_cap_micro == null && !this.spendExempt(m)).length,
      }
    },
    memberCapDraftMicro() {
      const t = String(this.memberCapUsd ?? '').trim()
      return /^\d+$/.test(t) && Number(t) > 0 ? Number(t) * 1e6 : null
    },
    // One person may spend the whole balance in a day: the case a per-person limit exists to stop.
    memberCapOverBalance() {
      return this.memberCapDraftMicro != null && this.spendCeiling != null && this.memberCapDraftMicro >= this.spendCeiling.micro
    },
    memberCapLabel() {
      const cap = this.capCfg && this.capCfg.member_daily_spend_cap_micro
      return cap == null ? 'Set for all' : 'All: ' + this.money(cap)
    },
  },
  setup: useDashboard,
  mounted() {
    this.resumeCredentialIssue(); this.resumeAgentPoll(); this.loadMemberSso()
    this._closeMemberMenu = () => { this.memberMenu = null }
    for (const [t, ev, cap] of [[document, 'click', false], [window, 'scroll', true], [window, 'resize', false]]) t.addEventListener(ev, this._closeMemberMenu, cap)
  },
  watch: {
    activeOrgId() { this.loadMemberSso() },
    orgSequence: { flush: 'sync', handler() { this.memberMenu = null; this.memberConfirm = null } },
    newAgent: { flush: 'post', handler(agent) { if (agent) this.$refs.agentCard?.scrollIntoView({ block: 'nearest' }) } },
    orgTab(tab) { if (tab === 'sso' && this.activeRole !== 'owner') this.loadMemberSso() },
  },
  methods: {
    // A member's spend limit is one of three choices: the team default (stored as null), no limit
    // (-1) or their own amount. "Custom" with no amount saved yet is a local state of the row.
    spendMode(m) {
      if (this.spendCustom[m.user_id]) return 'custom'
      const cap = m.daily_spend_cap_micro
      if (cap != null && cap >= 0) return 'custom'
      // Without a team amount, or for an owner or admin, following the team is simply no limit.
      if (cap != null || !this.spendFollowsTeam(m)) return 'none'
      return 'team'
    },
    // The row offers "Team default" only when there is a team amount that applies to it.
    spendFollowsTeam(m) {
      return !this.spendExempt(m) && this.capCfg != null && this.capCfg.member_daily_spend_cap_micro != null
    },
    spendExempt(m) {
      return m.role === 'owner' || m.role === 'admin'
    },
    spendDefaultLabel(m) {
      return 'Team default (' + this.money(this.capCfg.member_daily_spend_cap_micro) + ')'
    },
    async pickSpendMode(m, mode) {
      if (mode === 'custom') {
        this.spendCustom = { ...this.spendCustom, [m.user_id]: true }
        await this.$nextTick()
        const el = this.$refs['spend-' + m.user_id]
        ;(Array.isArray(el) ? el[0] : el)?.focus()
        return
      }
      const { [m.user_id]: _, ...rest } = this.spendCustom
      this.spendCustom = rest
      // "No limit" with no team amount stores "follow the team", so a later team amount applies.
      const err = await this.setSpendCap(m, mode === 'none' && this.spendFollowsTeam(m) ? 'none' : '')
      this.toastSpend(m, err)
    },
    capShown(m) {
      return m.user_id in this.capDraft ? this.capDraft[m.user_id] : this.capField(m.daily_call_cap)
    },
    async saveCallCap(m, value) {
      await this.setCap(m, value)
      const { [m.user_id]: _, ...rest } = this.capDraft
      this.capDraft = rest
    },
    spendAmount(m) {
      const cap = m.daily_spend_cap_micro
      return cap != null && cap >= 0 ? String(cap / 1e6) : ''
    },
    // The amount box saves when it loses focus (Enter blurs it). Empty puts the row back as it was.
    async saveCustomSpend(m, value) {
      const t = String(value ?? '').trim()
      const without = (map) => { const { [m.user_id]: _, ...rest } = map; return rest }
      if (!/^\d*$/.test(t)) { this.showSpendToast('Spend limits are whole dollars, for example 50.', 'bad'); return }
      if (t && t !== this.spendAmount(m)) this.toastSpend(m, await this.setSpendCap(m, t), Number(t) * 1e6)
      // Saved, unchanged or left empty: the row shows what the server holds again.
      this.spendDraft = without(this.spendDraft)
      this.spendCustom = without(this.spendCustom)
    },
    // What the box shows while it is being edited, so a redraw of the row never resets it.
    spendShown(m) {
      return m.user_id in this.spendDraft ? this.spendDraft[m.user_id] : this.spendAmount(m)
    },
    // The amount being typed in a row, when it would let one member spend the whole balance.
    spendDraftOverBalance(m) {
      if (!(m.user_id in this.spendDraft)) return null
      const t = String(this.spendDraft[m.user_id]).trim()
      if (!/^\d+$/.test(t) || Number(t) <= 0 || this.spendCeiling == null) return null
      const cap = Number(t) * 1e6
      return cap >= this.spendCeiling.micro ? cap : null
    },
    spendUnsaved(m) {
      return m.user_id in this.spendDraft && String(this.spendDraft[m.user_id]).trim() !== this.spendAmount(m)
    },
    // `cap` is the amount just saved: the row object `m` still holds the value from before the save.
    toastSpend(m, err, cap = null) {
      if (err) return this.showSpendToast(err, 'bad')
      const who = m.is_agent ? (m.name || m.email) : m.email
      if (cap != null && cap > 0 && this.spendCeiling != null && cap >= this.spendCeiling.micro)
        return this.showSpendToast('⚠ Spend limit saved for ' + who + ', but ' + this.money(cap) + ' a day ' + this.overBalanceWords(cap) + '. This member could ' + this.ceilingUse() + ' in one day.', 'warn')
      this.showSpendToast('Spend limit saved for ' + who + '.')
    },
    overBalanceWords(cap) {
      const { micro, team } = this.spendCeiling
      const what = team ? "the team's daily limit (" : 'your whole balance ('
      return (cap > micro ? 'is more than ' : 'is ') + what + this.money(micro) + ')'
    },
    ceilingUse() { return this.spendCeiling && this.spendCeiling.team ? "use the team's whole daily limit" : 'use all of it' },
    showSpendToast(text, kind = 'ok') {
      clearTimeout(this._spendToastTimer)
      this.spendToast = { text, kind }
      this._spendToastTimer = setTimeout(() => { this.spendToast = null }, kind === 'ok' ? 2500 : 5000)
    },
    // Row actions follow the API Keys tab: the safe action stays visible, the rest sit behind ⋮,
    // and every risky one asks in a dialog first.
    toggleMemberMenu(m, e) {
      if (this.memberMenu && this.memberMenu.m.user_id === m.user_id) { this.memberMenu = null; return }
      const r = e.currentTarget.getBoundingClientRect()
      this.memberMenu = { m, top: r.bottom + 6, right: Math.max(12, innerWidth - r.right) }
    },
    async askMember(m, action) {
      this.memberMenu = null
      const binding = action === 'rotate' ? await this.prepareAgentRotation(m) : null
      if (action === 'rotate' && (!binding || binding.org_id !== this.activeOrgId || this.orgTab !== 'members')) return
      this.memberConfirm = { m, action, binding }
    },
    async confirmMember() {
      const { m, action, binding } = this.memberConfirm
      this.memberConfirm = null
      if (action === 'rotate') return this.rotateAgent(m, binding)
      if (action === 'revoke') { this.confirmAgent = 'revoke-' + m.user_id; return this.revokeAgent(m) }
      this.confirmRemove = m.user_id
      return this.removeMember(m)
    },
    async saveTeamSpend(clear) {
      if (clear) this.memberCapUsd = ''
      await this.saveMemberCap()
      if (!this.memberCapErr && !this.memberCapOpen) {
        const cap = this.capCfg && this.capCfg.member_daily_spend_cap_micro
        this.showSpendToast(cap == null ? 'Team spend limit removed.' : 'Team spend limit set to ' + this.money(cap) + ' a day.')
      }
    },
    openMemberCap() {
      const cap = this.capCfg && this.capCfg.member_daily_spend_cap_micro
      this.memberCapUsd = cap == null ? '' : String(cap / 1e6)
      this.memberCapErr = ''
      this.memberCapOpen = true
    },
    async copyMemberSsoLink() {
      const url = new URL(`/auth/sso/${encodeURIComponent(this.activeOrg.slug)}/start`, location.origin).href
      this.orgMsg = await this.toClipboard(url) ? 'Employee sign-in link copied.' : 'Could not copy the sign-in link.'
    },
    async loadMemberSso() {
      this.memberSsoReady = false
      if (!this.activeOrgId || this.activeRole === 'owner') return
      const orgId = this.activeOrgId
      const status = await this.api(`/orgs/${orgId}/sso`).catch(() => null)
      if (this.activeOrgId !== orgId || this.activeRole === 'owner') return
      this.memberSsoReady = !!(status?.sso_ready && ['active', 'trialing', 'past_due'].includes(status.subscription_status))
      if (!this.memberSsoReady && this.orgTab === 'sso') this.orgTab = 'keys'
    },
  },
  beforeUnmount() {
    this.parkCredentialIssue()
    for (const [t, ev, cap] of [[document, 'click', false], [window, 'scroll', true], [window, 'resize', false]]) t.removeEventListener(ev, this._closeMemberMenu, cap)
  },
}
</script>

<template>

<div class="pl team-page">
  <header class="pl-hero team-header">
    <Avatar v-if="activeOrg && activeOrg.avatar_url" :src="activeOrg.avatar_url" :name="activeName" :size="40" />
    <div>
      <h1>{{activeName}} <span class="role" :class="activeRole">{{activeRole}}</span><span v-if="isPersonal(activeOrg)" class="chip">personal</span></h1>
      <p class="pl-lede">{{canAdmin ? 'Manage members, API keys and spending.' : 'Manage your API keys and view team settings.'}}</p>
      <button v-if="activeRole!=='owner' && memberSsoReady" class="btn sm" @click="copyMemberSsoLink">Copy company sign-in link</button>
    </div>
  </header>
  <template v-if="activeOrg">
            <nav class="tabs pl-tabs" aria-label="Team sections" v-reveal-current>
              <button v-if="canAdmin" :aria-current="orgTab==='members'?'page':null" @click="orgTab='members'">Members</button>
              <button :aria-current="orgTab==='keys'?'page':null" @click="orgTab='keys'; loadApiKeys(); loadApiKeySpend()">API Keys</button>
              <button v-if="canAdmin" :aria-current="orgTab==='projects'?'page':null" @click="orgTab='projects'">Projects</button>
              <button v-if="canAdmin" :aria-current="orgTab==='policy'?'page':null" @click="orgTab='policy'">Policy</button>
              <button v-if="canAdmin" :aria-current="orgTab==='billing'?'page':null" @click="orgTab='billing'">Billing</button>
              <button v-if="canAdmin" :aria-current="orgTab==='showcase'?'page':null" @click="orgTab='showcase'">Showcase</button>
              <!-- treg turns it on per team. Off, its address still opens, to remove connections. -->
              <button v-if="endUsersOn || orgTab==='auth'" :aria-current="orgTab==='auth'?'page':null" @click="orgTab='auth'">Managed Auth</button>
              <button v-if="activeRole==='owner' || memberSsoReady" :aria-current="orgTab==='sso'?'page':null" @click="orgTab='sso'">SSO</button>
              <button :aria-current="orgTab==='danger'?'page':null" @click="orgTab='danger'; resetRenameForm()">Team settings</button>
            </nav>
            <p v-if="!canAdmin && !['keys','auth','danger','sso'].includes(orgTab)" class="sub" style="margin-bottom:12px">Members, projects and policy are visible to admins.</p>
            <div v-if="memberFunds && !canAdmin" class="tut-notice" role="status" style="margin-bottom:12px;display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
              <span>If your team is out of credit, ask an admin to add funds<template v-if="teamAdmins && teamAdmins.length">: <b>{{teamAdmins.map(a=>a.email).join(', ')}}</b></template>. Only admins can see Billing.</span>
              <button class="btn sm ico" @click="memberFunds=false" aria-label="Dismiss">✕</button>
            </div>
            <p v-if="myUsage && (myUsage.cap>=0 || myUsage.daily_spend_cap_micro!=null)" class="sub" style="margin:-6px 0 12px">
              <template v-if="myUsage.daily_spend_cap_micro!=null">Your spend today: <b>{{money(myUsage.spent_today_micro||0)}} of {{money(myUsage.daily_spend_cap_micro)}}</b> on treg's keys.</template>
              <template v-if="myUsage.cap>=0"> Your calls today: <b>{{myUsage.used_today}} / {{myUsage.cap}}</b>.</template>
              {{resetNote}}</p>
            <div v-if="orgErr && !accessDialogOpen" class="banner">{{orgErr}}</div>
            <div v-if="billingNote && canAdmin" class="tut-notice" role="status" style="margin-bottom:12px;display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
              <span>{{billingNote}}</span><button class="btn sm ico" @click="billingNote=''" aria-label="Dismiss">✕</button>
            </div>
            <div v-if="orgMsg" class="tut-notice" style="margin-bottom:12px;display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
              <span>{{orgMsg}}</span><button class="btn sm ico" @click="orgMsg=''" aria-label="Dismiss">✕</button>
            </div>
            <EnterpriseSSO v-if="orgTab==='sso' && (activeRole==='owner' || memberSsoReady)" :org-id="activeOrg.org_id" :slug="activeOrg.slug" :owner="activeRole==='owner'" />
            <div v-if="credentialIssue" class="tut-notice" role="status" style="margin-bottom:12px">
              <template v-if="credentialIssue.status==='pending'">Your key request is in progress. You can switch teams and return here for the result. Keep this browser tab open.</template>
              <template v-else-if="credentialIssue.status==='checking'">Checking that your issued key is still active before showing it…</template>
              <template v-else-if="credentialIssue.error">{{credentialIssue.error}}</template>
              <template v-else>Save this key before issuing another one. It is kept only in this browser tab until you close the key card; closing or reloading the tab loses it.</template>
              <button v-if="credentialIssue.status==='held'" class="btn sm" @click="resumeCredentialIssue">Check key status</button>
              <button v-if="credentialIssue.status==='ready' && orgTab!==(credentialIssue.type==='agent'?'members':'keys')" class="btn sm" @click="orgTab=credentialIssue.type==='agent'?'members':'keys'">Open issued key</button>
              <button v-if="['failed','unavailable'].includes(credentialIssue.status)" class="btn sm" @click="dismissCredentialIssue">Dismiss</button>
            </div>

            <template v-if="canAdmin && orgTab==='members'">
              <div v-if="agentErr && !accessDialogOpen" class="banner" style="margin-top:8px">{{agentErr}}</div>
          <!-- the token is shown ONCE: make that unmissable -->
          <div v-if="newAgent || snipAgent" ref="agentCard" class="card" style="margin-top:16px" :style="newAgent?'border-color:var(--accent)':''">
            <div class="lbl" style="margin-top:0;display:flex;align-items:center;gap:10px">
              <template v-if="newAgent">Token for {{newAgent.name}} — copy it now</template>
              <template v-else>How to use {{snipAgent.name}}</template>
              <button v-if="!newAgent" class="btn sm" style="margin-left:auto" @click="snipAgent=null">Close</button>
            </div>
            <p v-if="newAgent && newAgent.rotated" class="tut-notice" style="margin:2px 0 10px"><b>The previous key stopped working immediately.</b> Update <b>{{newAgent.name}}</b> everywhere it runs before closing this card.</p>
            <p v-if="newAgent" class="sub" style="margin:2px 0 10px">Save this key before closing the card or browser tab. Put it in the agent's <code>TREG_TOKEN</code>. Anyone holding it can act as {{newAgent.name}}, so keep it in an environment variable or secret manager — never commit or share it.
              <span v-if="agentConnected" class="chip ok" style="margin-left:8px">✓ connected — {{newAgent.name}} called in as itself</span>
              <span v-else class="muted" style="margin-left:8px">waiting for its first check-in…</span></p>
            <p v-else class="sub" style="margin:2px 0 10px">The server stores only a hash of the token, so it can't be shown again — these snippets use <span class="mono">$TREG_TOKEN</span>. <button class="btn sm" :disabled="!!credentialIssue" @click="askMember(snipAgent,'rotate')">⟳ Rotate &amp; fill real token</button> <span class="muted">(the old token stops working)</span></p>
            <div v-if="newAgent" class="field">
              <input :value="newAgent.token" readonly style="font-family:var(--mono)" @focus="$event.target.select()"/>
              <button class="btn primary" @click="copy(newAgent.token,'agenttok')">{{copied==='agenttok'?'Copied':'Copy'}}</button>
              <button class="btn" @click="dismissCredentialIssue">{{newAgent.rotated?'I’ve updated '+newAgent.name:'Done'}}</button>
            </div>
            <!-- a bare token is a dead end: hand over the paste-ready thing, like the Tools snippets do -->
            <div class="tabs" style="margin:14px 0 8px">
              <button :class="{active:agentSnip==='prompt'}" @click="agentSnip='prompt'">Give it to your agent</button>
              <button :class="{active:agentSnip==='env'}" @click="agentSnip='env'">Environment</button>
            </div>
            <div class="lc-codewrap">
              <button class="lc-cp" @click="copy(agentSnippet,'agentsnip')">{{copied==='agentsnip'?'✓ copied':'copy'}}</button>
              <pre style="max-height:220px;overflow:auto">{{agentSnippet}}</pre>
            </div>
            <p class="sub" style="margin:6px 0 0;font-size:11.5px">Put this wherever the agent runs — a <span class="mono">.env</span>, a CI secret, or its config.</p>
          </div>


              <div v-if="memberCapOpen" class="scrim" role="dialog" aria-modal="true" aria-labelledby="member-cap-title" v-dialog="() => { memberCapOpen=false }" @click.self="memberCapOpen=false">
                <div class="modal" style="width:min(440px,92vw)"><div class="hd"><b id="member-cap-title">Daily spend for each member/agent</b><button class="btn sm" @click="memberCapOpen=false" aria-label="Close">✕</button></div>
                  <div style="padding:18px">
                    <p class="sub" style="margin-top:0">The most each member and agent may spend per day on treg's keys. It replaces any custom limit set on their row. Owners and admins are not limited by it.</p>
                    <div class="field" style="align-items:center"><span class="muted">$</span><input v-model="memberCapUsd" type="number" min="0" step="1" placeholder="No limit" aria-label="Daily spend limit for every member" @keyup.enter="saveTeamSpend(false)"/><span class="muted" style="white-space:nowrap">per day</span></div>
                    <p class="sub" style="margin:0 0 12px;font-size:12px">Whole dollars. {{resetNote}} The whole team's limit is in <a href="#" @click.prevent="memberCapOpen=false; orgTab='danger'">Team settings</a>.</p>
                    <p v-if="memberCapOverBalance" class="sub spend-warn" role="status" style="margin:-4px 0 8px;font-size:12px">⚠ {{money(memberCapDraftMicro)}} a day {{overBalanceWords(memberCapDraftMicro)}}. One member could {{ceilingUse()}} in a day.</p>
                    <p v-if="memberCapDraftMicro != null && spendCeiling != null && spendLimitedCount > 1 && memberCapDraftMicro * spendLimitedCount > spendCeiling.micro" class="spend-sum" style="margin:0 0 12px">With {{spendLimitedCount}} members and agents, the most they can spend together is {{money(memberCapDraftMicro * spendLimitedCount)}} a day. <template v-if="spendCeiling.team">The team's daily limit is {{money(spendCeiling.micro)}}, so the team stops there.</template><template v-else>Your balance is {{money(spendCeiling.micro)}}.</template></p>
                    <div style="display:flex;gap:8px;align-items:center">
                      <button class="btn primary" :disabled="memberCapBusy" @click="saveTeamSpend(false)">{{memberCapBusy?'Saving…':'Save'}}</button>
                      <button v-if="capCfg && capCfg.member_daily_spend_cap_micro != null" class="btn" :disabled="memberCapBusy" @click="saveTeamSpend(true)">Remove limit</button>
                    </div>
                    <div v-if="memberCapErr" class="banner" style="margin-top:12px">{{memberCapErr}}</div>
                  </div></div>
              </div>
              <div v-if="memberMenu" class="key-actions-menu" role="menu" :style="{top:memberMenu.top+'px',right:memberMenu.right+'px'}" @click.stop>
                <button role="menuitem" :disabled="!!credentialIssue" @click="askMember(memberMenu.m,'rotate')">Rotate token</button>
                <button class="danger" role="menuitem" :disabled="!!credentialIssue" @click="askMember(memberMenu.m,'revoke')">Revoke agent</button>
              </div>
              <div v-if="memberConfirm" class="scrim" role="dialog" aria-modal="true" aria-labelledby="member-confirm-title" v-dialog="() => { memberConfirm=null }" @click.self="memberConfirm=null">
                <div class="modal" style="width:min(470px,94vw);padding:18px 20px">
                  <h3 id="member-confirm-title" style="margin:0">{{memberConfirm.action==='rotate'?'Rotate the token of':memberConfirm.action==='revoke'?'Revoke':'Remove'}} “{{memberConfirm.m.is_agent?memberConfirm.m.name:memberConfirm.m.email}}”?</h3>
                  <p v-if="memberConfirm.action==='rotate'" class="sub" style="margin:12px 0 0">
                    <template v-if="memberConfirm.binding.state==='disabled'">The current key is disabled. The replacement will be active.</template>
                    <template v-else>Its current token will stop working immediately.</template>
                    The replacement will be shown once so you can update the agent.
                  </p>
                  <p v-else-if="memberConfirm.action==='revoke'" class="sub" style="margin:12px 0 0">This removes the agent from the team and revokes all its keys. Its Activity history remains; restoring it means creating and configuring it again.</p>
                  <p v-else class="sub" style="margin:12px 0 0">They lose access to this team and its balance. Their Activity history remains. You can invite them again later.</p>
                  <div class="row-actions" style="display:flex;justify-content:flex-end;margin-top:20px"><button class="btn sm" @click="memberConfirm=null">Cancel</button><button class="btn sm danger" @click="confirmMember">{{memberConfirm.action==='rotate'?'Rotate token':memberConfirm.action==='revoke'?'Revoke agent':'Remove member'}}</button></div>
                </div>
              </div>
              <div v-if="spendToast" class="app-toast" :class="'spend-toast-' + spendToast.kind" :role="spendToast.kind === 'bad' ? 'alert' : 'status'"><p>{{spendToast.text}}</p></div>
              <AccessDialogs />

              <div class="mt-head">
                <div><h2 class="team-title">Members</h2><p>People sign in. Agents call with their own token, limits and activity log.</p></div>
                <div class="mt-add">
                  <button v-if="!isPersonal(activeOrg)" class="btn" @click="openInvite()">＋ Add member</button>
                  <button class="btn primary" @click="openAddAgent()">＋ Add agent</button>
                </div>
              </div>
              <!-- The one-time code is not kept: it shows until dismissed or the roster reloads. -->
              <div v-if="lastInvite && !isPersonal(activeOrg)" class="mt-invite" role="status">
                <div><b>Invite sent to {{lastInvite.email}}</b><p>They join as {{lastInvite.role}}. They can sign in and accept it without a code, or use this one-time code.</p></div>
                <div class="mt-code"><code class="mono">{{lastInvite.code}}</code><button class="btn sm" @click="copy(lastInvite.code)">{{copied?'✓ copied':'Copy'}}</button><button class="btn sm" @click="lastInvite=null">Done</button></div>
              </div>

              <div class="mt-card">
              <table class="members-table">
                <tr><th>Member</th><th>Role</th><th class="mt-num"><span class="th-tip">Calls today <InfoTip title="Calls today" :text="TIPS.today + ' ' + resetNote" side="bottom" fixed /></span></th><th><span class="th-tip">Calls / day <InfoTip title="Calls / day" :text="TIPS.calls + ' ' + resetNote" side="bottom" fixed /></span></th><th><span class="th-tip">Spend / day <InfoTip title="Spend / day" :text="TIPS.spend + ' ' + resetNote" side="bottom" fixed><span v-if="spendSummary.count || spendSummary.open" class="spend-sum"><b>Today</b><template v-if="spendSummary.count"><span>Spent <b>{{money(spendSummary.spent)}}</b> of up to <b>{{money(spendSummary.cap)}}</b></span><span>{{spendSummary.count}} {{spendSummary.count===1?'member or agent':'members and agents'}} with a limit<template v-if="spendSummary.open"> · {{spendSummary.open}} with no limit</template></span></template><span v-else>{{spendSummary.open}} {{spendSummary.open===1?'member or agent has':'members and agents have'}} no limit</span></span></InfoTip><button v-if="capCfg" type="button" class="th-set" @click="openMemberCap" :title="TIPS.setAll">{{memberCapLabel}}</button></span></th><th><span class="th-tip">Tools <InfoTip title="Tools" :text="TIPS.tools" side="bottom" align="right" fixed /></span></th><th><span class="th-tip">Local run <InfoTip title="Local run" :text="TIPS.local" side="bottom" align="right" fixed /></span></th><th></th></tr>
                <!-- An empty roster under its header read as "no members" until the request answered. -->
                <tr v-if="!orgMembersLoaded"><td colspan="8" class="muted">Loading members…</td></tr>
                <template v-for="m in rosterMembers" :key="m.key">
                <tr v-if="m.is_observed">
                  <td><div class="mt-who"><span class="mt-sub" aria-hidden="true">↳</span><div><span class="mt-name">{{m.client}}</span> <span class="chip" title="Seen in this member's traffic. The runtime reports itself: attribution, not authentication.">detected</span>
                    <div class="mt-by">runs as {{short(m.member)}}, with their full access</div></div></div></td>
                  <td class="muted">—</td>
                  <td class="mt-num">{{m.used_today}}</td>
                  <td colspan="3" class="muted">{{m.calls_30d}} calls in 30 days · last seen {{when(m.last_seen)}}</td>
                  <td colspan="2" class="mt-act"><button class="btn sm" @click="promoteObserved(m)" title="Give this runtime its own token, limits, tool access and activity log">Scope this agent</button></td>
                </tr>
                <tr v-else>
                  <td>
                    <div v-if="m.is_agent" class="mt-who"><span class="mt-sub" aria-hidden="true">↳</span><div><span class="mt-name">{{m.name}}</span> <span class="chip" :title="m.email">agent</span>
                      <div class="mt-by">{{m.created_by?('owned by '+short(m.created_by)):'machine identity'}}</div></div></div>
                    <div v-else class="mt-who"><Avatar :src="m.avatar_url" :name="m.email" :size="26" round /><span class="mt-name">{{m.email}}</span></div>
                  </td>
                  <td>
                    <select v-if="isOwner" class="mt-in" :value="m.role" :aria-label="'Role of '+(m.is_agent?m.name:m.email)" @change="setRole(m,$event.target.value)">
                      <option v-for="r in ['viewer','member','admin','owner']" :key="r" :value="r">{{r}}</option>
                    </select>
                    <span v-else class="role" :class="m.role">{{m.role}}</span>
                  </td>
                  <td class="mt-num">{{m.used_today}}</td>
                  <td><input class="mt-in mt-cap" type="number" min="0" step="1" :value="capShown(m)" placeholder="No limit" @input="capDraft = { ...capDraft, [m.user_id]: $event.target.value }" @blur="saveCallCap(m,$event.target.value)" @keyup.enter="$event.target.blur()" :aria-label="'Calls per day for '+(m.email||m.name)" title="Calls + runs per day. Empty = no limit."/></td>
                  <td><div class="spend-pick">
                      <select class="mt-in" :value="spendMode(m)" @change="pickSpendMode(m,$event.target.value)" :aria-label="'Daily spend limit for '+(m.email||m.name)">
                        <option v-if="spendFollowsTeam(m)" value="team">{{spendDefaultLabel(m)}}</option>
                        <option value="none">No limit</option>
                        <option value="custom">Custom</option>
                      </select>
                      <span v-if="spendMode(m)==='custom'" class="spend-amt"><span class="muted">$</span><input :ref="'spend-'+m.user_id" class="mt-in" type="number" min="0" step="1" placeholder="50" :value="spendShown(m)" @input="spendDraft = { ...spendDraft, [m.user_id]: $event.target.value }" @blur="saveCustomSpend(m,$event.target.value)" @keyup.enter="$event.target.blur()" :aria-label="'Custom daily spend for '+(m.email||m.name)" title="Whole dollars per day. Saves when you press Enter or click away."/></span>
                    </div>
                    <div v-if="spendDraftOverBalance(m)" class="spend-warn-box" role="status">⚠ {{money(spendDraftOverBalance(m))}} a day {{overBalanceWords(spendDraftOverBalance(m))}}.</div>
                    <div v-if="spendUnsaved(m) || spendCustom[m.user_id]" class="spend-hint">Press Enter or click away to save</div>
                    <div v-if="m.effective_daily_spend_cap_micro!=null" class="mt-by">{{money(m.spent_today_micro||0)}} of {{money(m.effective_daily_spend_cap_micro)}} today</div></td>
                  <td>
                    <span v-if="m.role==='owner'" class="mt-all" title="The owner always has every tool">All</span>
                    <button v-else type="button" class="mt-tools" :data-access="m.user_id" aria-haspopup="dialog" :aria-label="'Edit tool access for '+(m.is_agent?m.name:m.email)+': '+accessSummary(m).label" @click="openAccess(m)" :title="accessSummary(m).title">{{accessSummary(m).label}}</button>
                  </td>
                  <td>
                    <input type="checkbox" role="switch" class="ta-sw" :checked="m.local_run_enabled" :disabled="m.role==='owner'" :aria-label="'Local run for '+(m.is_agent?m.name:m.email)"
                           :title="m.role==='owner'?'The owner may always run locally':(m.local_run_enabled?'Local runs are on. Click to turn them off.':'Local runs are off: server only')" @change="setLocalRun(m,$event.target.checked)"/>
                  </td>
                  <td class="mt-act">
                    <span v-if="m.is_agent" class="row-actions"><button class="btn sm" @click="showAgentSetup(m)" title="how to give this agent its identity">Setup</button><button class="btn sm ico" aria-haspopup="menu" :aria-expanded="!!memberMenu && memberMenu.m.user_id===m.user_id" :aria-label="'More actions for '+m.name" @click.stop="toggleMemberMenu(m,$event)">⋮</button></span>
                    <button v-else-if="m.role!=='owner'" class="btn sm" @click="askMember(m,'remove')">Remove</button>
                  </td>
                </tr>
                </template>
              </table>
              </div>

              <template v-if="orgInvites.length && !isPersonal(activeOrg)">
                <div class="mt-head"><div><h2 class="team-title">Pending invites</h2></div></div>
                <div class="mt-card">
                <table class="members-table">
                  <tr><th>Email</th><th>Role</th><th>Invited by</th><th>Expires</th><th></th></tr>
                  <tr v-for="inv in orgInvites" :key="inv.id">
                    <td>{{inv.email}}</td><td><span class="role" :class="inv.role">{{inv.role}}</span></td>
                    <td class="muted">{{short(inv.invited_by)}}</td><td class="muted">{{inv.expires_at?until(inv.expires_at):'never'}}</td>
                    <td class="mt-act"><button class="btn sm" @click="revokeInvite(inv)">Revoke</button></td>
                  </tr>
                </table>
                </div>
              </template>
            </template>

            <!-- API KEYS tab. Members see their own keys; admins see the full team inventory. -->
            <template v-if="orgTab==='keys'">
              <h2 class="team-title">API keys</h2>
              <p class="team-description">Each key uses the permissions, limits and billing of its assigned member or agent.</p>
              <div v-if="keyErr" class="banner">{{keyErr}}</div>
              <div v-if="keyMsg" class="tut-notice" style="margin-bottom:12px;display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
                <span>{{keyMsg.text}}</span><span style="white-space:nowrap"><button v-if="keyMsg.agent" class="btn sm" @click="orgTab='members'; keyMsg=null">Open Members</button><button class="btn sm ico" @click="keyMsg=null" aria-label="Dismiss">✕</button></span>
              </div>
              <div v-if="newApiKey" class="card" style="border-color:var(--accent);margin-bottom:16px">
                <div class="lbl"><template v-if="newApiKey.kind==='default_human'">Default key rotated — copy the new key</template><template v-else-if="newApiKey.assigned_type==='agent'">New key for {{newApiKey.assigned_name}}</template><template v-else>{{newApiKey.name}} — copy it now</template></div>
                <p v-if="newApiKey.kind==='default_human'" class="tut-notice" style="margin:2px 0 10px"><b>The previous key stopped working immediately.</b> Update every CLI, MCP installation, or other client using this team's Default key.</p>
                <p v-if="newApiKey.assigned_type==='agent' && newApiKey.rotated" class="tut-notice" style="margin:2px 0 10px"><b>The previous key stopped working immediately and is now hidden from this list.</b> Update {{newApiKey.assigned_name}} everywhere it runs before closing this card.</p>
                <p class="sub" style="margin:2px 0 10px"><template v-if="newApiKey.kind==='default_human'">This team-specific key remains revealable on Getting Started.</template><template v-else>The server stores only its hash. Save the full key before closing this card or browser tab.<template v-if="newApiKey.assigned_type==='agent'"> Anyone holding it can act as {{newApiKey.assigned_name}}, so keep it in an environment variable or secret manager — never commit or share it.</template></template></p>
                <div class="field"><input :value="newApiKey.secret" readonly class="mono" @focus="$event.target.select()"/><button class="btn primary" @click="copy(newApiKey.secret,'managedkey')">{{copied==='managedkey'?'Copied':'Copy'}}</button><button class="btn" @click="dismissCredentialIssue">{{newApiKey.assigned_type==='agent'?'I’ve updated '+newApiKey.assigned_name:'Done'}}</button></div>
                <p v-if="newApiKey.kind==='default_human'" class="sub" style="margin:6px 0 0;font-size:11.5px">CLI users can run <code>treg login</code> again to save the new key. Update MCP and other clients manually.</p>
                <template v-if="newApiKey.assigned_type==='agent'">
                  <p class="sub" style="margin:6px 0 0"><span v-if="agentConnected" class="chip ok">✓ connected — {{newApiKey.assigned_name}} called in as itself</span><span v-else class="muted">waiting for its first check-in…</span></p>
                  <div class="tabs" style="margin:14px 0 8px"><button :class="{active:agentSnip==='prompt'}" @click="agentSnip='prompt'">Give it to your agent</button><button :class="{active:agentSnip==='env'}" @click="agentSnip='env'">Environment</button></div>
                  <div class="lc-codewrap"><button class="lc-cp" @click="copy(agentSnippet,'agentsnip')">{{copied==='agentsnip'?'✓ copied':'copy'}}</button><pre style="max-height:220px;overflow:auto">{{agentSnippet}}</pre></div>
                  <p class="sub" style="margin:6px 0 0;font-size:11.5px">Replace <code>TREG_TOKEN</code> in every environment, CI secret, secret manager, or agent config where {{newApiKey.assigned_name}} runs.</p>
                </template>
              </div>
              <div v-if="activeRole!=='viewer'" class="field team-create"><input v-model="keyName" aria-label="New key name" :class="{'field-invalid':keyNameInvalid}" :aria-invalid="keyNameInvalid" placeholder="New key name" maxlength="80" @input="keyNameInvalid=false" @keyup.enter="createApiKey"/><button class="btn primary" :disabled="keyBusy||!!credentialIssue" @click="createApiKey">{{keyBusy?'…':'Create key'}}</button></div>
              <template v-for="group in apiKeyGroups" :key="group.identity">
                <h3 class="key-owner">{{group.name}} <span class="chip">{{group.type}}</span><span v-if="group.type==='agent' && group.name!==group.identity" class="muted mono" style="margin-left:8px;text-transform:none">{{group.identity}}</span></h3>
                <table class="key-table key-list"><tr><th>Key</th><th>Status</th><th style="text-align:right" title="Billed charges in the last 30 days (UTC), from the ledger">Spent last 30 days</th><th>Created</th><th>Last used</th><th></th></tr>
                  <tr v-for="k in group.rows" :key="k.id">
                    <td class="key-identity"><input v-if="editKey===k.id" v-model="editKeyName" maxlength="80" class="msel" @keyup.enter="renameApiKey(k)"/><template v-else><div class="key-primary"><span v-if="group.type==='human' && k.assigned_type==='agent'" class="muted" aria-hidden="true">↳</span><b>{{group.type==='human' && k.assigned_type==='agent'?k.assigned_name:k.name}}</b><span class="chip">{{keyKind(k.kind)}}</span></div><div class="key-meta mono">{{maskedKey(k)}}</div></template>
                    </td>
                    <td><span class="badge" :class="k.state==='active'?'ok':'invalid'">{{k.state}}</span></td>
                    <td class="key-spend" data-label="Spent last 30 days"><Money v-if="keySpend(k)" :micro="keySpend(k).spent_micro" /><span v-else-if="apiKeySpend && !apiKeySpend.ready" class="muted" title="Spend history is being prepared. It will appear here within a few days.">Preparing…</span><span v-else class="muted">–</span></td>
                    <td class="muted" data-label="Created">{{k.created_at?when(k.created_at):'Unknown'}}</td><td class="muted" data-label="Last used">{{k.last_used_at?when(k.last_used_at):'Never'}}</td>
                    <td style="text-align:right;white-space:nowrap"><span v-if="editKey===k.id" class="row-actions"><button class="btn sm primary" @click="renameApiKey(k)">Save</button><button class="btn sm" @click="editKey=null">Cancel</button></span><span v-else class="row-actions">
                      <button class="btn sm" @click="showKeyActivity(k)">Activity</button><button v-if="canRotateKey(k)" class="btn sm" :disabled="!!credentialIssue" @click="requestKeyAction(k,'rotate')">Rotate</button><button v-if="keyHasMore(k)" class="btn sm ico" aria-haspopup="menu" :aria-expanded="keyMenu&&keyMenu.key.id===k.id" :aria-label="'More actions for '+k.name" @click.stop="toggleKeyMenu(k,$event)">⋮</button>
                    </span></td>
                  </tr>
                </table>
              </template>
              <template v-if="apiKeySpend && apiKeySpend.ready && apiKeySpend.unattributed && apiKeySpend.unattributed.spent_micro && apiKeys.length">
                <div class="lbl" style="margin-top:16px">{{NO_KEY.title}} <InfoTip :title="NO_KEY.title" :text="NO_KEY.text" /></div>
                <table class="key-table"><tr><td class="key-identity"><span class="muted">Charges on calls made without an API key</span></td><td class="key-spend"><Money :micro="apiKeySpend.unattributed.spent_micro" /></td></tr></table>
              </template>
              <p v-if="apiKeySpend && !apiKeySpend.ready && apiKeys.length" class="sub">Spend history is being prepared. It will appear here within a few days.</p>
              <p v-if="!keyBusy && !apiKeys.length" class="sub">No keys are available.</p>
            </template>

            <!-- BILLING. Balance + top-ups + auto top-up for the ACTIVE team. Admin-gated like the
                 rest of the team tabs. Hidden entirely when the deployment has no Stripe key
                 (self-hosters don't sell balance) - `billing.configured` says so. -->
            <template v-if="canAdmin && orgTab==='billing'">
              <div v-if="billing" style="margin-top:4px">
                <div class="card" style="padding:16px">
                  <div style="display:flex;gap:12px;align-items:flex-start;flex-wrap:wrap">
                    <div style="flex:1;min-width:220px">
                      <h2 class="team-title">Balance</h2>
                      <div style="font-size:28px;font-weight:700;color:var(--accent);font-family:var(--mono)">{{money(billing.balance_micro)}}</div>
                    </div>
                    <!-- Stripe's hosted portal: card, billing address, tax ID and the invoice archive.
                         Hidden until the team has a Stripe customer, which its first payment creates. -->
                    <button v-if="billing.portal" class="btn sm" :disabled="billingBusy" @click="openPortal()"
                            title="Update your card, billing address and tax ID, and download past invoices">
                      {{billingBusy?'Opening…':'Manage billing'}}
                    </button>
                  </div>
                  <p v-if="!billing.configured" class="sub" style="margin:12px 0 0">Top-ups aren't configured on this deployment.</p>

                  <template v-if="billing.configured">
                    <div style="margin-top:12px">
                      <!-- A team that arrived through someone's link does not know a bonus exists.
                           This is the one screen where saying so changes what they do, and the
                           MINIMUM is the part that matters: the first preset ($5) is below it, so
                           without this the most-clicked button silently forfeits the reward. -->
                      <div v-if="billing.referral_offer" style="margin-top:8px;padding:9px 12px;font-size:12.5px;
                           border:1px solid var(--green);border-radius:8px;
                           background:color-mix(in srgb,var(--green) 12%,transparent)">
                        <!-- The referrer is MASKED (`j•••@domain`): a referral link is public, so
                             the full address would be published to every stranger who signs up
                             through an influencer's link. The domain is what a real friend
                             recognises. Falls back to "to treg" if we somehow have no address. -->
                        You were invited
                        <template v-if="billing.referral_offer.referrer_masked">by
                          <b>{{billing.referral_offer.referrer_masked}}</b></template>
                        <template v-else>to treg</template>
                        — add
                        <!-- Once they have paid something, ask for the REMAINDER. Repeating the
                             full amount reads as though the money they already added did not
                             count, and it does: the threshold is cumulative. -->
                        <b>{{money(billing.referral_offer.remaining_micro)}}</b>
                        <template v-if="billing.referral_offer.topped_up_micro"> more</template>
                        <template v-else> or more</template>
                        <!-- "straight away" is load-bearing. The referee has no Referrals page, so
                             the balance is their ONLY feedback; promising a bonus without saying
                             when is what made a correct payout look like a failure. -->
                        and we'll add <b>{{money(billing.referral_offer.referred_micro)}}</b> to your
                        balance <b>straight away</b>. They get
                        {{money(billing.referral_offer.referrer_micro)}} after
                        {{billing.referral_offer.hold_days}} days.
                      </div>
                      <!-- The amounts live in a modal (openTopup), not inline: choosing a size,
                           seeing the bonus it earns and deciding on auto top-up are one decision,
                           and the mandate text has to sit next to the Pay button it authorizes. -->
                      <button class="btn primary" :disabled="billingBusy" @click="openTopup()">Top up</button>
                    </div>

                    <!-- `no_card` is not a failure: consent was recorded (usually from the top-up
                         modal) and the policy arms itself when a payment saves a card. Showing it in
                         the red "switched itself off" banner made an abandoned Checkout look broken. -->
                    <p v-if="billing.autotopup.disabled_reason==='no_card'" class="sub" style="margin:14px 0 0">
                      Auto top-up is set up and will switch on as soon as a top-up saves a card. Until then, calls stop when the balance runs out.
                    </p>
                    <p v-else-if="billing.autotopup.disabled_reason==='payment_refunded'" class="sub" style="margin:14px 0 0">
                      Auto top-up is off because a top-up was refunded and its unspent credit removed. Switch it back on below when you want refills to resume.
                    </p>
                    <div v-else-if="billing.autotopup.disabled_reason" class="banner"
                         :class="{'auth-warning':billing.autotopup.disabled_reason==='authentication_required'}"
                         style="margin:14px 0 0">
                      <template v-if="billing.autotopup.disabled_reason==='stripe_unconfirmed'">
                        Auto top-up paused because we could not confirm a Stripe payment. Calls may stop when the balance runs out. Check billing history and contact support before turning it back on.
                      </template>
                      <template v-else-if="billing.autotopup.disabled_reason==='authentication_required'">
                        Your bank needs you to verify a payment. We cancelled the attempted auto top-up. Make a manual top-up to verify with your bank; auto top-up will turn back on after it succeeds.
                        <button class="btn primary" style="margin-left:10px" :disabled="billingBusy" @click="openTopup()">Make a manual top-up</button>
                      </template>
                      <template v-else>
                        {{billing.autotopup.disabled_message||'Auto top-up was switched off after a payment problem.'}} Once the balance runs out, calls will fail until it's funded.
                        <button v-if="billing.portal" class="btn primary" style="margin-left:10px" :disabled="billingBusy" @click="openPortal()">Update card</button>
                        <button class="btn" style="margin-left:10px" :disabled="billingBusy" @click="openTopup()">Make a manual top-up</button>
                      </template>
                    </div>
                    <div v-else-if="billing.autotopup.enabled&&billing.autotopup.cap_reached" class="banner" style="margin:14px 0 0">
                      The next auto top-up would pass this month's {{money(billing.autotopup.monthly_cap_micro)}} limit, so none runs until the 1st (UTC). Until then, calls stop when the balance runs out.
                      <button class="btn primary" style="margin-left:10px" :disabled="billingBusy" @click="openTopup()">Make a manual top-up</button>
                    </div>
                    <div style="margin-top:16px;border-top:1px solid var(--line);padding-top:14px">
                      <label style="display:flex;gap:10px;align-items:center;cursor:pointer">
                        <span class="tswitch"><input type="checkbox" :checked="billing.autotopup.enabled||autoOpen" :disabled="billingBusy" @change="autoToggled"/><span class="knob"></span></span>
                        <span class="lbl" style="margin:0">Auto top-up</span>
                        <span v-if="billing.card_on_file" class="sub saved-card-label">
                          <svg class="saved-card-check" viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="m4 10 4 4 8-8" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
                          <span>Card saved with</span>
                          <img class="stripe-wordmark stripe-wordmark-slate" :src="stripeSlate" alt="Stripe">
                          <img class="stripe-wordmark stripe-wordmark-white" :src="stripeWhite" alt="Stripe">
                        </span>
                      </label>
                      <p class="sub" style="margin:8px 0 0">
                        <template v-if="billing.autotopup.enabled">On - we add {{money(billing.autotopup.amount_micro)}}<span v-if="tierBonus(billing.autotopup.amount_micro/1e6)" style="color:var(--green)"> + {{money(tierBonus(billing.autotopup.amount_micro/1e6))}} bonus</span> whenever the balance drops below {{money(billing.autotopup.threshold_micro)}}, up to {{billing.autotopup.per_hour}} times per hour. This month: {{money(billing.autotopup.month_spend_micro)}}<template v-if="billing.autotopup.monthly_cap_micro"> of the {{money(billing.autotopup.monthly_cap_micro)}} monthly limit</template><template v-else>, no monthly limit</template>.
                          <a href="#" @click.prevent="autoOpen=!autoOpen;autoConsent=false;autoErr=''">{{autoOpen?'Cancel':'Edit'}}</a></template>
                        <template v-else>Keep agents running without watching the balance. We charge your saved card only when it dips below your threshold.<template v-if="maxBonusPct"> Bigger refills earn bonus credit, up to +{{maxBonusPct}}% on every refill.</template></template>
                      </p>
                      <p v-if="billing.autotopup.enabled&&!autoOpen&&nextBonusTier(billing.autotopup.amount_micro/1e6)" class="sub" style="margin:4px 0 0">
                        Refill <b>${{nextBonusTier(billing.autotopup.amount_micro/1e6).usd}}</b> or more to earn <span style="color:var(--green)">+{{nextBonusTier(billing.autotopup.amount_micro/1e6).pct}}% bonus</span> on every refill.
                        <a href="#" @click.prevent="autoOpen=true;autoConsent=false">Change amount</a>
                      </p>
                      <!-- The same panel edits a running policy (Edit link above) and arms a new one:
                           either way the numbers change, so the mandate is re-agreed and re-stamped. -->
                      <div v-if="autoOpen" style="margin-top:12px;background:var(--panel2);border:1px solid var(--line);border-radius:var(--rb);padding:12px 14px;max-width:560px">
                        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                          <span class="sub" style="margin:0">Add $</span>
                          <input class="msel" style="width:70px" type="number" :min="billing.topup.min_usd" v-model.number="autoAmount" :aria-invalid="!!autoAmountErr"/>
                          <span class="sub" style="margin:0">when the balance drops below $</span>
                          <input class="msel" style="width:70px" type="number" min="5" v-model.number="autoThreshold"/>
                          <span class="sub" style="margin:0">, up to</span>
                          <input class="msel" style="width:56px" type="number" min="1" max="60" v-model.number="autoPerHour"/>
                          <span class="sub" style="margin:0">times per hour</span>
                        </div>
                        <p v-if="autoAmountErr||autoErr" class="sub" role="alert" style="color:var(--red);margin:6px 0 0">{{autoAmountErr||autoErr}}</p>
                        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px">
                          <span class="sub" style="margin:0">Monthly limit: $</span>
                          <input class="msel" style="width:90px" type="number" min="0" v-model.number="autoMonthlyCap" placeholder="none"/>
                          <span class="sub" style="margin:0;color:var(--muted)">(optional; empty or 0 = no limit)</span>
                        </div>
                        <p class="sub" style="margin:8px 0 0">
                          <template v-if="tierBonus(autoAmount)">Each refill adds <b>{{money(autoAmount*1e6+tierBonus(autoAmount))}}</b> ({{money(autoAmount*1e6)}} + <span style="color:var(--green)">{{money(tierBonus(autoAmount))}} bonus</span>).</template>
                          <template v-if="nextBonusTier(autoAmount)"> Refill <a href="#" @click.prevent="autoAmount=nextBonusTier(autoAmount).usd;autoConsent=false">${{nextBonusTier(autoAmount).usd}}</a> or more for <span style="color:var(--green)">+{{nextBonusTier(autoAmount).pct}}% bonus</span> on every refill.</template>
                        </p>
                        <label style="display:flex;gap:8px;align-items:flex-start;margin-top:12px;cursor:pointer">
                          <input type="checkbox" v-model="autoConsent" style="margin-top:3px"/>
                          <!-- The mandate text. Not decoration: an off-session charge with no recorded
                               agreement to THESE numbers is an unauthorized charge under PSD2/SCA. -->
                          <span class="sub" style="margin:0">I authorize treg to charge my saved card ${{autoAmount}} automatically whenever my balance drops below ${{autoThreshold}}, up to {{autoPerHour}} times per hour. Cancel any time.</span>
                        </label>
                        <div style="margin-top:12px">
                          <button class="btn primary" :disabled="!autoConsent||billingBusy||!!autoAmountErr" @click="setAuto(true)">{{billingBusy?'…':(billing.autotopup.enabled?'Save':'Turn on auto top-up')}}</button>
                        </div>
                      </div>
                    </div>
                  </template>

                  <!-- From our own ledger, so it shows without Stripe too. -->
                  <div v-if="bhist.credits.length" style="margin-top:16px;border-top:1px solid var(--line);padding-top:14px">
                    <h2 class="team-title">Credits from treg</h2>
                    <DataTable :columns="CREDIT_COLUMNS" :rows="bhist.credits" :row-key="c => String(c.id)" style="max-width:760px;margin-top:4px">
                      <template #cell-date="{ row: c }">{{bhistDate(c.created_at)}}</template>
                      <template #cell-amount="{ row: c }"><span class="mono" style="color:var(--green)">+{{money(c.amount_micro)}}</span></template>
                      <template #cell-note="{ row: c }"><span class="muted">{{c.note}}</span></template>
                    </DataTable>
                  </div>

                  <template v-if="billing.configured">
                    <div style="margin-top:16px;border-top:1px solid var(--line);padding-top:14px">
                      <h2 class="team-title">Payment history</h2>
                      <p class="sub" style="margin:8px 0 0">Top-ups add to your tool balance. SSO subscriptions are billed separately.</p>
                      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:12px" role="group" aria-label="Filter payments">
                        <button v-for="filter in [{id:'all',label:'All'},{id:'manual',label:'Manual top-ups'},{id:'auto',label:'Auto top-ups'},{id:'subscription',label:'Subscriptions'}]"
                                :key="filter.id" class="btn sm" :class="{primary:bhistFilter===filter.id}"
                                :aria-pressed="bhistFilter===filter.id" @click="setBillingHistoryFilter(filter.id)">{{filter.label}}</button>
                      </div>
                      <p v-if="bhist.loading" class="sub" style="margin:8px 0 0">Loading…</p>
                      <p v-else-if="bhist.error" class="sub" style="margin:8px 0 0">Could not load payment history. <button class="btn sm" @click="loadBillingHistory()">Try again</button></p>
                      <p v-else-if="!bhist.items.length" class="sub" style="margin:8px 0 0">No payments in this category yet.</p>
                      <template v-else>
                        <!-- Top-up amounts come from our ledger; subscription invoices come from Stripe. -->
                        <div style="overflow-x:auto">
                        <table style="width:100%;min-width:440px;max-width:700px;margin-top:8px;border-collapse:collapse">
                          <thead><tr class="sub" style="text-align:left">
                            <th scope="col" style="padding:8px 10px 8px 0;font-weight:500">Date</th>
                            <th scope="col" style="padding:8px 10px 8px 0;font-weight:500">Amount</th>
                            <th scope="col" style="padding:8px 10px 8px 0;font-weight:500">Payment</th>
                            <th scope="col" style="padding:8px 0;text-align:right;font-weight:500">Documents</th>
                          </tr></thead>
                          <tbody>
                          <tr v-for="i in bhist.items" :key="i.id" style="border-top:1px solid var(--line)">
                            <td style="padding:8px 10px 8px 0;white-space:nowrap">{{bhistDate(i.created_at)}}</td>
                            <td style="padding:8px 10px 8px 0;font-family:var(--mono);white-space:nowrap">{{money(i.amount_micro)}}</td>
                            <td style="padding:8px 10px 8px 0;white-space:nowrap" class="sub">
                              {{i.kind==='subscription'?'SSO subscription':i.kind==='auto'?'Auto top-up':'Manual top-up'}} ·
                              <span v-if="i.refunded_micro&&i.refunded_micro>=i.amount_micro">Refunded</span>
                              <span v-else :style="i.status==='paid'?'color:var(--green)':''">{{i.status==='paid'?'Paid':i.status==='open'?'Payment due':i.status||'Pending'}}</span>
                              <span v-if="i.kind==='subscription'&&i.number" class="muted"> · {{i.number}}</span>
                              <span v-if="i.bonus_micro&&!(i.refunded_micro>=i.amount_micro)" style="color:var(--green)"> +{{money(i.bonus_micro)}} bonus</span>
                              <span v-if="i.refunded_micro&&i.refunded_micro<i.amount_micro"> · Refunded {{money(i.refunded_micro)}}</span>
                            </td>
                            <td style="padding:8px 0;text-align:right;white-space:nowrap">
                              <a v-if="i.invoice_pdf||i.hosted_invoice_url" :href="i.invoice_pdf||i.hosted_invoice_url" target="_blank" rel="noopener">Invoice</a>
                              <span v-if="(i.invoice_pdf||i.hosted_invoice_url)&&i.receipt_url" class="muted"> · </span>
                              <a v-if="i.receipt_url" :href="i.receipt_url" target="_blank" rel="noopener">Receipt</a>
                              <span v-if="!(i.invoice_pdf||i.hosted_invoice_url||i.receipt_url)" class="muted">—</span>
                            </td>
                          </tr>
                          </tbody>
                        </table>
                        </div>
                      </template>
                      <p v-if="!bhist.ok && bhist.items.length" class="sub" style="margin:8px 0 0">Some top-up document links are temporarily unavailable; the top-up amounts are correct. Try again or use <b>Manage billing</b>.</p>
                      <p v-if="!bhist.invoicesOk" class="sub" style="margin:8px 0 0">Subscription invoices are temporarily unavailable. <button class="btn sm" @click="loadBillingHistory()">Try again</button></p>
                      <div v-if="!bhist.error && (bhistPage>0 || bhist.nextCursor)" style="display:flex;justify-content:flex-end;gap:8px;align-items:center;margin-top:14px">
                        <button class="btn sm" :disabled="bhistPage===0||bhist.loading" @click="previousBillingHistoryPage()">Previous</button>
                        <span class="sub" style="margin:0">Page {{bhistPage+1}}</span>
                        <button class="btn sm" :disabled="!bhist.nextCursor||bhist.loading" @click="nextBillingHistoryPage()">Next</button>
                      </div>
                    </div>
                  </template>

                </div>
              </div>
              <p v-else class="sub">Loading…</p>
            </template>

            <template v-if="canAdmin && orgTab==='projects'">
              <h2 class="team-title">Projects</h2>
              <p class="team-description">Group tools by project to control which members and agents can use them. Tools outside a project are visible to everyone. Secrets are shared across projects.</p>
              <div class="field team-create">
                <input v-model="projectName" aria-label="Project name" placeholder="New project name" @keyup.enter="createProject"/>
                <button class="btn primary" @click="createProject" :disabled="projBusy">{{projBusy?'…':'Add project'}}</button>
              </div>
              <p v-if="!orgMembersLoaded" class="team-empty" role="status">Loading projects…</p>
              <p v-else-if="!projects.length" class="team-empty">No projects yet. All tools are available team-wide.</p>
              <table v-else style="margin-top:8px">
                <tr><th>Project</th><th>Slug</th><th style="text-align:right">Tools</th><th></th></tr>
                <template v-for="p in projects" :key="p.id">
                <tr>
                  <td><b>{{p.name}}</b></td>
                  <td class="muted" style="font-family:var(--mono);font-size:12px">{{p.slug}}</td>
                  <td style="text-align:right">
                    <button class="btn sm" :class="{active:editProj===p.id}" @click="openProjTools(p)">{{p.tool_count}} tool{{p.tool_count===1?'':'s'}} ▾</button>
                  </td>
                  <td style="text-align:right">
                    <button class="btn sm" :class="{danger:confirmProj===p.id}" @click="deleteProject(p)" :title="'its '+p.tool_count+' tool(s) become team-wide — they are not deleted'">{{confirmProj===p.id?'Confirm delete':'Delete'}}</button>
                  </td>
                </tr>
                <tr v-if="editProj===p.id">
                  <td colspan="4" style="background:color-mix(in srgb,var(--accent) 5%,transparent)">
                    <div style="padding:6px 2px">
                      <div class="sub" style="margin-bottom:6px">Tools in <b>{{p.name}}</b> — check to add, uncheck to make team-wide again. Checking a tool that lives in another project moves it here.</div>
                      <div v-if="!tools.length" class="muted" style="font-size:12px">No tools registered yet.</div>
                      <div style="display:flex;flex-wrap:wrap;gap:6px 16px">
                        <label v-for="t in tools" :key="t.id" class="tgl" style="min-width:190px">
                          <input type="checkbox" v-model="projToolDraft[t.id]"/><span>{{t.name}}</span>
                          <span v-if="t.project_id && t.project_id!==p.id" class="chip" style="margin-left:4px" :title="'currently in '+projName(t.project_id)">{{projName(t.project_id)}}</span>
                        </label>
                      </div>
                      <div style="margin-top:10px;display:flex;gap:8px">
                        <button class="btn sm primary" @click="saveProjTools(p)" :disabled="projToolBusy">{{projToolBusy?'…':'Save'}}</button>
                        <button class="btn sm" @click="editProj=null">Cancel</button>
                      </div>
                    </div>
                  </td>
                </tr>
                </template>
              </table>

            </template>

            <!-- POLICY tab -->
            <template v-if="canAdmin && orgTab==='policy'">
              <h2 class="team-title">Block rules</h2>
              <p class="team-description">Set a host, path prefix or method to block matching calls and runs. Blank fields match any value. Team-wide rules include owners.</p>
              <div class="policy-fields">
                <label>Host<input v-model="denyForm.host" placeholder="api.example.com"/></label>
                <label>Path prefix<input v-model="denyForm.path_prefix" placeholder="/admin"/></label>
                <label>Method<select v-model="denyForm.method"><option value="">Any method</option><option>GET</option><option>POST</option><option>PUT</option><option>PATCH</option><option>DELETE</option></select></label>
                <label>Applies to
                  <select v-model="denyForm.user_id">
                    <option :value="null">Whole team</option>
                    <option v-for="m in rosterMembers.filter(x=>!x.is_observed)" :key="m.user_id" :value="m.user_id">{{m.is_agent?('agent: '+(m.name||m.email)):m.email}}</option>
                  </select>
                </label>
                <label v-if="projects.length" class="policy-project">Project
                  <select v-model="denyForm.project_id">
                    <option :value="null">Any project</option>
                    <option v-for="p in projects" :key="p.id" :value="p.id">{{p.name}}</option>
                  </select>
                </label>
                <label class="policy-reason">Reason<input v-model="denyForm.note" placeholder="Shown when the call is blocked"/></label>
                <button class="btn primary" @click="addDeny" :disabled="denyBusy">{{denyBusy?'…':'Block'}}</button>
              </div>
              <p v-if="!orgMembersLoaded" class="team-empty" role="status">Loading rules…</p>
              <p v-else-if="!denyRules.length" class="team-empty">No block rules for this team.</p>
              <table v-else style="margin-top:8px">
                <tr><th>Method</th><th>Host</th><th>Path</th><th>Applies to</th><th v-if="projects.length">Project</th><th>Note</th><th></th></tr>
                <tr v-for="r in denyRules" :key="r.id">
                  <td><span class="chip">{{r.method||'any'}}</span></td>
                  <td style="font-family:var(--mono);font-size:12px">{{r.host||'any'}}</td>
                  <td style="font-family:var(--mono);font-size:12px">{{r.path_prefix||'any'}}</td>
                  <td>{{r.scope==='org'?'whole team':(denyWho(r.user_id))}}</td>
                  <td v-if="projects.length">{{r.project_id?projName(r.project_id):'any'}}</td>
                  <td class="muted" style="font-size:12px">{{r.note}}</td>
                  <td style="text-align:right"><button class="btn sm" :class="{danger:confirmDeny===r.id}" @click="removeDeny(r)">{{confirmDeny===r.id?'Confirm remove':'Remove'}}</button></td>
                </tr>
              </table>

              <!-- Tool-level argv blocks — the OTHER deny layer, surfaced read-only so the whole
                   "what is blocked" picture lives on one screen. -->
              <template v-if="cliDeny.length">
                <h2 class="team-title" style="margin-top:28px">Per-tool CLI blocks <span class="chip">read-only</span></h2>
                <p class="sub" style="margin:-2px 0 8px;font-size:12px">treg blocks at three layers: the rules above (HTTP host/path/method, this team's policy), these per-tool argument patterns (from the skill's <span class="mono">treg.json</span> or the treg catalog — edit them there), and the OS sandbox around isolated local runs.</p>
                <table>
                  <tr><th>Tool</th><th>Blocked argument patterns</th></tr>
                  <tr v-for="t in cliDeny" :key="t.tool">
                    <td><b>{{t.tool}}</b><span v-if="!t.enabled" class="chip" style="margin-left:6px" title="local runs for this tool are not enabled">off</span></td>
                    <td><span v-for="pat in t.patterns" :key="pat.pattern" class="chip" style="margin:2px 6px 2px 0;font-family:var(--mono);font-size:11px" :title="pat.source==='skill'?'from this skill\'s treg.json':'from the treg catalog defaults'">{{pat.pattern}}<span class="muted" style="margin-left:4px">· {{pat.source}}</span></span></td>
                  </tr>
                </table>
              </template>
            </template>

            <!-- SHOWCASE: the team's apps on the public showcase (apply, edit, withdraw) -->
            <TeamShowcase v-if="canAdmin && orgTab==='showcase'" />

            <!-- MANAGED AUTH: the end users' own accounts, and the team's rules for them -->
            <ManagedAuth v-if="orgTab==='auth'" />

            <!-- Visible to every role: leaving a team is self-service. -->
            <TeamSettings v-if="orgTab==='danger'" />
  </template>
</div>
</template>

<style>
.team-header { display:flex; align-items:center; gap:12px; overflow-wrap:anywhere; }
.team-header :is(.role,.chip) { margin-left:6px; vertical-align:middle; font:500 12px var(--sans); text-transform:none; letter-spacing:0; color:var(--muted); }
.team-header .btn { margin-top:8px; }
.team-title { margin:0; font:600 17px/24px var(--sans); letter-spacing:-.2px; }
.team-description { max-width:78ch; margin:5px 0 18px; font:14px/1.55 var(--sans); color:var(--muted); }
.team-create { max-width:620px; gap:10px; margin:0 0 24px; }
.team-create .btn,.policy-fields .btn { min-height:40px; font-size:13px; padding:0 16px; }
.team-empty { margin:20px 0; font-size:14px; color:var(--muted); }
.key-owner { display:flex; align-items:center; gap:8px; flex-wrap:wrap; overflow-wrap:anywhere; font-size:14px; font-weight:550; margin:24px 0 10px; }
.key-list { margin-bottom:12px; }
.key-list th { font-size:12px; }
.policy-fields { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)) 150px; gap:16px; align-items:end; max-width:860px; background:var(--surface); padding:22px; border:1px solid var(--line); border-radius:var(--r); }
.policy-fields label { display:grid; gap:6px; font-size:13px; font-weight:550; min-width:0; }
.policy-fields :is(input,select) { min-width:0; width:100%; height:40px; padding:0 10px; text-overflow:ellipsis; border:1px solid var(--line2); border-radius:9px; background:var(--surface); color:var(--ink); font:14px var(--sans); }
.policy-fields .btn { grid-column:-2; }
@media(min-width:761px) { .policy-project + .policy-reason { grid-column:span 2; } }
@media(max-width:760px) {
  .policy-fields { grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:12px; padding:16px; }
  .policy-project,.policy-reason,.policy-fields .btn { grid-column:1/-1; }
  .team-create .btn,.policy-fields .btn,.policy-fields :is(input,select) { min-height:44px; }
  .key-list tr:first-child { display:block; height:0; overflow:hidden; }
  .key-list th { padding:0; }
  .key-list tr:not(:first-child) { display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:center; gap:10px; padding:16px; border-bottom:1px solid var(--line); }
  .key-list tr:last-child { border-bottom:0; }
  .key-list tr td { padding:0; border:0; min-width:0; }
  .key-list .key-identity { min-width:0; white-space:normal; overflow-wrap:anywhere; }
  .key-list .key-primary { flex-wrap:wrap; white-space:normal; }
  .key-list .key-identity input { width:100%; }
  .key-list td[data-label] { grid-column:1/-1; display:flex; justify-content:space-between; gap:8px; }
  .key-list td[data-label]::before { content:attr(data-label); color:var(--muted); }
  .key-list td:last-child { grid-column:1/-1; width:auto; padding-top:4px; }
  .key-list .row-actions .btn { min-height:38px; }
}
.mt-head { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px 20px; margin:22px 0 12px; }

.mt-head p { margin:2px 0 0; color:var(--muted); font-size:13px; }
.mt-add { display:flex; flex-wrap:wrap; gap:8px; }
.mt-card { border:1px solid var(--line); border-radius:var(--r); background:var(--surface); }
.members-table { overflow:visible; border:0; border-radius:0; background:none; font-size:13px; }
.members-table :is(th,td) { padding:12px 10px; vertical-align:middle; }
.members-table .chip { white-space:nowrap; }
.members-table th { padding-top:10px; padding-bottom:10px; color:var(--muted); font-size:12px; border-bottom-color:var(--line); }
.members-table :is(th,td):first-child { padding-left:18px; }
.members-table :is(th,td):last-child { padding-right:18px; }
.members-table .mt-num { text-align:right; font-variant-numeric:tabular-nums; }
.members-table .mt-act { text-align:right; white-space:nowrap; }
.members-table .ta-sw { vertical-align:middle; }
.mt-who { display:flex; align-items:center; gap:10px; min-width:210px; }
.mt-who > div { min-width:0; }
.mt-sub { flex:none; width:26px; color:var(--muted2); text-align:center; }
.mt-name { font-weight:500; }
.mt-by { margin-top:1px; color:var(--muted); font-size:12px; }
.mt-in { height:32px; max-width:100%; padding:0 9px; border:1px solid var(--line2); border-radius:8px; background-color:var(--surface); color:var(--ink); font-family:var(--sans); font-size:13px; }
.mt-in:hover { background-color:var(--hover); }
select.mt-in { padding-right:28px; cursor:pointer; appearance:none; -webkit-appearance:none;
  background-repeat:no-repeat; background-position:right 9px center;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23888' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E"); }
.mt-in::placeholder { color:var(--muted2); }
.mt-cap { width:86px; }
.mt-tools, .mt-all { display:inline-flex; align-items:center; min-height:30px; padding:0 13px; border:1px solid var(--line2); border-radius:999px; font-family:var(--sans); font-size:12.5px; white-space:nowrap; }
.mt-tools { background:var(--surface); color:var(--ink); transition:background-color .18s var(--ease); }
.mt-tools:hover { background:var(--panel2); }
.mt-all { border-color:transparent; padding-left:0; color:var(--muted); }
.mt-invite { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px 20px; margin-bottom:14px; padding:14px 18px; border:1px solid var(--line2); border-radius:var(--r); background:var(--surface); font-size:13px; }
.mt-invite > div:first-child { flex:1 1 300px; min-width:0; overflow-wrap:anywhere; }
.mt-invite b { font-weight:600; }
.mt-invite p { margin:2px 0 0; color:var(--muted); font-size:12.5px; }
.mt-code { display:flex; align-items:center; flex-wrap:wrap; gap:8px; min-width:0; }
.mt-code code { min-width:0; padding:6px 10px; border-radius:8px; background:var(--panel2); font-size:12px; overflow-wrap:anywhere; }
/* Too narrow for eight columns: the table scrolls inside its card, never the page. */
@media (max-width:1220px) {
  .mt-card { overflow-x:auto; }
  .members-table { display:table; min-width:max-content; }
  .mt-who { width:max-content; max-width:260px; }
}
@media (max-width:600px) {
  .mt-who { min-width:0; max-width:min(260px,calc(100vw - 174px)); white-space:normal; overflow-wrap:anywhere; }
  .mt-add { width:100%; }
  .mt-add .btn { flex:1; }
}
.spend-pick { display:flex; align-items:center; gap:6px; white-space:nowrap; }
.spend-amt { display:inline-flex; align-items:center; gap:3px; }
.spend-amt input { width:76px; }
.spend-toast-bad { border-color:color-mix(in srgb,var(--red) 45%,var(--line2)); color:var(--red); }
.spend-toast-warn { border-color:color-mix(in srgb,var(--amber) 55%,var(--line2)); color:var(--amber); }
.spend-warn { color:var(--amber); }
.spend-sum { display:flex; flex-direction:column; gap:2px; margin-top:10px; padding:8px 10px; border-radius:8px; background:var(--panel2); border:1px solid var(--line); color:var(--ink); font-size:12px; }
.spend-sum b { font-weight:600; }
.spend-warn-box { display:inline-block; margin-top:4px; padding:3px 8px; border:1px solid color-mix(in srgb,var(--amber) 45%,var(--line)); border-radius:6px; background:color-mix(in srgb,var(--amber) 12%,transparent); color:var(--amber); font-size:11px; max-width:260px; white-space:normal; }
.spend-hint { color:var(--muted); font-size:11px; margin-top:2px; }
.spend-pick select { max-width:180px; }
.th-tip { display:inline-flex; align-items:center; gap:2px; white-space:nowrap; }
.th-set { margin-left:6px; padding:2px 8px; border:1px solid var(--line); border-radius:999px; background:var(--panel); color:var(--ink); font:inherit; font-size:11px; text-transform:none; letter-spacing:0; cursor:pointer; }
.th-set:hover, .th-set:focus-visible { background:var(--panel2); }
.saved-card-label { display:inline-flex; align-items:center; gap:5px; margin-left:auto; white-space:nowrap; }
.saved-card-check { width:15px; height:15px; color:var(--green); flex:none; }
.stripe-wordmark { width:38px; height:auto; display:block; }
.stripe-wordmark-slate { display:none; }
[data-theme="light"] .stripe-wordmark-slate { display:block; }
[data-theme="light"] .stripe-wordmark-white { display:none; }
</style>
