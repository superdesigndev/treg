<script>
import { useDashboard } from '../../state/context'
import SettingRow from '../../components/ui/SettingRow.vue'
import TeamAvatar from './TeamAvatar.vue'
import { resetNote } from '../../resetNote'

const MORE = {
  daily: 'Without a limit, only your balance caps spending. If agents run unattended with auto top-up on, set a limit so a runaway agent can’t keep spending as your balance refills.',
  tags: 'Send tags with calls in X-Treg-Meta. Both workspace and per-person limits apply. A refusal names the limit reached. Simultaneous calls can go slightly over a limit, but never over your balance.',
  archive: 'When off, treg neither saves new answers nor serves stored ones. Repeat calls lose the discount on treg’s keys. Your own keys stay free. Either way, treg keeps call records and evidence that async tasks completed.',
  skills: 'Agents choose whether to read a guide for a task like finding people. When off, agents can’t find or read public skills. Your team’s own skills stay the same.',
}

export default {
  components: { SettingRow, TeamAvatar },
  setup: useDashboard,
  data: () => ({ MORE }),
  computed: {
    resetNote: () => resetNote(),
    personal() { return this.isPersonal(this.activeOrg) },
    slugChanged() { const slug = this.renameSlug.trim(); return !!slug && slug !== this.activeSlugNow },
  },
}
</script>

