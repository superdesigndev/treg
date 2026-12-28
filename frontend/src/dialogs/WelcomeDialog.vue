<script>
import { useDashboard } from '../state/context'
import BrandMark from '../components/BrandMark.vue'
import PeelSticker from '../components/PeelSticker.vue'
import { AgentPicker as TregAgentPicker, SetupInstructions as TregSetupInstructions, TryItOut as TregTryItOut } from '../agent-setup'
export default { components: { BrandMark, PeelSticker, TregAgentPicker, TregSetupInstructions, TregTryItOut }, setup: useDashboard }
</script>

<template>
<div class="scrim" role="dialog" aria-label="Set up your team" aria-modal="true" v-dialog="welcomeFinish">
      <div class="modal" :style="{width: welcome.step===3?'min(680px,94vw)':'min(560px,94vw)'}">
        <div style="padding:26px 26px 22px">
          <template v-if="welcome.step===1">
            <div class="brand" style="color:var(--accent);font-size:15px;letter-spacing:.5px;margin-bottom:12px"><BrandMark/>treg</div>
            <div v-if="welcome.campaignMicro" class="welcome-campaign">{{money(welcome.campaignMicro)}} free credit from your link was added to your team.</div>
            <div v-else-if="signupCredit==='withheld'" class="welcome-campaign held">No signup credit was added to this account. Add credit on the team's Billing tab to make calls, or write to dev@treg.to if you think this is a mistake.</div>
            <peel-sticker v-if="dailyFree" class="welcome-free" label="See how free calls work" @peeled="track('onboarding_free_peeled')">
              <p>{{billing && billing.balance_micro>0 ? money(billing.balance_micro)+' + free calls, on us' : 'Free calls, on us'}}</p>
              <span>Peel to see how it works.</span>
              <template #under>
                <template v-if="billing && billing.balance_micro>0"><p>{{money(billing.balance_micro)}} is for paid calls</p><span>Free calls refill every day at midnight UTC.</span></template>
                <template v-else><p>Refills at midnight UTC</p><span>Each team gets a daily batch of free calls.</span></template>
              </template>
            </peel-sticker>
            <h2 style="margin:0 0 8px;font-size:20px">Which agent are you using?</h2>
            <p class="sub" style="margin:0 0 18px">Choose your agent for the best setup instructions.</p>
            <treg-agent-picker v-model="welcome.agent" :icon="agentIcon"></treg-agent-picker>
            <div class="wc-foot">
              <a href="#" class="sub" @click.prevent="welcomeFinish">Skip</a>
              <button class="btn primary" @click="track('onboarding_agent_picked',{agent:welcome.agent}); welcome.step=2">Next →</button>
            </div>
          </template>
          <template v-else-if="welcome.step===2">
            <treg-setup-instructions :agent="welcomeAgent" :icon="agentIcon" :command="welcomeSetupCmd" :base="proxy" :team="activeSlugNow || '<team-slug>'" :token="myToken" :show-token="startTokenShow" :copied="startCopied==='wc'" @copy="track('onboarding_setup_copied',{agent:welcome.agent}); copyStart($event,'wc')" @toggle-token="startTokenShow=!startTokenShow" @plugin="track('onboarding_plugin_install_clicked',{agent:welcome.agent})" @connector="track('onboarding_connector_add_clicked',{agent:welcome.agent})"></treg-setup-instructions>
            <div class="wc-foot">
              <a href="#" class="sub" @click.prevent="welcome.step=1">← Back</a>
              <button class="btn primary" @click="welcome.step=3">Next →</button>
            </div>
          </template>
          <template v-else>
            <treg-try-it-out :providers="providers" :copied="startCopied.startsWith('wtry-')?startCopied.slice(5):''" @example="track('tryit_prompt_copied',{key:$event.k,cat:$event.cat,from:'onboarding'}); copyStart($event.prompt,'wtry-'+$event.k)" @provider="welcomeTryProvider"></treg-try-it-out>
            <div class="wc-foot">
              <a href="#" class="sub" @click.prevent="welcomeFinish">Skip</a>
              <button class="btn primary" @click="track('tryit_browse_catalog',{from:'onboarding'}); welcome.on=false; go('catalog')">Browse all catalog →</button>
            </div>
          </template>
        </div>
      </div>
    </div>
</template>
