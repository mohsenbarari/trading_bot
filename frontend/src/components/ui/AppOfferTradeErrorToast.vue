<script setup lang="ts">
defineProps<{
  message: string
}>()
</script>

<template>
  <div class="offer-trade-error-toast" role="alert" data-test="offer-trade-error-toast">
    {{ message }}
  </div>
</template>

<style scoped>
.offer-trade-error-toast {
  position: fixed;
  top: calc(1rem + env(safe-area-inset-top, 0px));
  left: 50%;
  z-index: 1200;
  transform: translateX(-50%);
  max-width: min(22rem, calc(100vw - 2rem));
  padding: 0.7rem 1.1rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  border: 1px solid var(--md-sys-color-error);
  box-shadow: var(--md-sys-elevation-level3);
  font-size: 0.82rem;
  font-weight: 700;
  line-height: 1.6;
  text-align: center;
}

@media (prefers-reduced-motion: no-preference) {
  .offer-trade-error-toast {
    animation: offer-trade-error-in 0.18s ease-out;
  }
}

@keyframes offer-trade-error-in {
  from {
    opacity: 0;
    transform: translate(-50%, -0.35rem);
  }
  to {
    opacity: 1;
    transform: translate(-50%, 0);
  }
}
</style>