<template>
<div class="team-settings">
  <section v-if="canAdmin" aria-labelledby="set-general">
    <h2 id="set-general">General</h2>
    <div class="set-card">
      <TeamAvatar />
      <form v-if="!personal" @submit.prevent="renameOrg">
        <SettingRow title="Name" input-id="set-name">
          <template #note>Shown to members and in the team picker.</template>
          <input id="set-name" v-model="renameName" class="set-in" maxlength="80" aria-label="Team name" aria-describedby="set-name-note"/>
        </SettingRow>
        <SettingRow title="Slug" input-id="set-slug">
          <template #note>
            <template v-if="slugChanged">Existing keys keep working. Run <code>treg org use {{renameSlug.trim()}}</code> to switch the CLI to this team.</template>
            <template v-else>Team ID for agents in <code>X-Treg-Org</code>, the CLI and MCP.</template>
          </template>
          <input id="set-slug" v-model="renameSlug" class="set-in" maxlength="40" aria-label="Team slug" aria-describedby="set-slug-note"/>
        </SettingRow>
        <div class="set-foot">
          <p v-if="renameErr" class="set-err" role="alert">{{renameErr}}</p>
          <button class="btn primary" :disabled="renameBusy || !renameDirty" :aria-busy="renameBusy"
                  :title="renameDirty?null:'Change the name or slug to save.'">{{renameBusy?'Saving…':'Save'}}</button>
        </div>
      </form>
    </div>
  </section>

  <section v-if="capCfg" aria-labelledby="set-spending">
    <header>
      <h2 id="set-spending">Spending</h2>
      <p>Limits apply to treg’s keys. <span>{{resetNote}}</span></p>
    </header>
    <div class="set-card">
      <SettingRow title="Daily limit" input-id="set-daily" :more="MORE.daily" :error="capErr">
        <template #note>Leave blank for no team limit. Set individual limits in <a href="#" @click.prevent="orgTab='members'">Members</a>.</template>
        <label class="set-in set-usd">
          <span aria-hidden="true">$</span>
          <input id="set-daily" v-model="capUsd" type="number" min="0" step="0.5" placeholder="No limit" :disabled="!canAdmin"
                 aria-label="Team daily spend limit in USD" aria-describedby="set-daily-note"/>
        </label>
        <button class="btn" :disabled="capBusy || !canAdmin" :aria-busy="capBusy" @click="saveCap">{{capBusy?'Saving…':'Save'}}</button>
      </SettingRow>
      <SettingRow class="set-tags" title="Limits by tag" :more="MORE.tags" :error="budErr">
        <template #note>Cap or block an end user with <code>X-Treg-Meta</code> tags.</template>
        <form class="set-tagform" novalidate @submit.prevent="saveBudget()">
          <!-- Every tag the team sends, not only the ones with a limit: setting one declares it. -->
          <select v-model="budDim" class="set-in mt-in" aria-label="Tag">
            <option v-for="k in budDims" :key="k" :value="k">{{k}}</option>
          </select>
          <input v-model="budVal" class="set-in" :placeholder="'Every '+budDim+', or type one'" aria-label="Tag value"/>
          <label class="set-in set-usd">
            <span aria-hidden="true">$</span>
            <input v-model="budDaily" type="number" min="0" step="0.5" placeholder="Per day" aria-label="Daily limit in USD"/>
          </label>
          <button class="btn" :disabled="budBusy || !budDim" :aria-busy="budBusy">{{budBusy?'Saving…':'Set limit'}}</button>
        </form>
      </SettingRow>
      <template v-for="dim in (capCfg.budget_dims||[])" :key="dim">
        <!-- Shown even when unset, so "no limit" is something you can see. -->
        <div class="set-line">
          <span>Every {{dim}}</span>
          <span class="set-value" :class="{'set-none':!defaultFor(dim)}">{{defaultFor(dim)?fmtCap(defaultFor(dim)):'No limit'}}</span>
          <span class="set-actions"><button v-if="defaultFor(dim)" @click="removeBudget(defaultFor(dim))">Clear</button></span>
        </div>
        <div v-for="b in overridesFor(dim)" :key="b.val" class="set-line">
          <span><span class="muted">{{dim}}</span> <code>{{b.val}}</code></span>
          <span class="set-value" :class="{'set-blocked':b.status==='blocked'}">{{b.status==='blocked'?'Blocked':fmtCap(b)}}</span>
          <span class="set-actions">
            <button @click="toggleBlock(b)">{{b.status==='blocked'?'Unblock':'Block'}}</button>
            <button @click="removeBudget(b)">Remove</button>
          </span>
        </div>
      </template>
    </div>
  </section>

  <section v-if="capCfg" aria-labelledby="set-agents">
    <h2 id="set-agents">Agents</h2>
    <div class="set-card">
      <SettingRow title="Archive" input-id="set-archive" :more="MORE.archive" :error="archiveErr" :busy="archiveBusy">
        <template #note>
          <template v-if="capCfg.archive">Save answers so repeat calls are free on your keys and cheaper on treg’s.</template>
          <template v-else>New answers aren’t saved. Stored answers are erased when you delete the team or ask support.</template>
        </template>
        <input id="set-archive" type="checkbox" role="switch" class="ta-sw" aria-label="Archive" aria-describedby="set-archive-note"
               :title="canAdmin?null:'Only admins can change this'" :checked="archiveBusy ? !capCfg.archive : capCfg.archive"
               :disabled="!canAdmin" :aria-disabled="archiveBusy || !canAdmin"
               @click="archiveBusy && $event.preventDefault()" @change="setArchive($event.target.checked)"/>
      </SettingRow>
      <SettingRow v-if="capCfg.public_skills!=null" title="Public skills" input-id="set-skills" :more="MORE.skills" :error="publicSkillsErr" :busy="publicSkillsBusy">
        <template #note>Suggest treg’s step-by-step guides in agent searches. Nothing is installed.</template>
        <input id="set-skills" type="checkbox" role="switch" class="ta-sw" aria-label="Public skills" aria-describedby="set-skills-note"
               :title="canAdmin?null:'Only admins can change this'" :checked="publicSkillsBusy ? !capCfg.public_skills : capCfg.public_skills"
               :disabled="!canAdmin" :aria-disabled="publicSkillsBusy || !canAdmin"
               @click="publicSkillsBusy && $event.preventDefault()" @change="setPublicSkills($event.target.checked)"/>
      </SettingRow>
    </div>
  </section>

  <section aria-labelledby="set-danger">
    <h2 id="set-danger">Danger zone</h2>
    <div class="set-card">
      <SettingRow v-if="personal" title="Personal team">
        <template #note>You can’t leave or delete this team. Use the picker at the top of the page to create or join another team.</template>
      </SettingRow>
      <template v-else>
        <SettingRow title="Leave team" :class="{ 'set-confirm': confirmLeave }">
          <template #note>You lose access until an admin invites you back.</template>
          <button v-if="confirmLeave" class="btn" @click="confirmLeave=false">Cancel</button>
          <button class="btn" :class="{danger:confirmLeave}" @click="leaveOrg">{{confirmLeave?'Confirm leave':'Leave'}}</button>
        </SettingRow>
        <SettingRow v-if="isOwner" title="Delete team" input-id="set-delete">
          <template #note>Deletes the team for everyone. Type <code>{{activeSlugNow}}</code> to confirm.</template>
          <input id="set-delete" v-model="confirmDel" class="set-in" :placeholder="activeSlugNow" aria-label="Type the team slug to delete it"
                 aria-describedby="set-delete-note" autocomplete="off"/>
          <button class="btn danger" :disabled="confirmDel!==activeSlugNow" @click="deleteOrg">Delete</button>
        </SettingRow>
      </template>
    </div>
  </section>
</div>
</template>

