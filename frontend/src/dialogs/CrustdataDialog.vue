<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref } from 'vue'
import { useDashboard } from '../state/context'
import { DEAL_PATH } from '../state/navigation.js'
import CrustdataHeader from '../components/CrustdataHeader.vue'

const vm = useDashboard()
const team = vm.activeOrgId
const key = ref('')
const busy = ref(false)
const loading = ref(true)
const failed = ref(false)
const error = ref('')
const connected = ref(false)
const replacing = ref(false)
const done = ref(false)
const panel = ref<HTMLElement>()
const checkout = ref('')
const deadline = ref<number>()
const expired = ref(false)
const prompts = [
  'Use Crustdata to find the current role and company for this LinkedIn profile: [paste URL].',
  'Use Crustdata to look up stripe.com and summarize its headcount and headquarters.',
  'Use Crustdata to find 5 AI infrastructure companies based in San Francisco.',
]
let mounted = true
onUnmounted(() => { mounted = false; key.value = '' })

async function load() {
  if (!team) return
  loading.value = true
  failed.value = false
  try {
    const started = Date.now()
    const [offer, accounts] = await Promise.all([vm.api('/crustdata-deal/checkout'), vm.api('/connections')])
    deadline.value = started + offer.remaining_ms
    expired.value = deadline.value! <= Date.now()
    checkout.value = offer.url
    const saved = accounts.find((c: {provider: string}) => c.provider === 'crustdata')
    connected.value = !!saved
    replacing.value = saved?.health === 'invalid'
  } catch {
    failed.value = true
  } finally {
    loading.value = false
  }
}
onMounted(load)

function leave(view = 'start') {
  if (busy.value) return
  vm.crustdataDeal = false
  if (location.pathname !== DEAL_PATH) {
    if (view !== 'start') vm.go(view)
    return
  }
  vm.go(view, true)
  history.replaceState({view}, '', vm.tabUrl(view))
}

async function finish() {
  done.value = true
  await nextTick()
  panel.value?.focus()
  panel.value?.scrollTo(0, 0)
}

async function connect() {
  if (!key.value.trim() || busy.value || !vm.canRegister || team !== vm.activeOrgId) return
  busy.value = true
  error.value = ''
  try {
    await vm.api('/connections/token', {
      method: 'POST', headers: {'content-type':'application/json'},
      body: JSON.stringify({provider:'crustdata', token:key.value.trim()}),
    })
    if (!mounted || team !== vm.activeOrgId) return
    void vm.loadAll()
    await finish()
  } catch (err) {
    const status = (err as {status?: number}).status
    error.value = status === 403 ? 'Ask a team admin to connect Crustdata.' :
      status === 400 || status === 422 ? 'Check your Crustdata API key and paste it again.' :
      'Could not verify your key. Please try again.'
  } finally {
    key.value = ''
    busy.value = false
  }
}
</script>

<template>
  <div class="scrim deal-scrim" @click.self="leave()">
    <section ref="panel" class="deal" role="dialog" aria-modal="true" tabindex="-1"
      :aria-label="done ? 'Crustdata connected' : 'Crustdata credits'" v-dialog="() => leave()">
      <button class="dismiss" type="button" :disabled="busy" aria-label="Close" @click="leave()">✕</button>
      <CrustdataHeader :done="done" :deadline="deadline" @expired="expired=true"/>
      <div v-if="done" class="content">
        <h3>Try these prompts in your agent</h3>
        <p>Copy a prompt and paste it into your agent. Running it can use Crustdata credits.</p>
        <button v-for="(prompt, i) in prompts" :key="prompt" class="prompt" @click="vm.copyStart(prompt,'crustdata-'+i)">
          {{ prompt }} <span>{{ vm.startCopied==='crustdata-'+i ? 'Copied' : 'Copy' }}</span>
        </button>
        <p v-if="vm.startCopyError" role="alert">Select the prompt text to copy it manually.</p>
        <button class="action" @click="leave('catalog')">View full catalog →</button>
      </div>
      <div v-else-if="!team" class="content">
        <p>Select or create a team before connecting Crustdata.</p>
        <button class="action" @click="leave('orgs')">Go to team settings →</button>
      </div>
      <div v-else-if="failed" class="content">
        <p role="alert">Couldn’t load your Crustdata offer.</p>
        <button class="action" @click="load">Try again</button>
      </div>
      <div v-else-if="loading" class="content" role="status">Checking your team’s connection…</div>
      <div v-else class="content">
        <section v-if="!expired" class="step">
          <span class="number">1</span>
          <h3>Buy credits on Crustdata</h3>
          <p>Choose any amount. Confirm the 35% discount before you pay, then return here.</p>
          <a v-if="checkout" class="purchase" :href="checkout" target="_blank" rel="noopener noreferrer"
             @click="Date.now() >= deadline! && $event.preventDefault()">{{ checkout === 'https://crustdata.com/' ? 'Open Crustdata' : 'Buy Crustdata credits' }} ↗</a>
          <template v-else>
            <button class="purchase" disabled>Buy Crustdata credits ↗</button>
            <p role="status">The checkout link isn’t available yet.</p>
          </template>
        </section>
        <section class="step" :class="{single:expired}">
          <span v-if="!expired" class="number">2</span>
          <h3>Connect your Crustdata API key</h3>
          <p v-if="connected && !replacing">Crustdata is already connected to <b>{{ vm.activeName }}</b>.</p>
          <p v-else-if="!vm.canRegister">Ask a member of <b>{{ vm.activeName }}</b> with permission to connect a key.</p>
          <template v-else>
            <p><a href="https://app.crustdata.com/team" target="_blank" rel="noopener noreferrer">Get your key ↗</a>
              and paste it below to connect Crustdata to your team, <b>{{ vm.activeName }}</b>.</p>
            <p v-if="replacing" role="alert">This will replace your team’s existing Crustdata key.</p>
            <form @submit.prevent="connect">
              <input v-model="key" type="password" autocomplete="off" autocapitalize="off" spellcheck="false"
                aria-label="Crustdata API key" class="ph-no-capture" placeholder="Paste Crustdata API key" :disabled="busy" @input="error=''">
              <p v-if="error" role="alert">{{ error }}</p>
              <button class="action" :disabled="busy || !key.trim()">{{ busy ? 'Verifying key…' : replacing ? 'Replace key and finish →' : 'Connect and finish →' }}</button>
            </form>
          </template>
          <button v-if="connected && !replacing" class="action" @click="finish">Use connected account →</button>
          <button v-if="connected && vm.canRegister" class="switch" :disabled="busy"
            @click="replacing=!replacing; key=''; error=''">{{ replacing ? 'Cancel' : 'Use a different key' }}</button>
        </section>
      </div>
    </section>
  </div>
