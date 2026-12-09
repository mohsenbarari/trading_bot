<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  variant?: 'text' | 'rect' | 'circle' | 'card'
  lines?: number
  width?: string
  height?: string
}>(), {
  variant: 'text',
  lines: 1,
  width: '',
  height: '',
})

const resolvedLines = computed(() => {
  const requested = Number.isFinite(props.lines) ? Math.trunc(props.lines) : 1
  return Math.min(20, Math.max(1, requested))
})

const rootStyle = computed(() => {
  const style: Record<string, string> = {}
  if (props.width) style.width = props.width
  if (props.height) style.height = props.height
  return style
})
</script>

<template>
  <div
    class="ui-skeleton"
    :class="[
      `ui-skeleton--${variant}`,
      { 'ui-skeleton--multiline': variant === 'text' && resolvedLines > 1 },
    ]"
    :style="rootStyle"
    aria-hidden="true"
  >
    <template v-if="variant === 'text'">
      <span v-for="line in resolvedLines" :key="line" class="ui-skeleton__line"></span>
    </template>
    <template v-else-if="variant === 'card'">
      <span class="ui-skeleton__media"></span>
      <span class="ui-skeleton__line"></span>
      <span class="ui-skeleton__line ui-skeleton__line--short"></span>
    </template>
    <span v-else class="ui-skeleton__shape"></span>
  </div>
</template>

<style scoped>
.ui-skeleton {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  inline-size: 100%;
}

.ui-skeleton__line,
.ui-skeleton__shape,
.ui-skeleton__media {
  display: block;
  border-radius: var(--md-sys-shape-corner-small);
  background-color: var(--md-sys-color-surface-container-highest);
  background-image: linear-gradient(
    90deg,
    transparent 0%,
    color-mix(in srgb, var(--md-sys-color-on-surface) 7%, transparent) 45%,
    transparent 90%
  );
  background-size: 220% 100%;
  background-repeat: no-repeat;
  animation: ui-skeleton-shimmer 1.6s var(--md-sys-motion-easing-standard) infinite;
}

.ui-skeleton__line {
  block-size: 0.85rem;
  inline-size: 100%;
}

.ui-skeleton__line--short {
  inline-size: 60%;
}

.ui-skeleton__shape {
  block-size: 1rem;
  inline-size: 100%;
}

.ui-skeleton--text.ui-skeleton--multiline .ui-skeleton__line:last-child {
  inline-size: 72%;
}

.ui-skeleton--rect .ui-skeleton__shape {
  block-size: 96px;
  border-radius: var(--md-sys-shape-corner-medium);
}

.ui-skeleton--circle {
  inline-size: auto;
}

.ui-skeleton--circle .ui-skeleton__shape {
  inline-size: 48px;
  block-size: 48px;
  border-radius: var(--md-sys-shape-corner-full);
}

.ui-skeleton--card {
  padding: 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-lowest);
}

.ui-skeleton__media {
  block-size: 132px;
  inline-size: 100%;
  border-radius: var(--md-sys-shape-corner-medium);
}

@keyframes ui-skeleton-shimmer {
  0% {
    background-position: 120% 0;
  }
  100% {
    background-position: -120% 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-skeleton__line,
  .ui-skeleton__shape,
  .ui-skeleton__media {
    animation: none;
    background-image: none;
  }
}
</style>
