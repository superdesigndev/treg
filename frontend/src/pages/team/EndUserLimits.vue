<script>
import { useDashboard } from '../../state/context'
import { limitOf, wireOf } from './managedAuth'

const FIELDS = [
  { key: 'calls_per_day', label: 'Calls per day', unit: 1, step: 1 },
  { key: 'daily_cap_micro', label: 'Dollars per day', unit: 1e6, step: 'any' },
]

// One end user's own limits. Each follows the team's limit until it gets its own.
export default {
  props: { endUser: { type: Object, required: true } },
  setup: useDashboard,
  data() {
    return { FIELDS, eulErr: '', eulBusy: false, eulSaved: false,
      eulDraft: Object.fromEntries(FIELDS.map(f => [f.key, limitOf(this.endUser.limits?.[f.key], f.unit)])) }
  },
  methods: {
    async eulSave() {
      const body = Object.fromEntries(FIELDS.map(f => [f.key, wireOf(this.eulDraft[f.key], f.unit)]))
      this.eulErr = ''; this.eulSaved = false
      if (Object.values(body).some(Number.isNaN)) { this.eulErr = 'Enter a number from 0 up.'; return }
      this.eulBusy = true
      try { await this.saveEndUserLimits(this.endUser.end_user, body); this.eulSaved = true }
      catch (e) { this.eulErr = this._errMsg(e, 'Could not save the limits.') }
      finally { this.eulBusy = false }
    },
  },
}
</script>

<template>
<form class="eul" :aria-label="'Limits for '+endUser.end_user" @submit.prevent="eulSave" @input="eulSaved=false">
  <div v-for="f in FIELDS" :key="f.key" class="eul-f">
    <span class="muted">{{f.label}}</span>
    <select v-model="eulDraft[f.key].mode" class="msel" :aria-label="f.label">
      <option value="team">Team limit</option><option value="none">No limit</option><option value="own">Custom</option>
    </select>
    <input v-if="eulDraft[f.key].mode==='own'" v-model="eulDraft[f.key].value" class="msel" type="number" min="0" :step="f.step" :aria-label="f.label+', custom'">
  </div>
  <button class="btn sm" :disabled="eulBusy">{{eulBusy ? '…' : eulSaved ? 'Saved' : 'Save limits'}}</button>
  <span v-if="eulErr" class="eul-err" role="alert">{{eulErr}}</span>
</form>
</template>

<style scoped>
.eul { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 18px; font-size: 13px; }
.eul-f { display: flex; align-items: center; gap: 8px; }
.eul-f input { width: 90px; }
.eul-err { color: var(--red); }
</style>
