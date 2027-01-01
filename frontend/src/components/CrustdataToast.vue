<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import { DEAL_END } from '../state/navigation.js'
import { sessionGet, sessionSet, storageGet, storageSet } from '../state/storage.js'
import lockup from '../assets/crustdata-lockup.png'

const props = defineProps<{ claimOpen: boolean }>()
const emit = defineEmits<{ open: [] }>()
const key = 'treg-crustdata-offer-2026'
const visible = ref(false)
let timer: number

function hide() {
  visible.value = false
  clearTimeout(timer)
  document.removeEventListener('visibilitychange', sync)
  window.removeEventListener('storage', sync)
}

function sync() {
  const remaining = DEAL_END - Date.now()
  if (remaining <= 0 || sessionGet(key) || storageGet(key)) return hide()
  visible.value = true
  clearTimeout(timer)
  timer = window.setTimeout(sync, Math.min(remaining, 2_147_483_647))
}

function dismiss() {
  storageSet(key, 'dismissed')
  hide()
}

function open() {
  if (Date.now() < DEAL_END) emit('open')
  else hide()
}

document.addEventListener('visibilitychange', sync)
window.addEventListener('storage', sync)
sync()
watch(() => props.claimOpen, opened => {
  if (opened && visible.value) {
    sessionSet(key, 'opened')
    hide()
  }
}, { immediate: true })
onUnmounted(hide)
</script>

<template>
  <div v-if="visible" class="app-toast deal-toast" role="status">
    <button type="button" class="claim" @click="open">
      <span class="mark"><img :src="lockup" alt=""></span>
      <span>
        <strong>35% off Crustdata credits</strong>
        <span class="ends">Claim by Dec 31, 11:59 pm PT <span aria-hidden="true">→</span></span>
      </span>
    </button>
    <button type="button" class="close-offer" aria-label="Dismiss Crustdata offer" @click="dismiss">
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3 3l10 10M13 3L3 13"/></svg>
    </button>
  </div>
</template>

<style scoped>
.deal-toast { z-index:40; flex-direction:row; gap:0; align-items:center; width:min(310px, calc(100vw - 36px)); padding:0; background:#f1fbf4; color:#0b251a; border-color:#c4dfce; border-radius:12px }
.deal-toast.above-chat { bottom:calc(96px + env(safe-area-inset-bottom, 0px)) }
:global(body:has([aria-modal="true"]) .deal-toast) { display:none }
.deal-toast button { display:flex; align-items:center; cursor:pointer; color:inherit; background:transparent; border:0; font:inherit; border-radius:9px }
.claim { padding:14px 0 14px 15px; flex:1; text-align:left; gap:12px }
.mark { flex:none; width:32px; overflow:hidden }
.mark img { display:block; height:28px; width:auto; max-width:none }
.claim strong { display:block; font-size:14px; font-weight:650; letter-spacing:-.025em }
.ends { display:block; margin-top:2px; font-size:12px; color:#226146 }
.claim:hover .ends { text-decoration:underline; text-underline-offset:3px }
.close-offer { padding:0; width:36px; height:36px; justify-content:center; margin-right:5px }
.close-offer:hover { background:#daefe1 }
</style>