</template>

<style scoped>
.scrim.deal-scrim { display:grid; place-items:center; padding:14px; background:#10271e65; backdrop-filter:blur(5px); z-index:90 }
.deal { --text:#11261c; box-sizing:border-box; position:relative; width:min(490px,calc(100vw - 28px)); max-height:calc(100dvh - 28px); overflow:auto; overscroll-behavior:contain; border-radius:20px; background:white; color:var(--text); box-shadow:0 18px 70px #071c1540; font:14px/1.5 var(--sans); text-align:left; overflow-wrap:anywhere }
.deal:focus { outline:none }
.dismiss { position:absolute; z-index:1; right:10px; top:10px; height:32px; width:32px; color:#365845; cursor:pointer; font-size:16px; background:none; border:0 }
.content { padding:24px 28px 28px }
.step { position:relative; padding-left:37px }
.step.single { padding:0 }
.step + .step { border-top:1px solid #e2e9e5; margin-top:22px; padding-top:21px }
.number { position:absolute; left:0; display:grid; place-items:center; font:500 13px 'DM Mono',monospace; background:#def5e6; color:#0b583a; width:25px; height:25px; border-radius:50% }
.deal h3 { font:630 18px/1.4 var(--sans); color:var(--text); letter-spacing:-.035em; margin:0 }
.deal p { margin:6px 0 14px; color:#4e6057; font:14px/1.5 var(--sans) }
.deal a,.switch { color:#07633c; text-decoration:underline; text-underline-offset:3px; font-weight:600 }
.deal button,.deal input,.deal .purchase { font-family:var(--sans); cursor:pointer }
.deal .purchase,.action,.deal input { display:flex; align-items:center; justify-content:center; width:100%; min-height:44px; font-size:14px; font-weight:600; border-radius:9px; text-decoration:none; background:white; color:var(--text); border:1px solid #c3d3ca; padding:10px 12px }
.deal input { cursor:text; font-weight:400; font-size:16px; color-scheme:light }
.deal input::placeholder { color:#68786e; font-size:14px }
.deal .action { background:#095935; color:white; border-color:#095935; margin-top:12px }
.deal .action:enabled:hover { background:#064329 }
.deal .purchase:hover,.prompt:hover { background:#effaf2; border-color:#488667 }
.deal button:disabled { opacity:.56; cursor:not-allowed }
.deal [role=alert] { color:#a52a22 }
.switch { border:0; background:none; margin:12px auto 0; display:block }
.prompt { display:flex; text-align:left; align-items:center; justify-content:space-between; gap:15px; font-size:14px; line-height:1.4; user-select:text; background:white; border:1px solid #dbe4de; padding:13px; width:100%; margin-bottom:9px; border-radius:10px; color:inherit }
.prompt span { flex:none; white-space:nowrap; color:#08643c; font-weight:600; font-size:13px }
@media(max-width:480px) { .content { padding:20px 16px } .step { padding-left:31px } .deal h3 { font-size:17px } }
</style>
