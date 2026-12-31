<script>
import { useDashboard } from '../../state/context'
import SettingRow from '../../components/ui/SettingRow.vue'
import TeamAvatar from './TeamAvatar.vue'
import { resetNote } from '../../resetNote'

const MORE = {
  daily: "Set one if agents run unattended with auto top-up on: a balance that refills itself can't stop a runaway agent. With no limit, your balance is the only bound.",
  tags: 'Limits stack: a limit on a workspace and one on a person both apply, and a refusal names the one that was hit. Calls made at the same moment can go slightly over. Your balance is the hard limit.',
  archive: 'Off, no new call is answered from storage and none is stored, so there is no repeat discount on treg’s keys. Your own keys stay free. Call records and the completion evidence of async tasks are kept either way.',
  skills: 'Your agents decide whether to read one. Off, no search names a public skill and none can be read.',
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
<div>
  <section v-if="canAdmin" class="set" aria-labelledby="set-general">
    <header><h2 id="set-general">General</h2><p>How the team appears, and the id your agents use.</p></header>
    <div class="set-card">
      <TeamAvatar />
      <form v-if="!personal" @submit.prevent="renameOrg">
        <SettingRow title="Name">
          <template #note>Shown to members and in the team picker.</template>
          <input v-model="renameName" class="set-in" maxlength="80" aria-label="Team name"/>
        </SettingRow>
        <SettingRow title="Slug">
          <template #note>
            <template v-if="slugChanged">Existing keys keep working. Run <code>treg org use {{renameSlug.trim()}}</code> to point the CLI at it.</template>
            <template v-else>The team's id in <code>X-Treg-Org</code>, the CLI and MCP.</template>
          </template>
          <input v-model="renameSlug" class="set-in" maxlength="40" aria-label="Team slug"/>
        </SettingRow>
        <div class="set-foot">
          <p v-if="renameErr" class="set-err" role="alert">{{renameErr}}</p>
          <button class="btn primary" :disabled="renameBusy || !renameDirty">{{renameBusy?'Saving…':'Save'}}</button>
        </div>
      </form>
    </div>
  </section>

  <section v-if="capCfg" class="set" aria-labelledby="set-spending">
    <header><h2 id="set-spending">Spending</h2><p>Limits on what is spent on treg's keys. {{resetNote}}</p></header>
    <div class="set-card">
      <SettingRow title="Daily limit" :more="MORE.daily" :error="capErr">
        <template #note>For the whole team. Leave it empty for no limit. Limits per person are in <a href="#" @click.prevent="orgTab='members'">Members</a>.</template>
        <label class="set-in set-usd"><span aria-hidden="true">$</span><input v-model="capUsd" type="number" min="0" step="0.5" placeholder="No limit" :disabled="!canAdmin" aria-label="Team daily spend limit in USD"/></label>
        <button class="btn" :disabled="capBusy || !canAdmin" @click="saveCap">{{capBusy?'Saving…':'Save'}}</button>
      </SettingRow>
      <SettingRow title="Limits by tag" :more="MORE.tags" :error="budErr" stack>
        <template #note>Cap or block one of your own customers by the tags your calls carry in <code>X-Treg-Meta</code>.</template>
        <form class="set-tagform" @submit.prevent="saveBudget()">
          <!-- Every tag the team sends, not only the ones with a limit: setting one declares it. -->
          <select v-model="budDim" class="set-in mt-in" aria-label="Tag">
            <option v-for="k in budDims" :key="k" :value="k">{{k}}</option>
          </select>
          <input v-model="budVal" class="set-in" :placeholder="'Every '+budDim+', or type one'" aria-label="Tag value"/>
          <label class="set-in set-usd"><span aria-hidden="true">$</span><input v-model="budDaily" type="number" min="0" step="0.5" placeholder="Per day" aria-label="Daily limit in USD"/></label>
          <button class="btn" :disabled="budBusy">{{budBusy?'Saving…':'Set limit'}}</button>
        </form>
      </SettingRow>
      <template v-for="dim in (capCfg.budget_dims||[])" :key="dim">
        <!-- The default shows even when unset, so "no limit" is something you can see. -->
        <div class="set-line"><span>Every {{dim}}</span><span>{{defaultFor(dim)?fmtCap(defaultFor(dim)):'No limit'}}</span>
          <span><button v-if="defaultFor(dim)" class="set-link" @click="removeBudget(defaultFor(dim))">Clear</button></span></div>
        <div v-for="b in overridesFor(dim)" :key="b.val" class="set-line">
          <span><span class="muted">{{dim}}</span> <code>{{b.val}}</code></span>
          <span :class="{'set-blocked':b.status==='blocked'}">{{b.status==='blocked'?'Blocked':fmtCap(b)}}</span>
          <span><button class="set-link" @click="toggleBlock(b)">{{b.status==='blocked'?'Unblock':'Block'}}</button>
            <button class="set-link" @click="removeBudget(b)">Remove</button></span>
        </div>
      </template>
    </div>
  </section>

  <section v-if="capCfg" class="set" aria-labelledby="set-agents">
    <header><h2 id="set-agents">Agents</h2><p>What treg stores and suggests when your agents call it.</p></header>
    <div class="set-card">
      <SettingRow title="Archive" :more="MORE.archive" :error="archiveErr">
        <template #note>
          <template v-if="capCfg.archive">Store answers, so the same call again is free on your own keys and cheaper on treg's.</template>
          <template v-else>New answers are not stored. Ones already stored are erased when the team is deleted, or when you ask support.</template>
        </template>
        <input type="checkbox" role="switch" class="ta-sw" aria-label="Archive" :title="canAdmin?null:'Only admins can change this'" :checked="capCfg.archive" :disabled="archiveBusy || !canAdmin" @change="setArchive($event.target.checked)"/>
      </SettingRow>
      <SettingRow v-if="capCfg.public_skills!=null" title="Public skills" :more="MORE.skills" :error="publicSkillsErr">
        <template #note>Let searches point agents to treg's written steps for whole jobs, such as finding people. Nothing is installed, and your team's own skills are not affected.</template>
        <input type="checkbox" role="switch" class="ta-sw" aria-label="Public skills" :title="canAdmin?null:'Only admins can change this'" :checked="capCfg.public_skills" :disabled="publicSkillsBusy || !canAdmin" @change="setPublicSkills($event.target.checked)"/>
      </SettingRow>
    </div>
  </section>

  <section class="set" aria-labelledby="set-danger">
    <header><h2 id="set-danger">Danger zone</h2></header>
    <div class="set-card">
      <SettingRow v-if="personal" title="Personal team">
        <template #note>It cannot be left or deleted. Create or join other teams from the picker at the top of the page.</template>
      </SettingRow>
      <template v-else>
        <SettingRow title="Leave team">
          <template #note>You lose access until an admin invites you again.</template>
          <button v-if="confirmLeave" class="btn" @click="confirmLeave=false">Cancel</button>
          <button class="btn" :class="{danger:confirmLeave}" @click="leaveOrg">{{confirmLeave?'Confirm leave':'Leave'}}</button>
        </SettingRow>
        <SettingRow v-if="isOwner" title="Delete team">
          <template #note>Deletes it for every member. Type <code>{{activeSlugNow}}</code> to confirm.</template>
          <input v-model="confirmDel" class="set-in" :placeholder="activeSlugNow" aria-label="Type the team slug to delete it" autocomplete="off"/>
          <button class="btn danger" :disabled="confirmDel!==activeSlugNow" @click="deleteOrg">Delete</button>
        </SettingRow>
      </template>
    </div>
  </section>
</div>
</template>

<style>
.set-tagform { display:grid; grid-template-columns:150px minmax(0,1fr) 128px auto; gap:8px; width:100%; }
.set-tagform .set-in { width:100%; height:36px; }
.set-line { display:grid; grid-template-columns:minmax(0,1fr) 110px 130px; align-items:center; gap:16px; min-height:44px; padding:6px 20px; border-top:1px solid var(--line); font-size:13px; }
.set-line > :first-child { overflow-wrap:anywhere; }
.set-line > :nth-child(2) { text-align:right; font-variant-numeric:tabular-nums; }
.set-line > :last-child { display:flex; justify-content:flex-end; gap:14px; }
.set-link { padding:4px 0; border:0; background:none; color:var(--muted); font:400 13px var(--sans); }
.set-link:hover { color:var(--ink); }
.set-blocked { color:var(--red); }
@media (max-width:600px) {
  .set-tagform { grid-template-columns:minmax(0,1fr) minmax(0,1fr); }
  .set-tagform > :nth-child(2) { grid-row:2; grid-column:1/-1; }
  .set-tagform .btn { grid-column:1/-1; }
  .set-tagform > .set-usd { grid-row:1; grid-column:2; }
  .set-line { grid-template-columns:minmax(0,1fr) auto; padding:8px 16px; gap:2px 12px; }
  .set-line > :last-child { grid-column:1/-1; justify-content:flex-start; }
}
</style>
