<script>
// The Members tab's three dialogs: invite a person, create an agent, change someone's tool access.
// Which one is open, and its draft, is shared state (state/team.js, state/agents.js).
import AccessChecklist from '../../components/AccessChecklist.vue'
import AccessDialog from '../../components/AccessDialog.vue'
import ToolAccessPicker from '../../components/ToolAccessPicker.vue'
import { useDashboard } from '../../state/context'
import { toolAccessFooterSummary, withheldTeamKeys } from '../../toolAccess'

export default {
  components: { AccessChecklist, AccessDialog, ToolAccessPicker },
  setup: useDashboard,
  computed: {
    editing() { return this.editAccess != null && this.accessMember && this.accessDraft ? this.accessMember : null },
    agentReady() { return !!(this.agentName || '').trim() && !!this.agentAccess.mode && !this.agentBusy && !this.credentialIssue },
    // An issued key waits to be saved before another can be made; the page behind says the same.
    agentIssue() {
      const issue = this.credentialIssue
      if (!issue || this.agentBusy) return null
      const over = ['failed', 'unavailable'].includes(issue.status)
      return { over, text: over ? issue.error : 'Save the key you just issued and close its card before creating another agent.' }
    },
  },
  methods: {
    footer: toolAccessFooterSummary,
    // What every picker here needs besides its own draft.
    pickerProps(draft) {
      return {
        ownNames: this.accessNames, search: this.searchCatalogTools, providerName: this.provName,
        providerCounts: this.plats.providerCounts, totalEndpoints: this.plats.totalEndpoints,
        providersLoading: this.plats.loading,
        providersError: this.plats.settled && !Object.keys(this.plats.providerCounts).length,
        withheldTeamKeys: withheldTeamKeys(this.teamKeys, draft),
        ownToolProviders: this.teamKeys.filter(key => key.tools.some(name => draft.own[name])).map(key => key.provider),
      }
    },
    projectItems(picked) { return this.projects.map(p => ({ key: p.id, label: p.name, on: !!picked[p.id] })) },
    pick(picked, ids, on) { return { ...picked, ...Object.fromEntries(ids.map(id => [id, on])) } },
    escape() { return this.$refs.picker?.closeFind() },
    toProjects() { this.closeAccessDialogs(); this.orgTab = 'projects' },
    // Saving reloads the roster, so the button that opened the dialog is a new element by then.
    async submitAccess() {
      const id = this.accessMember.user_id
      await this.saveAccess(this.accessMember)
      if (this.editAccess != null) return
      await this.$nextTick()
      if (document.activeElement === document.body) document.querySelector(`[data-access="${id}"]`)?.focus({ preventScroll: true })
    },
    submitAgent(event) { if (this.agentReady && !event?.isComposing) this.createAgent() },
    submitInvite(event) { if (!this.orgBusy && !event?.isComposing) this.sendInvite() },
  },
  beforeUnmount() { if (this.accessDialogOpen) this.closeAccessDialogs() },
}
</script>

<template>
<AccessDialog v-if="editing" :key="'edit-'+editing.user_id" :title="'Tool access for '+(editing.is_agent ? editing.name : editing.email)" :summary="footer(accessDraft)" :action="accessBusy?'Saving…':'Save access'"
              :busy="accessBusy" :error="orgErr" :escape="escape" @close="closeAccessDialogs" @submit="submitAccess">
  <ToolAccessPicker ref="picker" v-model="accessDraft" v-bind="pickerProps(accessDraft)" />
  <AccessChecklist v-if="projects.length" title="Projects" :items="projectItems(projDraft)" @set="(ids, on) => projDraft=pick(projDraft, ids, on)">
    <template #note><p class="ta-note">All checked means every project, including ones added later. Tools with no project stay available.</p></template>
  </AccessChecklist>
  <p v-else class="ta-note ta-tip">Tip: create a <a href="#" @click.prevent="toProjects">project</a> to limit members to part of the team's tools.</p>
</AccessDialog>