<style>
.team-settings {
  --set-pad:20px;
  --set-height:40px;
  --set-action:88px;
  --set-amount:184px;
  display:grid;
  grid-template-columns:minmax(0,1fr);
  gap:32px;
  max-width:1040px;
  margin:0 auto;
  padding-top:12px;
}
.team-settings header { display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 16px; }
.team-settings h2 { margin:0; font:600 16px/24px var(--sans); letter-spacing:-.15px; }
.team-settings header p { margin:0; color:var(--muted); font:13px/20px var(--sans); }
.team-settings header p span { display:inline-block; }
.set-card { margin-top:12px; border:1px solid var(--line); border-radius:var(--rb); background:var(--surface); }
.set-foot { display:flex; align-items:center; justify-content:flex-end; gap:12px; padding:12px var(--set-pad); border-top:1px solid var(--line); }

.set-card .btn, .set-card .set-in { min-height:var(--set-height); border-radius:8px; }
.set-card .btn { min-width:var(--set-action); font-size:13px; font-weight:500; }
.set-card .btn:disabled { opacity:1; color:var(--muted2); background:var(--panel2); border-color:var(--line); transform:none; }
.set-card .btn[aria-busy=true] { cursor:progress; }
.set-card :focus-visible { box-shadow:none; }
.set-in { min-width:0; padding:0 12px; border:1px solid var(--line2); background-color:var(--surface); color:var(--ink); font:400 13px var(--sans); transition:border-color .15s var(--ease); }
.set-card .set-in:hover, .set-in:focus-within { border-color:var(--muted); }
.set-in:disabled, .set-usd:has(:disabled) { color:var(--muted); background-color:var(--panel2); cursor:not-allowed; }
.set-in::placeholder, .set-usd input::placeholder { color:var(--muted2); font:400 13px var(--sans); }
.set-ctl > .set-in { width:var(--set-amount); }
.set-ctl > .set-in:only-child { width:calc(var(--set-amount) + var(--set-action) + 8px); }
.set-usd { display:flex; align-items:center; gap:6px; color:var(--muted); cursor:text; }
.set-usd:focus-within { outline:2px solid var(--ink); outline-offset:3px; }
.set-card .set-usd input { flex:1; min-width:0; width:0; padding:0; border:0; outline:none; background:none; color:var(--ink); font:13px var(--mono); appearance:textfield; }
.set-usd input::-webkit-inner-spin-button { display:none; }
.set-ctl .ta-sw { width:40px; height:24px; }
.set-ctl .ta-sw::after { width:20px; height:20px; }
.set-ctl .ta-sw:checked::after { left:18px; }
.set-ctl .ta-sw:not(:checked) { background:color-mix(in srgb,var(--muted) 70%,var(--surface)); }
.set-ctl .ta-sw[aria-disabled=true]:enabled { opacity:.65; cursor:progress; }
.set-ctl .ta-sw[aria-disabled=false]:hover:not(:focus-visible) { outline:4px solid var(--hover); }

.set-tagform { display:grid; grid-template-columns:112px minmax(0,1fr) var(--set-amount) var(--set-action); gap:8px; width:608px; }
.set-line { display:grid; grid-template-columns:minmax(0,1fr) auto 136px; gap:8px 24px; align-items:center; min-height:48px; padding:4px var(--set-pad); border-top:1px solid var(--line); font-size:13px; overflow-wrap:anywhere; }
.set-value { text-align:right; font:13px var(--mono); font-variant-numeric:tabular-nums; }
.set-blocked, .set-none { font-family:var(--sans); }
.set-blocked { color:var(--red); }
.set-none { color:var(--muted); }
.set-actions { display:flex; justify-content:flex-end; gap:4px; margin-right:-8px; }
.set-actions button { padding:8px; border:0; border-radius:6px; background:none; color:var(--muted); }
.set-actions button:hover { color:var(--ink); background:var(--hover); }

@media (max-width:1000px) {
  .set-row.set-tags { grid-template-columns:minmax(0,1fr); }
  .set-tagform { width:100%; }
}
@media (max-width:640px) {
  .team-settings { --set-pad:16px; --set-height:44px; padding-top:8px; }
  .set-row.set-confirm { grid-template-columns:minmax(0,1fr); }
  .set-ctl > .set-in { flex:1; }
  .set-confirm .set-ctl { justify-content:flex-end; }
  .set-tagform { grid-template-columns:112px minmax(0,1fr) var(--set-action); }
  .set-tagform > input, .set-tagform > .set-usd { grid-column:span 2; }
  .set-line { grid-template-columns:minmax(0,1fr) auto; gap:4px 12px; padding:12px var(--set-pad); }
  .set-value { text-align:left; }
  .set-actions { grid-column:2; grid-row:1/3; }
  .set-actions button { min-height:44px; }
}
@media (max-width:375px) {
  .set-tagform { grid-template-columns:minmax(0,1fr) var(--set-action); }
  .set-tagform select { grid-column:1/-1; }
  .set-tagform > .set-usd { grid-column:auto; }
}
@media (prefers-reduced-motion:reduce) {
  .set-card .btn, .set-in { transition:none; }
  .set-card .btn:active { transform:none; }
}
</style>
