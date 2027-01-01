<script>
import { defineAsyncComponent } from 'vue'
import { useDashboard } from '../state/context'
import BrandMark from './BrandMark.vue'
export default {
  components: { BrandMark, CrustdataHeader: defineAsyncComponent(() => import('./CrustdataHeader.vue')) }, setup: useDashboard,
  data: () => ({ ssoChoices: [], ssoBusy: false, ssoMode: false }),
  methods: {
    setSsoMode(enabled) {
      this.ssoMode = enabled
      this.ssoChoices = []
      this.loginErr = ''
    },
    async ssoLogin() {
      const email = this.emailInput.trim()
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) { this.loginErr = 'Enter your work email.'; return }
      this.ssoBusy = true; this.loginErr = ''; this.ssoChoices = []
      try {
        const response = await fetch('/auth/sso/discover', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ email }),
        })
        const result = await response.json()
        if (!response.ok) throw new Error(result.detail || 'Could not find company sign-in.')
        this.ssoChoices = result.teams || []
        if (this.ssoChoices.length === 1) this.ssoGo(this.ssoChoices[0].slug)
        else if (!this.ssoChoices.length) this.loginErr = 'This email has no company SSO connection. Use another sign-in method or ask your IT admin for your company link.'
      } catch (error) { this.loginErr = error.message || 'Could not find company sign-in.' }
      finally { this.ssoBusy = false }
    },
  },
}
</script>

