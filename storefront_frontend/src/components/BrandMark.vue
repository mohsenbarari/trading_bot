<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    brandName: string
    logoUrl?: string | null
  }>(),
  { logoUrl: null },
)

const safeLogoUrl = computed(() => {
  const candidate = props.logoUrl
  if (!candidate) return null
  return candidate.startsWith('/') ? candidate : null
})

const monogram = computed(() => {
  const trimmed = props.brandName.trim()
  return trimmed.length > 0 ? Array.from(trimmed)[0] : 'ت'
})
</script>

<template>
  <div class="sf-brand__logo" aria-hidden="true">
    <img v-if="safeLogoUrl" :src="safeLogoUrl" :alt="brandName" />
    <span v-else class="sf-brand__monogram">{{ monogram }}</span>
  </div>
</template>
