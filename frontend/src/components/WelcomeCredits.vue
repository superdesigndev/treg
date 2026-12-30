<script setup lang="ts">
import { ref } from 'vue'

defineProps<{
  limit?: number
  credit: string | null
  campaign: boolean
}>()
defineEmits<{ reveal: [] }>()
const details = ref(false)
const sheet = ref<HTMLElement>()

function origin() {
  if (details.value || !sheet.value) return
  return Array.from(sheet.value.querySelectorAll('i'), dot => dot.getBoundingClientRect())
}

defineExpose({ origin })
</script>

<template>
  <button type="button" class="wc-flip" aria-controls="welcome-credits" :aria-expanded="details"
          @click="details = !details; if (details) $emit('reveal')">
    {{ details ? 'Show amounts' : 'How free calls work' }}
    <svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
      <path d="M2.5 6.5a5.7 5.7 0 0 1 10.2-2L14 6M14 2v4h-4M13.5 9.5a5.7 5.7 0 0 1-10.2 2L2 10m0 4v-4h4"/>
    </svg>
  </button>
  <div id="welcome-credits" class="wc-ticket" :class="{ reversed: details }" aria-live="polite" aria-atomic="true">
    <div class="wc-front" :inert="details">
      <div class="wc-daily">
        <div class="wc-calendar" aria-hidden="true">
          <div ref="sheet" class="wc-sheet">
            <b>00:00</b>
            <i v-for="n in 35" :key="n" :style="{ '--order': n - 1 }"></i>
          </div>
          <div class="wc-sheet wc-yesterday">
            <b>23:59</b>
            <i v-for="n in 35" :key="n"></i>
          </div>
        </div>
        <div v-if="limit" class="wc-count">
          <strong>{{ limit }}</strong>
          <span>{{ limit === 1 ? 'free call a day' : 'free calls a day' }}</span>
        </div>
        <div v-else class="wc-count wc-unknown">
          <strong>Free calls</strong>
          <span>every day</span>
        </div>
      </div>
      <div v-if="credit" class="wc-credit">
        <span class="wc-plus" aria-hidden="true">+</span>
        <strong>{{ credit }}</strong>
        <span>for paid calls</span>
        <small v-if="campaign">From your link</small>
      </div>
    </div>
    <div class="wc-rules" :inert="!details">
      <p>Ask your agent to add <code>:free</code> to a supported tool ID. Free calls never spend credit or switch to paid calls.</p>
      <p>Calls refill at <b>00:00 UTC</b>. Some tools have lower daily limits.</p>
    </div>
  </div>
</template>