<AccessDialog v-else-if="showAddAgent" title="Add agent" :summary="footer(agentAccess)" :action="agentBusy?'Creating…':'Create agent'"
              :busy="agentBusy" :disabled="!agentReady" :error="agentErr" :escape="escape" @close="closeAccessDialogs" @submit="submitAgent()">
  <p v-if="promoteHint" class="ta-lead">{{promoteHint}}</p>
  <div class="ta-fields">
    <label class="ta-field grow"><span>Agent name</span><input v-model="agentName" class="ta-in" type="text" placeholder="Such as ci-bot" autocomplete="off" spellcheck="false" @keydown.enter="submitAgent"/></label>
    <label class="ta-field"><span>Role</span><select v-model="agentRole" class="ta-in"><option>viewer</option><option>member</option><option v-if="isOwner">admin</option></select></label>
    <label class="ta-field cap"><span>Daily call cap</span><input :value="capField(agentCap)" class="ta-in" type="number" min="0" step="1" placeholder="No limit" title="Calls and runs per day. Empty means no limit." @input="agentCap=capValue($event.target.value)" @keydown.enter="submitAgent"/></label>
  </div>
  <ToolAccessPicker ref="picker" v-model="agentAccess" v-bind="pickerProps(agentAccess)" require-choice />
  <AccessChecklist v-if="projects.length" title="Projects" :items="projectItems(agentProjSel)" @set="(ids, on) => agentProjSel=pick(agentProjSel, ids, on)">
    <template #note><p class="ta-note">All checked means every project, including ones added later. Tools with no project stay available.</p></template>
  </AccessChecklist>
  <p class="ta-note ta-tip">An agent cannot sign in or own the team. Its token, shown once after you create it, is the only way to act as it.</p>
  <template v-if="agentIssue && !agentErr" #error><span>{{agentIssue.text}}</span><button v-if="agentIssue.over" type="button" class="btn sm" @click="dismissCredentialIssue">Dismiss</button></template>
</AccessDialog>

<AccessDialog v-else-if="showInvite && !isPersonal(activeOrg)" title="Add member" :summary="footer(inviteAccess)" :action="orgBusy?'Sending…':'Send invite'"
              :busy="orgBusy" :disabled="!(inviteEmail||'').trim()" :error="orgErr" :escape="escape" @close="closeAccessDialogs" @submit="submitInvite()">
  <div class="ta-fields">
    <label class="ta-field grow"><span>Email</span><input v-model="inviteEmail" class="ta-in" type="email" placeholder="teammate@email.com" autocomplete="off" @keydown.enter="submitInvite"/></label>
    <label class="ta-field"><span>Role</span><select v-model="inviteRole" class="ta-in"><option>viewer</option><option>member</option><option v-if="isOwner">admin</option></select></label>
  </div>
  <div class="ta-box ta-local"><label class="ta-whole">
    <span><b id="invite-local">Local runs allowed</b><small id="invite-local-note">They may run your team's command line tools on their own machine</small></span>
    <input v-model="inviteLocalRun" type="checkbox" role="switch" class="ta-sw" aria-labelledby="invite-local" aria-describedby="invite-local-note"/>
  </label></div>
  <ToolAccessPicker ref="picker" v-model="inviteAccess" v-bind="pickerProps(inviteAccess)" />
</AccessDialog>
</template>

<style>
.ta-lead{margin:0 0 16px;padding:10px 14px;border:1px solid var(--line);border-radius:12px;background:var(--panel2);color:var(--muted);font-size:12.5px;overflow-wrap:anywhere}
.ta-fields{display:flex;gap:10px;margin-bottom:18px}
.ta-field{display:block;min-width:0}
.ta-field>span{display:block;margin-bottom:5px;font-size:12.5px;font-weight:500}
.ta-field .ta-in{width:100%}
.ta-field.grow{flex:1}
.ta-field.cap{width:112px}
.ta-field select{min-width:112px;padding-right:30px;cursor:pointer;appearance:none;-webkit-appearance:none;
  background-repeat:no-repeat;background-position:right 10px center;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23888' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E")}
.ta-field select:hover{background-color:var(--hover)}
.ta-local{margin-bottom:18px}
.ta-tip{margin-top:16px}
@media (max-width:600px){
  .ta-fields{flex-wrap:wrap}
  .ta-field.grow{flex:1 1 100%}
  .ta-field:not(.grow){flex:1}
}
</style>
