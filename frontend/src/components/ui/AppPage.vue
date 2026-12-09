<script setup lang="ts">
withDefaults(defineProps<{
  narrow?: boolean
  wide?: boolean
  size?: 'compact' | 'standard' | 'wide'
}>(), {
  narrow: false,
  wide: false,
})
</script>

<template>
  <main
    class="ui-page"
    :class="[
      { 'ui-page--narrow': narrow, 'ui-page--wide': wide },
      size ? `ui-page--${size}` : '',
    ]"
  >
    <slot />
  </main>
</template>

<style scoped>
.ui-page {
  min-width: 0;
}
</style>
