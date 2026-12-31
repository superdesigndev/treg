<script>
import { useDashboard } from '../../state/context'
import Avatar from '../../components/ui/Avatar.vue'
import AvatarEdit from '../../components/ui/AvatarEdit.vue'
import SettingRow from '../../components/ui/SettingRow.vue'
import { IMAGE_RULES, imageProblem, uploadImage } from '../../images'

// The active team's avatar (Team settings, owners and admins). Upload stages the file, then
// PUT /orgs/{id}/avatar makes it the team's; no key clears it back to initials.
export default {
  components: { Avatar, AvatarEdit, SettingRow },
  setup: useDashboard,
  data: () => ({ taBusy: false, taErr: '', taOff: false, taHint: IMAGE_RULES.team_avatar.hint }),
  methods: {
    async taSet(key) {
      const org = this.activeOrg
      const r = await this.api('/orgs/' + this.activeOrgId + '/avatar', {
        method: 'PUT', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ key }) })
      const row = this.myOrgs.find(o => o.org_id === org.org_id)
      if (row) row.avatar_url = r.avatar_url
    },
    async taUpload(event) {
      const input = event.target, file = input.files && input.files[0]
      input.value = ''
      if (!file) return
      this.taErr = imageProblem('team_avatar', file)
      if (this.taErr) return
      this.taBusy = true
      try { await this.taSet((await uploadImage('team_avatar', file, this.headers())).key) }
      catch (e) { if (e.status === 503) this.taOff = true; else this.taErr = e.detail || 'The avatar could not be saved.' }
      finally { this.taBusy = false }
    },
    async taRemove() {
      this.taBusy = true; this.taErr = ''
      try { await this.taSet(null) }
      catch (e) { this.taErr = e.detail || 'The avatar could not be removed.' }
      finally { this.taBusy = false }
    },
  },
}
</script>

<template>
<SettingRow title="Avatar" :error="taErr" :busy="taBusy">
  <template #note>
    <template v-if="!uploadsOn || taOff">Uploads are off on this registry, so the team shows its initials.</template>
    <template v-else>{{taHint}}</template>
  </template>
  <Avatar v-if="!uploadsOn || taOff" :name="activeName" :size="40" />
  <template v-else>
    <button v-if="activeOrg && activeOrg.avatar_url" class="btn" :disabled="taBusy" @click="taRemove">Remove</button>
    <AvatarEdit :src="activeOrg && activeOrg.avatar_url" :name="activeName" :size="40" :busy="taBusy" label="Team avatar" @file="taUpload" />
  </template>
</SettingRow>
</template>
