<script>
import { useDashboard } from '../state/context'
export default { setup: useDashboard }
</script>

<template>
  <div class="scrim" role="dialog" aria-modal="true" aria-labelledby="account-title"
       v-dialog="() => { accountAsk=null }" @click.self="accountAsk=null">
    <div class="modal" style="padding:16px;width:min(520px,94vw)">
      <h3 id="account-title">Reconnect {{accountAsk.provider.display_name}}?</h3>
      <p>Choose a tool to keep its name and automations. Sign in with the original account.
        Treg can’t verify which login you used before.</p>
      <div class="method-grid">
        <div v-for="choice in accountAsk.choices" :key="choice.id">
          <button class="btn sm" :disabled="!choice.keeps_access" @click="chooseAccount(choice)">
            Reconnect {{choice.name}}<template v-if="choice.resource_name"> · {{choice.resource_name}}</template>
          </button>
          <p v-if="!choice.keeps_access" class="sub">Choose a higher access level to keep this tool’s permissions.</p>
        </div>
      </div>
      <div class="row">
        <button class="btn sm" @click="accountAsk=null">Cancel</button>
        <button class="btn sm" @click="chooseAccount(null)">Add a separate account</button>
      </div>
    </div>
  </div>
</template>
