<script setup lang="ts">
// A titled box of checkboxes with Select all and Clear: the team's own tools, and its projects.
// The `ta-` styles it shares with the tool access picker live there.
defineProps<{ title: string, items: { key: string | number, label: string, on: boolean }[], empty?: string }>()
const emit = defineEmits<{ set: [keys: (string | number)[], on: boolean] }>()
</script>

<template>
<section class="ta-sec">
  <div class="ta-sh">
    <h3>{{title}}</h3>
    <div v-if="items.length">
      <button type="button" class="ta-link" :disabled="items.every(i=>i.on)" :aria-label="'Select all: '+title" @click="emit('set', items.map(i=>i.key), true)">Select all</button>
      <button type="button" class="ta-link" :disabled="!items.some(i=>i.on)" :aria-label="'Clear: '+title" @click="emit('set', items.map(i=>i.key), false)">Clear</button>
    </div>
  </div>
  <div v-if="items.length || $slots.default" class="ta-box">
    <div v-if="items.length" class="ta-own">
      <label v-for="i in items" :key="i.key"><input type="checkbox" :checked="i.on" @change="emit('set', [i.key], !i.on)"/><span>{{i.label}}</span></label>
    </div>
    <slot />
  </div>
  <p v-else class="ta-none">{{empty}}</p>
  <slot name="note" />
</section>
</template>
