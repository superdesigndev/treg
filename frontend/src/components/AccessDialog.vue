<script setup lang="ts">
// The shell of the Team page's access dialogs: a fixed header and footer around a scrolling body, a
// full sheet on a phone. `escape` runs first on Escape and keeps the dialog open when it returns true.
import { onMounted, ref } from 'vue'

const props = defineProps<{
  title: string
  summary: string
  action: string
  busy?: boolean
  disabled?: boolean
  error?: string
  escape?: () => boolean | undefined
}>()
const emit = defineEmits<{ close: [], submit: [] }>()
const root = ref<HTMLElement | null>(null)
const onEscape = () => { if (!props.escape?.()) emit('close') }
// v-dialog has run by now: with no field to start in it focused the dialog itself, and the chosen
// access is the better place to start.
onMounted(() => {
  if (document.activeElement === root.value) root.value?.querySelector<HTMLElement>('input[type=radio]:checked')?.focus({ preventScroll: true })
})
</script>

<template>
<div class="scrim ta-scrim" @mousedown.self="emit('close')">
  <div ref="root" v-dialog="onEscape" class="ta-dlg" role="dialog" aria-modal="true" aria-labelledby="access-dialog-title">
    <div class="ta-hd"><h2 id="access-dialog-title">{{title}}</h2><button type="button" class="ta-x" aria-label="Close" @click="emit('close')">×</button></div>
    <div class="ta-bd"><slot /></div>
    <div v-if="error || $slots.error" class="ta-err" role="alert"><slot name="error">{{error}}</slot></div>
    <div class="ta-ft">
      <p aria-live="polite">{{summary}}</p>
      <div class="ta-acts">
        <button type="button" class="btn" @click="emit('close')">Cancel</button>
        <button type="button" class="btn primary" :disabled="busy || disabled" @click="emit('submit')">{{action}}</button>
      </div>
    </div>
  </div>
</div>
</template>

<style>
.ta-scrim{grid-template-columns:minmax(0,1fr);padding:20px;background:#1a1a1a73}
:root:not([data-theme=light]) .ta-scrim{background:#0009}
.ta-dlg{display:flex;flex-direction:column;width:min(620px,100%);min-width:0;max-height:calc(100dvh - 40px);border:1px solid var(--line);border-radius:var(--r);background:var(--surface);
  color:var(--ink);font-family:var(--sans);font-size:13.5px;line-height:1.5;box-shadow:var(--shadow-lg)}
.ta-hd{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 22px;border-bottom:1px solid var(--line)}
.ta-hd h2{min-width:0;margin:0;font-size:16px;font-weight:600;letter-spacing:0;overflow-wrap:anywhere}
.ta-x{flex:none;width:32px;height:32px;margin-right:-8px;padding:0;border:0;border-radius:8px;background:none;color:var(--ink);font-size:18px;line-height:1}
.ta-x:hover{background:var(--hover)}
.ta-bd{flex:1;min-height:0;padding:20px 22px;overflow:auto;overscroll-behavior:contain}
.ta-err{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 22px;border-top:1px solid var(--line);background:color-mix(in srgb,var(--red) 9%,transparent);color:var(--red);font-size:12.5px;overflow-wrap:anywhere}
.ta-ft{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:14px 22px;border-top:1px solid var(--line)}
.ta-ft p{margin:0;font-size:12.5px;overflow-wrap:anywhere}
.ta-acts{display:flex;flex:none;gap:8px}
@media (max-width:600px){
  .ta-scrim{padding:0}
  .ta-dlg{width:100%;height:100dvh;max-height:100dvh;border:0;border-radius:0}
  .ta-hd,.ta-bd,.ta-err,.ta-ft{padding-left:16px;padding-right:16px}
  .ta-ft{flex-direction:column;align-items:stretch;padding-bottom:calc(14px + env(safe-area-inset-bottom,0px))}
  .ta-acts .btn{flex:1;min-height:40px}
}
</style>
