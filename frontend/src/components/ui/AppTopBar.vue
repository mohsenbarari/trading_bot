<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

defineOptions({ inheritAttrs: false })

const props = withDefaults(defineProps<{
  title?: string
  subtitle?: string
  headingLevel?: 'h1' | 'h2'
  elevated?: boolean
  sticky?: boolean
}>(), {
  title: '',
  subtitle: '',
  headingLevel: 'h1',
  elevated: false,
  sticky: true,
})

const sentinel = ref<HTMLSpanElement | null>(null)
const scrolledPastSentinel = ref(false)
let observer: IntersectionObserver | null = null

const isElevated = computed(() => props.elevated || scrolledPastSentinel.value)

onMounted(() => {
  const node = sentinel.value
  if (!node || typeof IntersectionObserver === 'undefined') return
  observer = new IntersectionObserver(
    (entries) => {
      const entry = entries[entries.length - 1]
      if (!entry) return
      scrolledPastSentinel.value = !entry.isIntersecting
    },
    { threshold: 0 },
  )
  observer.observe(node)
})

onBeforeUnmount(() => {
  observer?.disconnect()
  observer = null
})
</script>

<template>
  <span ref="sentinel" class="ui-top-bar__sentinel" aria-hidden="true"></span>
  <header
    v-bind="$attrs"
    class="ui-top-bar"
    :class="{
      'ui-top-bar--elevated': isElevated,
      'ui-top-bar--static': !sticky,
    }"
  >
    <div v-if="$slots.leading" class="ui-top-bar__leading">
      <slot name="leading" />
    </div>
    <div class="ui-top-bar__copy">
      <component
        :is="headingLevel"
        v-if="title || $slots.default"
        class="ui-top-bar__title"
      >
        <slot>{{ title }}</slot>
      </component>
      <p v-if="subtitle || $slots.subtitle" class="ui-top-bar__subtitle">
        <slot name="subtitle">{{ subtitle }}</slot>
      </p>
    </div>
    <div v-if="$slots.actions" class="ui-top-bar__actions">
      <slot name="actions" />
    </div>
  </header>
</template>

<style scoped>
.ui-top-bar__sentinel {
  position: absolute;
  inset-block-start: 0;
  inset-inline-start: 0;
  display: block;
  inline-size: 1px;
  block-size: 1px;
  opacity: 0;
  pointer-events: none;
}

.ui-top-bar {
  position: sticky;
  inset-block-start: 0;
  z-index: var(--md-sys-z-sticky);
  display: flex;
  align-items: center;
  gap: 0.75rem;
  inline-size: 100%;
  min-height: 64px;
  padding-top: var(--ds-safe-area-top, 0px);
  padding-inline: var(--ds-page-padding, 16px);
  padding-block-end: 0.5rem;
  background: var(--md-sys-color-surface);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level0);
  transition:
    background-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard),
    box-shadow var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard);
}

.ui-top-bar--static {
  position: static;
}

.ui-top-bar--elevated {
  background: var(--md-sys-color-surface-container);
  box-shadow: var(--md-sys-elevation-level2);
}

.ui-top-bar__leading {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-inline-size: 48px;
  min-block-size: 48px;
}

.ui-top-bar__copy {
  flex: 1 1 auto;
  min-inline-size: 0;
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
}

.ui-top-bar__title {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-large-size);
  line-height: var(--md-sys-typescale-title-large-line);
  font-weight: 800;
  letter-spacing: -0.01em;
  overflow-wrap: anywhere;
}

.ui-top-bar__subtitle {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  overflow-wrap: anywhere;
}

.ui-top-bar__actions {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 0.25rem;
}

@media (prefers-reduced-motion: reduce) {
  .ui-top-bar {
    transition: none;
  }
}
</style>
