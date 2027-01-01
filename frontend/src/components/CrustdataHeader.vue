<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { DEAL_END } from '../state/navigation.js'
import BrandMark from './BrandMark.vue'
import lockup from '../assets/crustdata-lockup.png'

const props = defineProps<{ deadline?: number, done?: boolean }>()
const emit = defineEmits<{ expired: [] }>()
const now = ref(Date.now())
const timer = window.setInterval(() => { now.value = Date.now() }, 1000)
onUnmounted(() => clearInterval(timer))
const seconds = computed(() => Math.max(0, Math.ceil(((props.deadline ?? DEAL_END) - now.value) / 1000)))
watch(seconds, value => { if (value === 0) emit('expired') }, { immediate:true })
const clock = computed(() => {
  const s = seconds.value
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60].map(n => String(n).padStart(2, '0')).join(':')
})
</script>

<template>
  <header class="offer-head">
    <div class="partners"><BrandMark/>Treg<i/><img :src="lockup" alt="Crustdata"></div>
    <h2 v-if="done">Crustdata is connected</h2>
    <template v-else-if="seconds">
      <h2>Claim <strong>35% off</strong><br>Crustdata credits</h2>
      <div class="timing">
        <span role="timer" aria-label="Time remaining">
          <svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="10" cy="10" r="8"/><path d="M10 5v5l3 2"/></svg>
          {{ clock }}
        </span>
        Ends Dec 31, 11:59 pm PT
      </div>
    </template>
    <template v-else>
      <h2>This offer has ended</h2>
      <p>You can still connect your Crustdata account to Treg.</p>
    </template>
  </header>
</template>

<style scoped>
.offer-head { background:#f1fbf4; color:#0b251a; padding:26px 14px 22px; text-align:center; position:relative; isolation:isolate; border-bottom:1px solid #d9eade }
.offer-head::before { content:''; position:absolute; inset:0; z-index:-1; background:radial-gradient(#2e97544d 1px,transparent 1.5px) 0 0 / 10px 10px; mask-image:linear-gradient(90deg,#000,transparent 24%,transparent 76%,#000) }
.partners,.timing,.timing span { display:flex; align-items:center; justify-content:center }
.partners { font:680 21px/1 var(--sans); letter-spacing:-.055em; color:#101611; gap:6px; margin-bottom:16px }
.partners .brand-mark { --inverse:#090b0a; --inverse-ink:white; font-size:12px }
.partners i { width:1px; height:22px; background:#b5cbbf; margin:0 9px }
.partners img { height:23px; width:auto }
.offer-head h2 { margin:0; font:600 clamp(28px,6.7vw,36px)/1.1 var(--sans); letter-spacing:-.046em; color:inherit }
.offer-head strong { font:400 1.06em/.96 'Geist Pixel',monospace; color:#067042; letter-spacing:-.05em }
.offer-head p { margin:10px auto 0; font-size:14px; line-height:1.4 }
.timing { font:500 13px/1.25 var(--sans); color:#275040; gap:9px; margin-top:16px; flex-wrap:wrap }
.timing span { gap:6px; font:500 13px/1.2 'DM Mono',monospace; background:#d2f3dd; color:#085634; padding:6px 9px; border-radius:7px }
</style>
