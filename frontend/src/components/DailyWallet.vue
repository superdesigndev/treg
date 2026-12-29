<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { resetNote } from '../resetNote'

const props = defineProps<{
  calls: { left: number, limit: number, unavailable_until?: string | null } | null
  balance: string | null
  glance: string | null
  canTopup: boolean
}>()
const emit = defineEmits<{ refresh: [], pay: [] }>()
const trigger = ref<HTMLButtonElement>()
const open = ref(false)
const resume = computed(() => Date.parse(props.calls?.unavailable_until ?? ''))
const paused = computed(() => resume.value ? 'Paused until ' + new Date(resume.value).toISOString().slice(11, 16) + ' UTC' : '')
const label = computed(() => {
  const { balance, calls } = props
  const free = calls ? `${calls.left} free ${calls.left === 1 ? 'call' : 'calls'} left today` : 'free calls every day'
  return [balance && 'Balance ' + balance, free, paused.value].filter(Boolean).join(', ')
})

const rows = 5, columns = 7, total = rows * columns
const pixels = computed(() => {
  if (!props.calls) return []
  const filled = props.calls.left * total / props.calls.limit
  return Array.from({ length: total }, (_, i) => ({
    '--column': columns - 1 - Math.floor(i / rows),
    '--row': (rows - 1) / 2 - i % rows,
    '--position': (total - 1 - i) / (total - 1),
    '--fill': Math.max(0, Math.min(1, filled - i)) * 100 + '%',
  }))
})

watch(() => props.calls, (calls, _, cleanup) => {
  if (!calls) return
  const now = Date.now()
  const midnight = new Date(now).setUTCHours(24, 0, 0, 0)
  const next = resume.value > now ? Math.min(resume.value, midnight) : midnight
  const spread = 5_000 + Math.random() * 50_000
  const timer = window.setTimeout(() => { if (!document.hidden) emit('refresh') }, next - now + spread)
  cleanup(() => window.clearTimeout(timer))
}, { immediate: true })

const matrix = ref<HTMLElement>()

function collect(origin: DOMRect[]) {
  if (!matrix.value || open.value || matchMedia('(prefers-reduced-motion: reduce)').matches) return
  const dots = Array.from(matrix.value.children)
  if (dots.length !== total || origin.length !== total) return
  const { right, top } = matrix.value.getBoundingClientRect()
  const { clientWidth, clientHeight } = dots[0]
  const target = dots.map(dot => dot.getBoundingClientRect())
  dots.forEach((dot, i) => {
    const column = Math.floor(i / rows)
    const row = rows - 1 - i % rows
    const start = origin[row * columns + column], end = target[i]
    const flight = [0, .25, .5, .75, 1].map(t => {
      const size = start.width + (end.width - start.width) * t
      const x = end.right - right + (start.right - end.right) * (1 - t) ** 2
      const y = end.y - top + (start.y - end.y) * (1 - t * t) + size / 2
      return { transform: `translate(${x}px, ${y}px) scale(${size / clientWidth}, ${size / clientHeight})` }
    })
    dot.animate(flight, {
      id: 'collect', duration: 460, delay: (columns - 1 - column) * 7,
      fill: 'backwards', easing: 'cubic-bezier(.35,0,.25,1)',
    })
  })
}

function toggle() {
  open.value = !open.value
  if (open.value) {
    matrix.value?.getAnimations({ subtree: true }).forEach(a => { if (a.id === 'collect') a.cancel() })
    emit('refresh')
  }
}

function close(refocus = false) {
  open.value = false
  if (refocus) trigger.value?.focus({ preventScroll: true })
}

function pay() {
  close(true)
  emit('pay')
}

function leave(event: FocusEvent) {
  if (event.relatedTarget instanceof Node && !(event.currentTarget as HTMLElement).contains(event.relatedTarget)) close()
}

defineExpose({ open, close, collect })
</script>

<template>
  <div class="rd-wallet" :class="{ open, paused, empty: calls?.left === 0 }" @focusout="leave">
    <button ref="trigger" type="button" class="rd-wallet-trigger" :aria-label="label" :aria-expanded="open"
            aria-controls="daily-wallet" @click="toggle">
      <span v-if="balance" class="rd-wallet-amount">{{ glance }}</span>
      <b>
        <i v-if="paused" class="rd-wallet-pause" aria-hidden="true"></i>
        <template v-if="calls">{{ calls.left }} free<span class="rd-wallet-unit">{{ calls.left === 1 ? ' call' : ' calls' }}</span></template>
        <template v-else>free</template>
      </b>
      <svg class="rd-wallet-caret" :class="{ visible: !calls }" width="20" height="14" viewBox="0 0 20 14" aria-hidden="true">
        <path d="m6 5 4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
    </button>
    <div id="daily-wallet" class="rd-wallet-panel" :inert="!open">
      <div class="rd-wallet-info">
        <div class="rd-wallet-title">
          <b>Free calls<span v-if="calls"> today</span></b>
          <span v-if="calls"><strong>{{ calls.left }}</strong> of {{ calls.limit }} left</span>
        </div>
        <template v-if="calls">
          <div class="rd-wallet-meter" role="meter" aria-label="Free calls left today" aria-valuemin="0"
               :aria-valuemax="calls.limit" :aria-valuenow="calls.left" :aria-valuetext="calls.left + ' of ' + calls.limit + ' left'"></div>
          <p v-if="paused" class="rd-wallet-hold"><i class="rd-wallet-pause" aria-hidden="true"></i>{{ paused }}. Hourly limit reached.</p>
          <p class="rd-wallet-reset">
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
              <path d="M2 3v4h4M2.3 6.5a5.8 5.8 0 1 1 .7 4.5"/>
            </svg>
            {{ resetNote() }}
          </p>
        </template>
        <p v-else>A daily batch for your team. Free calls refill at midnight UTC.</p>
      </div>
      <button v-if="balance" type="button" class="rd-wallet-balance" @click="pay">
        <span>Paid balance</span>
        <strong>{{ balance }}</strong>
        <span class="rd-wallet-topup">{{ canTopup ? 'Top up' : 'Billing' }}</span>
      </button>
    </div>
    <div v-if="calls" ref="matrix" class="rd-wallet-pixels" aria-hidden="true">
      <i v-for="(pixel, i) in pixels" :key="i" :style="pixel"></i>
    </div>
  </div>
</template>