<template>
<div v-if="demo.signin" class="lc-scrim open" :class="{'deal-signin':crustdataDeal}" @click.self="demo.signin=false">
    <div class="lc-modal" role="dialog" aria-modal="true" aria-label="Sign in" v-dialog="() => { demo.signin=false }">
      <button class="cls" @click="demo.signin=false" aria-label="Close">✕</button>
      <template v-if="crustdataDeal">
        <CrustdataHeader/>
        <p class="deal-caption">Sign up or sign in to Treg to continue.</p>
      </template>
      <template v-else>
      <div style="font-size:22px;line-height:1"><BrandMark/></div>
      <h2 style="margin:8px 0 2px;font-family:var(--mono)">{{oauthSignin?'Sign in to continue connecting Treg':(invitePrefill?'Accept your invite':(shareGate?'Sign in to view it':(publicCatalog?'Start calling':'Make it yours')))}}</h2>
      <p v-if="oauthSignin" class="sub">After sign-in, review the requested access before you approve it.</p>
      <p v-else-if="invitePrefill" class="sub">Sign in with <b>{{invitePrefill}}</b> and you'll drop straight into the team.</p>
      <p v-else-if="shareGate" class="sub">You'll land on “{{shareGate.name}}” right after.</p>
      <p v-else-if="publicCatalog" class="sub">Verify your new account and create a team to call these tools. <b>$1.00 of credit once</b> on an eligible team, no card.</p>
      <p v-else class="sub">Sign in to connect your agent and manage your team.</p>
      </template>
      <div v-if="!emailStage">
        <label for="sign-in-email" class="sub" style="display:block;text-align:left;margin:14px 0 4px">Email</label>
        <div class="field"><input id="sign-in-email" v-model="emailInput" type="email" autocomplete="email" data-captcha="email_start" placeholder="you@work.com" @input="ssoChoices=[];loginErr=''" @keyup.enter="ssoMode?ssoLogin():emailStart()"/></div>
        <button v-if="ssoMode" class="btn primary" style="width:100%;display:flex;align-items:center;justify-content:center;gap:9px" :disabled="ssoBusy" @click="ssoLogin"><img src="/media/signin/shield.svg" alt="" aria-hidden="true" style="width:17px;height:17px;filter:invert(1)"/>{{ssoBusy?'Finding company…':'Continue with SSO'}}</button>
        <button v-else class="btn primary" style="width:100%;display:flex;align-items:center;justify-content:center;gap:9px" @click="emailStart" :disabled="busy"><img src="/media/signin/mail.svg" alt="" aria-hidden="true" style="width:17px;height:17px;filter:invert(1)"/>{{busy?'Sending…':'Email me a sign-in code'}}</button>
        <div v-if="ssoChoices.length > 1" style="margin-top:10px">
          <p class="sub">Choose your company team:</p>
          <button v-for="team in ssoChoices" :key="team.slug" class="btn" style="width:100%;margin-top:6px;display:flex;align-items:center;justify-content:center;gap:9px" @click="ssoGo(team.slug)"><img src="/media/signin/shield.svg" alt="" aria-hidden="true" style="width:17px;height:17px"/>{{team.name}} · {{team.slug}}</button>
        </div>
      </div>
      <div v-else>
        <p class="sub" style="font-size:11px;margin:2px 0 8px">Code sent to <b>{{emailInput}}</b><span v-if="devCode"> · dev code <b class="mono">{{devCode}}</b></span> · <a href="#" @click.prevent="emailStage=false">change</a></p>
        <div class="field"><input v-model="codeInput" inputmode="numeric" placeholder="6-digit code" @keyup.enter="emailVerify"/></div>
        <button class="btn primary" style="width:100%;display:flex;align-items:center;justify-content:center;gap:9px" @click="emailVerify" :disabled="busy"><img src="/media/signin/mail.svg" alt="" aria-hidden="true" style="width:17px;height:17px;filter:invert(1)"/>{{busy&&!resending?'Verifying…':'Sign in'}}</button>
        <button type="button" class="btn" style="width:100%;margin-top:8px" @click="emailResend" :disabled="busy||resendWait>0">{{resending?'Sending…':resendWait?'Send again in '+resendWait+'s':"Didn't receive the email? Send again"}}</button>
        <p v-if="resendNote" class="sub" role="status" style="margin-top:8px">{{resendNote}}</p>
      </div>
      <div v-if="!crustdataDeal || meta.github || meta.google || !emailStage" class="sub" style="margin:14px 0 8px;text-align:center">{{crustdataDeal?'or':'or sign in with'}}</div>
      <button v-if="meta.github" class="btn" style="width:100%;padding:11px;margin-bottom:8px;display:flex;align-items:center;justify-content:center;gap:9px" @click="githubLogin"><img src="/media/recruit/github.svg" alt="" aria-hidden="true" style="width:17px;height:17px"/>GitHub</button>
      <button v-if="meta.google" class="btn" style="width:100%;padding:11px;margin-bottom:8px;display:flex;align-items:center;justify-content:center;gap:9px" @click="googleLogin"><img src="/media/aeo/logos/google.svg" alt="" aria-hidden="true" style="width:17px;height:17px"/>Google</button>
      <button v-if="!emailStage" class="btn" style="width:100%;padding:11px;margin-bottom:8px;display:flex;align-items:center;justify-content:center;gap:9px" @click="setSsoMode(!ssoMode)"><img :src="ssoMode?'/media/signin/arrow-left.svg':'/media/signin/shield.svg'" alt="" aria-hidden="true" style="width:17px;height:17px"/>{{ssoMode?'Email sign-in code':'Company SSO'}}</button>
      <details v-if="!oauthSignin && !crustdataDeal" style="margin-top:12px;text-align:left">
        <summary class="sub" style="cursor:pointer;text-align:center">or paste an org token (agents &amp; CLI)</summary>
        <div class="field" style="margin-top:8px"><input v-model="tokenInput" type="password" placeholder="X-Treg-Token" @keyup.enter="addToken(tokenInput)"/></div>
        <button class="btn" style="width:100%" @click="addToken(tokenInput)" :disabled="busy">{{busy?'Checking…':'Sign in with token'}}</button>
      </details>
      <div v-if="loginErr" class="banner" style="margin-top:12px">{{loginErr}}</div>
    </div>
  </div>
</template>

<style scoped>
.lc-scrim.deal-signin { padding:14px; background:radial-gradient(ellipse at center,#fff 0%,#f1f7f2 80%); overflow:auto; grid-template-columns:minmax(0,1fr) }
.deal-signin .lc-modal { width:min(456px,100%); padding:0 28px 22px; border:1px solid #d5e2da; border-radius:20px; box-shadow:0 14px 54px #164b3014,0 3px 6px #18332208; overflow:hidden; font-family:var(--sans) }
.deal-signin .offer-head { margin:0 -28px }
.deal-signin .lc-modal .cls { z-index:1; color:#385e48; font:16px var(--sans); padding:5px }
.deal-caption { margin:21px auto 16px; font-size:15px; letter-spacing:-.02em }
.deal-signin .lc-modal .btn,.deal-signin .field input { font:500 14px var(--sans); min-height:43px; border-radius:9px }
.deal-signin .lc-modal .primary { background:#095935; color:#fff; border-color:#095935 }
.deal-signin .lc-modal .primary:hover { background:#064329 }
.deal-signin .sub { font:400 13px/1.5 var(--sans) }
@media(max-width:480px){ .deal-signin .lc-modal { padding-inline:18px } .deal-signin .offer-head { margin-inline:-18px } }
</style>
