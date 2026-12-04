<script>
import { useDashboard } from '../state/context'
import PageTabs from './PageTabs.vue'

// The head of the two Connections pages: the team's own accounts and keys, and the accounts its
// customers connected through its connect links. One hero, one tab row, the catalog's.
export default {
  components: { PageTabs },
  props: { current: { type: String, required: true } },
  setup: useDashboard,
  computed: {
    // treg turns customers on per team. Off, the page still opens by its address to remove them.
    tabs() {
      const on = this.endUsersOn || this.current === 'customers'
      return [
        { key: 'connections', label: 'Your connections' },
        ...(on ? [{ key: 'customers', label: 'Your customers' }] : []),
      ]
    },
  },
}
</script>

<template>
<header class="pl-hero">
  <h1>Connections</h1>
  <p class="pl-lede"><slot /></p>
</header>
<PageTabs label="Connections" :tabs="tabs" :current="current" @select="go" />
</template>
