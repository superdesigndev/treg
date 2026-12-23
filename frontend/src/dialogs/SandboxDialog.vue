<script>
import { useDashboard } from '../state/context'
export default { setup: useDashboard }
</script>

<template>
<div class="scrim" role="dialog" aria-modal="true" aria-labelledby="sandbox-dialog-title" v-dialog="closeSandboxDialog" @click.self="closeSandboxDialog">
  <div class="modal sandbox-dialog">
    <template v-if="sandboxDialog.action==='extend'">
      <h3 id="sandbox-dialog-title">Add time to “{{sandboxDialog.sandbox.display_name||sandboxDialog.sandbox.upstream_id}}”</h3>
      <p class="sub">It keeps running with everything in it, up to 4 hours in total.</p>
      <label for="sandbox-minutes">Time to add</label>
      <select id="sandbox-minutes" class="pl-select" v-model.number="sandboxDialog.minutes" :disabled="sandboxDialog.busy"><option v-for="m in sandboxDialog.choices" :key="m" :value="m">{{sandboxMinutesText(m)}}</option></select>
      <dl>
        <dt>Ends</dt><dd>{{sandboxNewEnd(sandboxDialog)}}</dd>
        <template v-if="sandboxExtraCost(sandboxDialog)"><dt>You pay now</dt><dd>{{sandboxExtraCost(sandboxDialog)}}</dd></template>
      </dl>
    </template>
    <template v-else>
      <h3 id="sandbox-dialog-title">Destroy “{{sandboxDialog.sandbox.display_name||sandboxDialog.sandbox.upstream_id}}”?</h3>
      <p class="sub">It stops now and everything in it is deleted. The time you already paid for is not refunded.</p>
    </template>
    <p v-if="sandboxDialog.error" class="banner" role="alert">{{sandboxDialog.error}}</p>
    <footer><button class="btn sm" :disabled="sandboxDialog.busy" @click="closeSandboxDialog">Cancel</button><button class="btn sm" :class="sandboxDialog.action==='extend'?'primary':'danger'" :disabled="sandboxDialog.busy" @click="submitSandboxDialog">{{sandboxDialog.busy?'Working…':sandboxDialog.action==='extend'?'Add time':'Destroy sandbox'}}</button></footer>
  </div>
</div>
</template>

<style scoped>
.sandbox-dialog { width: min(470px, 94vw); padding: 18px 20px; }
.sandbox-dialog h3 { margin: 0; overflow-wrap: anywhere; }
.sandbox-dialog p { margin: 12px 0 0; }
.sandbox-dialog label { display: block; margin: 16px 0 6px; font-size: 13px; }
.sandbox-dialog .pl-select { width: 100%; height: 40px; min-height: 0; padding-left: 14px; border: 1px solid var(--line2); border-radius: 10px; box-shadow: none; font-size: 13px; }
.sandbox-dialog .pl-select:focus-visible { outline: none; border-color: var(--ink); box-shadow: 0 0 0 .5px var(--ink); }
.sandbox-dialog dl { display: grid; grid-template-columns: auto 1fr; gap: 9px 16px; margin: 14px 0 0; padding: 12px 14px; border: 1px solid var(--line); border-radius: 12px; font-size: 13px; }
.sandbox-dialog dt { color: var(--muted); }
.sandbox-dialog dd { margin: 0; text-align: right; }
.sandbox-dialog footer { display: flex; justify-content: flex-end; gap: 6px; margin-top: 20px; }
</style>
