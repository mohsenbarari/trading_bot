<script setup lang="ts">
withDefaults(defineProps<{
  count?: number
}>(), {
  count: 5,
})
</script>

<template>
  <div class="offers-list" data-test="offers-loading-skeleton">
    <div v-for="i in count" :key="i" class="skeleton-card"></div>
  </div>
</template>

<style scoped>
.offers-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.skeleton-card {
  position: relative;
  height: 134px;
  overflow: hidden;
  background: var(--md-sys-color-surface-container-low);
  border-radius: var(--md-sys-shape-corner-large);
  border: 1px solid var(--md-sys-color-outline-variant);
  animation: pulse-skeleton 1.6s ease-in-out infinite;
}

.skeleton-card::before {
  content: '';
  position: absolute;
  inset-block-start: 8px;
  inset-inline: 9px auto;
  width: 44px;
  height: 12px;
  border-radius: 999px;
  background: var(--md-sys-color-surface-container-highest);
}

.skeleton-card::after {
  content: '';
  position: absolute;
  inset-block-end: 12px;
  inset-inline: 9px;
  height: 44px;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-highest);
}

@keyframes pulse-skeleton {
  0%,
  100% {
    opacity: 0.72;
  }

  50% {
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .skeleton-card {
    animation: none;
    opacity: 0.85;
  }
}
</style>
