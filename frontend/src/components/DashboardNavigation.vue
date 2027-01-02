<script>
import { useDashboard } from '../state/context'
import { initialsOf } from '../images'
import { vRevealCurrent } from './ui/revealCurrent'
import BrandMark from './BrandMark.vue'
import DailyWallet from './DailyWallet.vue'
import Avatar from './ui/Avatar.vue'
export default {
  directives: { revealCurrent: vRevealCurrent },
  components: { BrandMark, Avatar, DailyWallet }, setup: useDashboard,
  data: () => ({ meAvatarBroken: false }),
  methods: {
    initialsOf,
    payFromWallet() {
      if (this.billing.configured) this.openTopup()
      else { this.orgTab = 'billing'; this.go('orgs') }
    },
  },
  watch: { meAvatar() { this.meAvatarBroken = false } },
}
</script>

<template>
<header class="rd-top" >
      <div class="rd-identity">
        <a class="rd-brand brand" href="/" aria-label="treg home"><BrandMark/><span class="rd-wordmark">treg</span></a>
        <div class="orgblock" v-if="authed">
          <div class="orgmain" :ref="el => setElement('orgmain', el)" @click="toggleOrgMenu" role="button" tabindex="0" @keydown.enter="toggleOrgMenu" @keydown.space.prevent="toggleOrgMenu" aria-haspopup="true" :aria-expanded="orgMenu" aria-label="Teams">
            <span class="role" :class="activeRole">{{activeRole}}</span>
            <Avatar v-if="activeOrg && activeOrg.avatar_url" :src="activeOrg.avatar_url" :name="activeName" :size="20" />
            <span v-else-if="dailyFree" class="rd-initials">{{ initialsOf(activeName) }}</span>
            <b class="orgname">{{activeName}}</b>
            <span class="orgcaret">▾</span>
          </div>
          <div class="dropdown" v-if="orgMenu" :style="orgMenuStyle" @click.stop>
            <div class="grp" style="margin:4px 10px 6px">Your teams</div>
            <div class="orgrow" v-for="o in myOrgs" :key="o.slug" :class="{off:!connected(o.slug)}">
              <Avatar :src="o.avatar_url" :name="o.name||o.slug" :size="26" />
              <div class="orgrow-main">
                <div class="orgrow-name">{{o.name}}</div>
                <div class="orgrow-meta"><span class="role" :class="o.role">{{o.role}}</span><span v-if="isPersonal(o)" class="chip">personal</span><span v-if="o.demo" class="chip demo">demo</span></div>
              </div>
              <button class="orgrow-btn" @click.stop="orgSettings(o)" title="Team settings" aria-label="Team settings">⚙</button>
              <span v-if="o.slug===activeSlugNow" class="orgrow-active">✓ active</span>
              <button v-else-if="sessionMode || connected(o.slug)" class="orgrow-btn" @click.stop="switchTo(o)">Switch</button>
              <button v-else class="orgrow-btn" @click.stop="addOrg=true; orgMenu=false">Token</button>
            </div>
            <div class="orgrow-sep"></div>
            <button type="button" class="row" v-if="sessionMode" @click="newOrg=true; newOrgName=''; orgMenu=false"><span>＋ New team</span></button>
            <button type="button" class="row" v-if="sessionMode" @click="showJoin=true; joinCode=''; joinErr=''; orgMenu=false"><span>⤷ Join by code</span></button>
            <button type="button" class="row" v-if="!sessionMode" @click="addOrg=true; orgMenu=false"><span>＋ Add team with token</span></button>
          </div>
        </div>


      </div>
      <nav v-reveal-current class="rd-navs" aria-label="Primary navigation"><button v-if="authed" class="rd-nav" :class="{active:view==='start'}" :aria-current="(view==='start')?'page':null" @click="go('start')">Getting started</button>
<button v-if="canRegister" class="rd-nav" :class="{active:view==='catalog'||view==='platform'}" :aria-current="(view==='catalog'||view==='platform')?'page':null" @click="go('catalog')">Catalog</button>
<button v-if="authed" class="rd-nav" :class="{active:view==='connections'||view==='provider'}" :aria-current="(view==='connections'||view==='provider')?'page':null" @click="go('connections')">Connections</button>
<button v-if="authed" class="rd-nav" :class="{active:view==='tools'||view==='secrets'||view==='resources'||view==='detail'}" :aria-current="(view==='tools'||view==='secrets'||view==='resources'||view==='detail')?'page':null" @click="go('tools')">Your own tools</button>
<button v-if="authed" class="rd-nav" :class="{active:view==='activity'}" :aria-current="(view==='activity')?'page':null" @click="go('activity')">Activity</button>
<button v-if="authed && hubOn" class="rd-nav" :class="{active:view==='hub'||view==='run'}" :aria-current="(view==='hub'||view==='run')?'page':null" @click="go('hub')">Hub</button>
<button v-if="authed" class="rd-nav" :class="{active:view==='orgs'}" :aria-current="(view==='orgs')?'page':null" @click="go('orgs')">Team</button></nav>
      <div class="rd-account">
        <a v-if="authed" class="rd-referral" href="#referrals" @click.prevent="go('referrals')" :aria-current="view==='referrals'?'page':null" :title="refEntryTitle()" :aria-label="'Referral: '+refEntryTitle()"><img src="/media/redesign/referral-gift.svg" alt=""><span>Referral</span></a>
        <DailyWallet v-if="dailyFree" :ref="el => setElement('walletMenu', el)" :calls="freeCalls"
          :balance="billing && money(billing.balance_micro)" :glance="billing && moneyGlance(billing.balance_micro)"
          :can-topup="!!billing?.configured" @refresh="loadFreeCalls" @pay="payFromWallet" />
        <button v-else-if="billing" class="rd-balance" :title="'Balance: '+money(billing.balance_micro)" @click="orgTab='billing'; go('orgs')"><span>Balance</span><b>{{moneyGlance(billing.balance_micro)}}</b></button>
        <details class="rd-account-menu" :ref="el => setElement('accountMenu', el)">
          <summary :aria-label="'Account: '+me"><span class="rd-avatar" style="overflow:hidden"><img v-if="meAvatar && !meAvatarBroken" :src="meAvatar" alt="" style="width:100%;height:100%;object-fit:cover" @error="meAvatarBroken=true"><template v-else>{{initials}}</template></span></summary>
          <div class="rd-account-panel">
            <p class="rd-email">{{me}}</p>
            <button @click="avatarDialog=true; elements.accountMenu.open=false">Your avatar</button>
            <button title="Whether your agents may offer to post a review of a tool for you" @click="toggleReviewOffers">Review offers: {{reviewOffers?'on':'off'}}</button>
            <button @click="toggleTheme">{{theme==='dark'?'Light appearance':'Dark appearance'}}</button>
            <button v-if="billing" @click="orgTab='billing'; go('orgs'); elements.accountMenu.open=false">Billing</button>
            <a href="https://docs.treg.to">Docs</a>
            <a href="https://github.com/superdesigndev/treg" target="_blank" rel="noopener">GitHub</a>
            <a href="https://discord.gg/6mQYYfFMAn" target="_blank" rel="noopener">Discord</a>
            <a href="https://x.com/treg_ai" target="_blank" rel="noopener">Follow on X</a>
            <button @click="logout">Sign out</button>
          </div>
        </details>
      </div>
    </header>
</template>
