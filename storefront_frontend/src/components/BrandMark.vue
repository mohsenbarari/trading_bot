<script setup lang="ts">
import { computed, ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    brandName: string
    logoUrl?: string | null
    size?: 'sm' | 'lg'
  }>(),
  { logoUrl: null, size: 'sm' },
)

const loadFailed = ref(false)
watch(
  () => props.logoUrl,
  () => {
    loadFailed.value = false
  },
)

const safeLogoUrl = computed(() => {
  if (loadFailed.value) return null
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
  <div
    class="sf-brand__logo"
    :class="{ 'sf-brand__logo--hero': size === 'lg' }"
    aria-hidden="true"
  >
    <img
      v-if="safeLogoUrl"
      :src="safeLogoUrl"
      :alt="brandName"
      @error="loadFailed = true"
    />
    <span v-else class="sf-brand__monogram">{{ monogram }}</span>
  </div>
</template>
