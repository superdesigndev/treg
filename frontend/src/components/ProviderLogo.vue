<script setup lang="ts">
import { ref, watch } from 'vue'
// A provider's logo tile (`.pl-logo`). A logo that fails to load leaves the tile blank rather than
// a broken image; the name beside it says who it is. With `initial`, its first letter stands in.
const props = defineProps<{ service: string, large?: boolean, initial?: boolean }>()
const failed = ref(false)
watch(() => props.service, () => { failed.value = false })
</script>

<template>
<span class="pl-logo" :class="{ lg: large }"><span v-if="failed && initial" class="pl-letter" aria-hidden="true">{{service[0]?.toUpperCase()}}</span><img v-else loading="lazy" :src="'/logos/' + service + '.svg'" alt="" aria-hidden="true" :style="failed ? {visibility:'hidden'} : undefined" @error="failed=true"></span>
</template>
