<script setup lang="ts">
import InfoTip from './InfoTip.vue'

defineProps<{ title: string, inputId?: string, errorId?: string, more?: string, error?: string, busy?: boolean }>()
</script>

<template>
  <div class="set-row">
    <div class="set-text">
      <h3>
        <label v-if="inputId" :for="inputId">{{title}}</label>
        <template v-else>{{title}}</template>
        <InfoTip v-if="more" :title="title" :text="more" />
        <span v-if="busy" role="status">Saving…</span>
      </h3>
      <p v-if="$slots.note" :id="inputId && inputId + '-note'"><slot name="note" /></p>
    </div>
    <div v-if="$slots.default" class="set-ctl"><slot /></div>
    <p v-if="error" :id="errorId || (inputId && inputId + '-err')" class="set-err" role="alert">{{error}}</p>
  </div>
</template>

<style>
.set-row { display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:center; gap:12px 24px; padding:16px var(--set-pad); }
.set-row + .set-row, .set-row + form { border-top:1px solid var(--line); }
.set-text { overflow-wrap:anywhere; }
.set-row h3 { display:flex; align-items:center; gap:4px; margin:0; font:500 14px/20px var(--sans); letter-spacing:0; }
.set-row h3 label { cursor:pointer; }
.set-row [role=status] { margin-left:4px; color:var(--muted); font:400 13px/20px var(--sans); }
.set-row .it .it-trigger { width:24px; height:24px; margin:-2px 0; outline-offset:0; }
.set-row .it-trigger svg { width:16px; height:16px; }
.set-text .it .it-tip { width:320px; font:400 13px/20px var(--sans); }
.set-text .it .it-tip strong { font-size:14px; }
.set-text p { margin:4px 0 0; max-width:72ch; color:var(--muted); font-size:13px; line-height:20px; text-wrap:pretty; }
.set-text code { font-size:12.5px; }
.set-text a { color:var(--ink); text-decoration:underline; text-decoration-color:var(--line2); text-underline-offset:3px; }
.set-text a:hover { text-decoration-color:currentColor; }
.set-ctl { display:flex; align-items:center; gap:8px; min-width:0; }
.set-err { grid-column:1/-1; margin:0 auto 0 0; color:var(--red); font-size:13px; overflow-wrap:anywhere; }

@media (max-width:640px) {
  .set-row { gap:12px 16px; }
  .set-row:has(.set-in) { grid-template-columns:minmax(0,1fr); }
  .set-row:has(.ta-sw) { align-items:start; }
  .set-text { position:relative; }
  .set-text .it { position:static; }
  .set-text .it .it-tip { left:0; max-width:calc(100vw - 64px); }
}
</style>
