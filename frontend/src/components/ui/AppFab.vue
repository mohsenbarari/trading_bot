<script setup lang="ts">
import { vRipple } from '../../directives/ripple'

withDefaults(defineProps<{
  variant?: 'primary' | 'surface' | 'secondary'
  size?: 'sm' | 'md' | 'extended'
  label: string
  extendedLabel?: string
  disabled?: boolean
  type?: 'button' | 'submit' | 'reset'
}>(), {
  variant: 'primary',
  size: 'md',
  extendedLabel: '',
  disabled: false,
  type: 'button',
})
</script>

<template>
  <button
    v-ripple
    :type="type"
    class="ui-fab"
    :class="[`ui-fab--${variant}`, `ui-fab--${size}`, { 'is-disabled': disabled }]"
    :aria-label="label"
    :disabled="disabled"
  >
    <span v-if="$slots.default" class="ui-fab__icon" aria-hidden="true">
      <slot />
    </span>
    <span v-if="size === 'extended' && extendedLabel" class="ui-fab__label">
      {{ extendedLabel }}
    </span>
  </button>
</template>

<style scoped>
.ui-fab {
  position: relative;
  overflow: hidden;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.75rem;
  min-inline-size: 56px;
  min-block-size: 56px;
  padding: 0;
  border: 0;
  border-radius: var(--md-sys-shape-corner-large);
  color: var(--md-sys-color-on-primary-container);
  background: var(--md-sys-color-primary-container);
  box-shadow: var(--md-sys-elevation-level3);
  font: inherit;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
  transition:
    box-shadow var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard),
    background-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard);
}

.ui-fab::after {
  content: '';
  position: absolute;
  inset: 0;
  border-radius: inherit;
  background: currentColor;
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard);
}

.ui-fab:hover:not(:disabled)::after {
  opacity: var(--md-sys-state-hover-opacity);
}

.ui-fab:active:not(:disabled)::after {
  opacity: var(--md-sys-state-pressed-opacity);
}

.ui-fab:focus-visible {
  outline: 0;
  box-shadow:
    var(--md-sys-elevation-level3),
    var(--ds-focus-ring, 0 0 0 3px color-mix(in srgb, currentColor 32%, transparent));
}

.ui-fab--primary {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.ui-fab--surface {
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-primary);
}

.ui-fab--secondary {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
}

.ui-fab--md {
  inline-size: 56px;
  block-size: 56px;
  border-radius: var(--md-sys-shape-corner-large);
}

.ui-fab--sm {
  inline-size: 40px;
  block-size: 40px;
  min-inline-size: 48px;
  min-block-size: 48px;
  border-radius: var(--md-sys-shape-corner-medium);
}

.ui-fab--extended {
  inline-size: auto;
  min-inline-size: 80px;
  block-size: 56px;
  padding-inline: 1.25rem;
  border-radius: var(--md-sys-shape-corner-large);
}

.ui-fab__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  inline-size: 24px;
  block-size: 24px;
}

.ui-fab__label {
  font-size: var(--md-sys-typescale-label-large-size);
  line-height: var(--md-sys-typescale-label-large-line);
  font-weight: 700;
  white-space: nowrap;
}

.ui-fab:disabled,
.ui-fab.is-disabled {
  cursor: not-allowed;
  opacity: 0.55;
  box-shadow: var(--md-sys-elevation-level0);
}

@media (prefers-reduced-motion: reduce) {
  .ui-fab,
  .ui-fab::after {
    transition: none;
  }
}
</style>
