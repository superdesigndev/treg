<script setup lang="ts">
import InfoTip from './InfoTip.vue'

// One setting: its name and a line about it on the left, its control on the right.
// `stack` puts a control that needs the width (a form, a list) underneath.
defineProps<{ title: string, more?: string, error?: string, stack?: boolean }>()
</script>

<template>
  <div class="set-row" :class="{ stack }">
    <div class="set-text">
      <h3>{{title}}<InfoTip v-if="more" :title="title" :text="more" /></h3>
      <p v-if="$slots.note"><slot name="note" /></p>
    </div>
    <div v-if="$slots.default" class="set-ctl"><slot /></div>
    <p v-if="error" class="set-err" role="alert">{{error}}</p>
  </div>
</template>

<style>
.set { display:grid; grid-template-columns:200px minmax(0,1fr); gap:16px 48px; max-width:1080px; padding:32px 0; border-top:1px solid var(--line); }
.set:first-child { border-top:0; padding-top:16px; }
.set > header h2 { margin:0; font-size:15px; font-weight:500; line-height:1.4; }
.set > header p { margin:4px 0 0; color:var(--muted); font-size:13px; line-height:1.5; text-wrap:pretty; }
.set-card { min-width:0; border:1px solid var(--line2); border-radius:10px; background:var(--surface); }
.set-row { display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:center; gap:12px 32px; padding:16px 20px; }
.set-row + .set-row, .set-row + form, .set-foot { border-top:1px solid var(--line); }
.set-row h3 { display:flex; align-items:center; gap:4px; margin:0; font-size:14px; font-weight:500; line-height:20px; letter-spacing:0; }
.set-row p { margin:2px 0 0; max-width:60ch; color:var(--muted); font-size:13px; line-height:1.5; }
.set-row p code { font-size:12px; white-space:nowrap; }
.set-row p a { color:var(--ink); text-decoration:underline; text-underline-offset:2px; }
.set-row .set-err, .set-foot .set-err { grid-column:1/-1; margin:0; color:var(--red); }
.set-ctl { display:flex; align-items:center; gap:8px; }
.set-row.stack { grid-template-columns:minmax(0,1fr); }
.set-foot { display:flex; align-items:center; justify-content:flex-end; gap:12px; padding:12px 20px; }
.set-foot .set-err { margin-right:auto; font-size:13px; }
.set-in { height:36px; min-width:0; padding:0 11px; border:1px solid var(--line2); border-radius:8px; background:var(--surface); color:var(--ink); font:400 13px var(--sans); }
.set-in::placeholder { color:var(--muted2); }
.set-in:disabled { opacity:.6; }
.set-ctl > .set-in { width:280px; }
.set-ctl > .set-usd { width:128px; }
.set-usd { display:inline-flex; align-items:center; width:128px; padding:0 0 0 11px; }
.set-usd:focus-within { outline:2px solid var(--ink); outline-offset:2px; }
.set-usd > span { color:var(--muted); }
.set-usd input { flex:1; width:0; height:100%; padding:0 8px 0 5px; border:0; outline:0; background:none; color:inherit; font:inherit; font-variant-numeric:tabular-nums; appearance:textfield; -moz-appearance:textfield; }
.set-usd input::placeholder { color:var(--muted2); }
.set-usd input::-webkit-inner-spin-button { display:none; }
.set-ctl .btn, .set-foot .btn { min-height:36px; border-radius:8px; }
@media (max-width:820px) {
  .set { grid-template-columns:minmax(0,1fr); padding:24px 0; }
}
@media (max-width:600px) {
  .set-row { padding:14px 16px; }
  .set-row:has(.set-in) { grid-template-columns:minmax(0,1fr); }
  .set-row:has(.ta-sw) { gap:12px 16px; align-items:start; }
  .set-ctl > .set-in { flex:1; }
  .set-foot { padding:12px 16px; }
}
</style>
