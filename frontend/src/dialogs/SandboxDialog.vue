<script>
import { useDashboard } from '../state/context'
export default { setup: useDashboard }
</script>

<template>
<div class="scrim" role="dialog" aria-modal="true" aria-labelledby="sandbox-dialog-title" v-dialog="closeSandboxDialog" @click.self="closeSandboxDialog">
  <div class="modal" style="width:min(470px,94vw);padding:18px 20px">
    <div class="hd"><b id="sandbox-dialog-title">{{sandboxDialog.action==='extend'?'Extend sandbox':'Destroy sandbox'}}</b><button class="btn sm ico" @click="closeSandboxDialog" aria-label="Close">✕</button></div>
    <template v-if="sandboxDialog.action==='extend'">
      <div class="field" style="margin-top:14px"><label for="sandbox-minutes">Time to add to {{sandboxDialog.sandbox.display_name||sandboxDialog.sandbox.upstream_id}}</label>
        <select id="sandbox-minutes" v-model.number="sandboxDialog.minutes"><option v-for="m in sandboxDialog.choices" :key="m" :value="m">{{m<60?m+' minutes':(m%60?Math.floor(m/60)+' h '+m%60+' min':m/60+(m===60?' hour':' hours'))}}</option></select></div>
      <p class="muted" style="margin:10px 0 0">Your team pays for the added time now{{sandboxExtraCost(sandboxDialog)?', '+sandboxExtraCost(sandboxDialog):''}}. A sandbox lasts 4 hours at most.</p>
    </template>
    <p v-else style="margin:14px 0 0">Destroy <b>{{sandboxDialog.sandbox.display_name||sandboxDialog.sandbox.upstream_id}}</b> now? Everything in it is deleted, and the time already paid for is not refunded.</p>
    <p v-if="sandboxDialog.error" class="err" role="alert" style="margin:10px 0 0">{{sandboxDialog.error}}</p>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:18px"><button class="btn sm" :disabled="sandboxDialog.busy" @click="closeSandboxDialog">Cancel</button><button class="btn sm" :class="sandboxDialog.action==='extend'?'primary':'danger'" :disabled="sandboxDialog.busy" @click="submitSandboxDialog">{{sandboxDialog.busy?'Working…':sandboxDialog.action==='extend'?'Add time':'Destroy sandbox'}}</button></div>
  </div>
</div>
</template>
