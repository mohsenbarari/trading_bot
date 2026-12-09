<script setup lang="ts">
withDefaults(defineProps<{
  narrow?: boolean
  size?: 'compact' | 'standard' | 'wide'
}>(), {
  narrow: false,
})
</script>

<template>
  <main
    class="ui-page"
    :class="[
      { 'ui-page--narrow': narrow },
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
