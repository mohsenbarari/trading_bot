<script setup lang="ts">
import { computed, useId } from 'vue'
import { Check } from 'lucide-vue-next'
import { vRipple } from '../../directives/ripple'

const props = withDefaults(defineProps<{
  modelValue?: boolean
  label?: string
  description?: string
  disabled?: boolean
}>(), {
  modelValue: false,
  label: '',
  description: '',
  disabled: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
}>()

const generatedId = useId()
const descriptionId = computed(() => (props.description ? `${generatedId}-description` : undefined))
const isOn = computed(() => Boolean(props.modelValue))

function toggle() {
  if (props.disabled) return
  emit('update:modelValue', !isOn.value)
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key !== ' ' && event.key !== 'Spacebar' && event.key !== 'Enter') return
  event.preventDefault()
  toggle()
}
</script>

<template>
  <div class="ui-switch-field" :class="{ 'is-disabled': disabled }">
    <span v-if="label || description || $slots.default" class="ui-switch__copy">
      <span class="ui-switch__label"><slot>{{ label }}</slot></span>
      <span v-if="description" :id="descriptionId" class="ui-switch__description">
        {{ description }}
      </span>
    </span>
    <button
      v-ripple
      type="button"
      role="switch"
      class="ui-switch"
      :class="{ 'is-checked': isOn }"
      :aria-checked="isOn"
      :aria-label="label || undefined"
      :aria-describedby="descriptionId"
      :disabled="disabled"
      @click="toggle"
      @keydown="handleKeydown"
    >
      <span class="ui-switch__track" aria-hidden="true">
        <span class="ui-switch__thumb">
          <Check
            v-if="isOn"
            class="ui-switch__check"
            :size="14"
            :stroke-width="3"
            aria-hidden="true"
          />
        </span>
      </span>
    </button>
  </div>
</template>

<style scoped>
.ui-switch-field {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  min-height: 48px;
  inline-size: 100%;
}

.ui-switch-field.is-disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.ui-switch__copy {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  min-inline-size: 0;
}

.ui-switch__label {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-large-size);
  line-height: var(--md-sys-typescale-body-large-line);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.ui-switch__description {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  overflow-wrap: anywhere;
}

.ui-switch {
  flex: 0 0 auto;
  min-inline-size: 48px;
  min-block-size: 48px;
  padding: 0;
  border: 0;
  border-radius: var(--md-sys-shape-corner-full);
  background: transparent;
  color: var(--md-sys-color-primary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.ui-switch:disabled {
  cursor: not-allowed;
}

.ui-switch:focus-visible {
  outline: 0;
  box-shadow: var(--ds-focus-ring, 0 0 0 3px color-mix(in srgb, currentColor 32%, transparent));
}

.ui-switch__track {
  inline-size: 52px;
  block-size: 32px;
  border-radius: var(--md-sys-shape-corner-full);
  border: 2px solid var(--md-sys-color-outline);
  background: var(--md-sys-color-surface-container-highest);
  display: inline-flex;
  align-items: center;
  transition:
    background-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized),
    border-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized);
}

.ui-switch__thumb {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  inline-size: 16px;
  block-size: 16px;
  margin-inline-start: 6px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-outline);
  color: var(--md-sys-color-on-primary);
  transition:
    inline-size var(--md-sys-motion-duration-medium1) var(--md-sys-motion-easing-emphasized),
    margin-inline-start var(--md-sys-motion-duration-medium1)
      var(--md-sys-motion-easing-emphasized),
    background-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard);
}

.ui-switch.is-checked .ui-switch__track {
  background: var(--md-sys-color-primary);
  border-color: var(--md-sys-color-primary);
}

.ui-switch.is-checked .ui-switch__thumb {
  inline-size: 24px;
  block-size: 24px;
  margin-inline-start: 20px;
  background: var(--md-sys-color-on-primary);
}

.ui-switch__check {
  color: var(--md-sys-color-primary);
}

@media (prefers-reduced-motion: reduce) {
  .ui-switch__track,
  .ui-switch__thumb {
    transition: none;
  }
}
</style>
