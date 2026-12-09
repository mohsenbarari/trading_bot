<script setup lang="ts">
import { nextTick, useId } from 'vue'
import { Check } from 'lucide-vue-next'
import { vRipple } from '../../directives/ripple'

interface AppSegmentedButtonOption {
  key: string
  label: string
  disabled?: boolean
}

const props = defineProps<{
  modelValue: string
  options: AppSegmentedButtonOption[]
  label: string
}>()

const generatedId = useId()

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

function selectOption(option: AppSegmentedButtonOption) {
  if (option.disabled) return
  emit('update:modelValue', option.key)
}

function isRtl(): boolean {
  if (typeof document === 'undefined') return false
  const root = document.documentElement
  if (root.getAttribute('dir') === 'rtl') return true
  if (typeof window === 'undefined' || typeof window.getComputedStyle !== 'function') return false
  return window.getComputedStyle(root).direction === 'rtl'
}

function focusOption(optionIndex: number) {
  void nextTick(() => {
    const parent = document.querySelector<HTMLElement>(`[data-segmented-id="${generatedId}"]`)
    const segments = parent?.querySelectorAll<HTMLButtonElement>('[role="radio"]')
    segments?.[optionIndex]?.focus()
  })
}

function handleKeydown(event: KeyboardEvent, index: number) {
  const enabledOptions = props.options
    .map((option, optionIndex) => ({ ...option, optionIndex }))
    .filter((option) => !option.disabled)
  if (!enabledOptions.length) return

  const currentIndex = enabledOptions.findIndex((option) => option.optionIndex === index)
  if (currentIndex === -1) return

  const rtl = isRtl()
  let nextIndex = currentIndex

  if (event.key === 'ArrowRight') {
    nextIndex = rtl ? currentIndex - 1 : currentIndex + 1
  } else if (event.key === 'ArrowLeft') {
    nextIndex = rtl ? currentIndex + 1 : currentIndex - 1
  } else if (event.key === 'Home') {
    nextIndex = 0
  } else if (event.key === 'End') {
    nextIndex = enabledOptions.length - 1
  } else {
    return
  }

  event.preventDefault()
  if (nextIndex < 0) nextIndex = enabledOptions.length - 1
  if (nextIndex > enabledOptions.length - 1) nextIndex = 0

  const nextOption = enabledOptions[nextIndex]
  if (!nextOption) return
  emit('update:modelValue', nextOption.key)
  focusOption(nextOption.optionIndex)
}
</script>

<template>
  <div
    class="ui-segmented-button"
    role="radiogroup"
    :aria-label="label"
    :data-segmented-id="generatedId"
  >
    <button
      v-for="(option, index) in options"
      :key="option.key"
      v-ripple
      type="button"
      class="ui-segmented-button__option"
      :class="{ 'is-active': modelValue === option.key }"
      role="radio"
      :aria-checked="modelValue === option.key"
      :tabindex="modelValue === option.key ? 0 : -1"
      :disabled="option.disabled"
      @click="selectOption(option)"
      @keydown="handleKeydown($event, index)"
    >
      <Check
        v-if="modelValue === option.key"
        class="ui-segmented-button__check"
        :size="16"
        :stroke-width="3"
        aria-hidden="true"
      />
      <span class="ui-segmented-button__label">{{ option.label }}</span>
    </button>
  </div>
</template>

<style scoped>
.ui-segmented-button {
  display: flex;
  align-items: stretch;
  inline-size: 100%;
  min-height: 48px;
  border: 1px solid var(--md-sys-color-outline);
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-lowest);
  overflow: hidden;
}

.ui-segmented-button__option {
  flex: 1 1 0;
  min-inline-size: 0;
  min-height: 48px;
  padding-inline: 0.85rem;
  border: 0;
  border-inline-end: 1px solid var(--md-sys-color-outline);
  background: transparent;
  color: var(--md-sys-color-on-surface);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.35rem;
  font: inherit;
  font-size: var(--md-sys-typescale-label-large-size);
  font-weight: 700;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
  transition:
    background-color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard);
}

.ui-segmented-button__option:last-child {
  border-inline-end: 0;
}

.ui-segmented-button__option:hover:not(:disabled) {
  background: color-mix(
    in srgb,
    var(--md-sys-color-on-surface) calc(var(--md-sys-state-hover-opacity) * 100%),
    transparent
  );
}

.ui-segmented-button__option.is-active {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
}

.ui-segmented-button__option:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.ui-segmented-button__option:focus-visible {
  outline: 0;
  box-shadow: inset 0 0 0 2px var(--md-sys-color-primary);
}

.ui-segmented-button__label {
  min-inline-size: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (prefers-reduced-motion: reduce) {
  .ui-segmented-button__option {
    transition: none;
  }
}
</style>
