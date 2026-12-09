<script setup lang="ts">
import { Check, Send } from 'lucide-vue-next'
import { vRipple } from '../../directives/ripple'

withDefaults(defineProps<{
  connected?: boolean
  loading?: boolean
  error?: string | null
}>(), {
  connected: false,
  loading: false,
  error: null,
})

const emit = defineEmits<{
  connect: []
}>()
</script>

<template>
  <button
    v-ripple
    type="button"
    class="telegram-connect-panel"
    :class="{ 'is-connected': connected, 'is-loading': loading }"
    :disabled="connected || loading"
    @click="emit('connect')"
  >
    <span class="telegram-connect-panel__mark" aria-hidden="true">
      <Check v-if="connected" :size="22" />
      <Send v-else :size="22" />
    </span>

    <span class="telegram-connect-panel__copy">
      <strong>{{ connected ? 'تلگرام متصل است' : 'اتصال تلگرام' }}</strong>
      <span v-if="error" class="telegram-connect-panel__error">{{ error }}</span>
    </span>

    <span
      v-if="loading || connected"
      class="telegram-connect-panel__state"
      aria-hidden="true"
    >
      <span v-if="loading" class="telegram-connect-panel__spinner"></span>
      <span v-else>متصل</span>
    </span>
  </button>
</template>

<style scoped>
.telegram-connect-panel {
  width: 100%;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 0.9rem;
  min-height: var(--ds-native-row-min-height, 48px);
  padding: 0.75rem 1rem;
  border: 0;
  border-radius: 0;
  color: var(--md-sys-color-on-surface);
  font: inherit;
  text-align: right;
  cursor: pointer;
  background: transparent;
  transition: background 0.18s ease;
  -webkit-tap-highlight-color: transparent;
}

.telegram-connect-panel:not(:last-child) {
  box-shadow: inset 0 -1px 0 var(--md-sys-color-outline-variant);
}

.telegram-connect-panel:hover:not(:disabled) {
  background: var(--md-sys-color-surface-container);
}

.telegram-connect-panel:active:not(:disabled) {
  background: var(--md-sys-color-surface-container-high);
}

.telegram-connect-panel:focus-visible {
  outline: 3px solid var(--md-sys-color-primary);
  outline-offset: 3px;
}

.telegram-connect-panel:disabled {
  cursor: default;
}

.telegram-connect-panel.is-loading {
  opacity: 0.82;
}

.telegram-connect-panel__mark {
  width: 32px;
  height: 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--md-sys-shape-corner-small);
  color: var(--md-ext-color-on-info-container);
  background: var(--md-ext-color-info-container);
  border: 0;
  box-shadow: none;
  flex-shrink: 0;
}

.telegram-connect-panel.is-connected .telegram-connect-panel__mark {
  color: var(--md-ext-color-on-success-container);
  background: var(--md-ext-color-success-container);
}

.telegram-connect-panel__copy {
  min-width: 0;
  display: grid;
  gap: 0.22rem;
}

.telegram-connect-panel__copy strong {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-large-size);
  font-weight: 700;
  line-height: 1.55;
}

.telegram-connect-panel__copy span,
.telegram-connect-panel__error {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: 1.8;
}

.telegram-connect-panel__error {
  color: var(--md-sys-color-error);
  font-weight: 700;
}

.telegram-connect-panel__state {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 1.25rem;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 650;
  line-height: 1.7;
}

.telegram-connect-panel__spinner {
  width: 1rem;
  height: 1rem;
  border-radius: var(--md-sys-shape-corner-full);
  border: 2px solid var(--md-sys-color-outline-variant);
  border-top-color: var(--md-sys-color-primary);
  animation: telegram-connect-spin 0.8s linear infinite;
}

@keyframes telegram-connect-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .telegram-connect-panel {
    transition-duration: 1ms;
  }

  .telegram-connect-panel__spinner {
    animation: none;
  }
}
</style>
