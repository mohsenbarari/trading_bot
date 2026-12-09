<script setup lang="ts">
/**
 * M3 segmented OTP field.
 *
 * Five tonal cells render the sanitized digits, but a single real `<input>`
 * sits invisibly across the grid and owns every keystroke. That keeps native
 * WebOTP / SMS-paste autofill, `one-time-code` autocomplete, and iOS Safari's
 * caret behavior correct — five separate boxes are what break them.
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { extractAsciiDigits } from '../../utils/digits'

defineOptions({ inheritAttrs: false })

const props = withDefaults(
  defineProps<{
    modelValue?: string
    length?: number
    invalid?: boolean
    disabled?: boolean
    autofocus?: boolean
  }>(),
  {
    modelValue: '',
    length: 5,
    invalid: false,
    disabled: false,
    autofocus: false,
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const inputEl = ref<HTMLInputElement | null>(null)
const isFocused = ref(false)

const sanitizedValue = computed(() => extractAsciiDigits(props.modelValue ?? '', props.length))
const cells = computed(() =>
  Array.from({ length: props.length }, (_, index) => sanitizedValue.value.charAt(index)),
)
const activeCellIndex = computed(() =>
  isFocused.value ? Math.min(sanitizedValue.value.length, props.length - 1) : -1,
)

// The native input's value is written once at mount and re-synced only when the
// parent replaces the model value. Binding `:value` would make Vue force the DOM
// value on every re-render (its patch always re-syncs `value`), wiping the very
// keystrokes the visitor is typing; the cell grid stays the visual source of truth.

function syncNativeValue(value: string) {
  const element = inputEl.value
  if (!element || element.value === value) return
  if (extractAsciiDigits(element.value, props.length) === value) return
  element.value = value
}

function handleInput(event: Event) {
  const element = event.target as HTMLInputElement
  const sanitized = extractAsciiDigits(element.value, props.length)
  if (sanitized === sanitizedValue.value) return
  emit('update:modelValue', sanitized)
}

function handleFocus() {
  isFocused.value = true
}

function handleBlur() {
  isFocused.value = false
}

function focus(options?: FocusOptions) {
  inputEl.value?.focus(options)
}

defineExpose({ focus })

onMounted(() => {
  syncNativeValue(sanitizedValue.value)
})

watch(
  () => props.modelValue,
  (value) => {
    void nextTick(() => syncNativeValue(extractAsciiDigits(value ?? '', props.length)))
  },
)
</script>

<template>
  <div class="ui-otp-field">
    <div
      class="ui-otp-grid"
      :class="{ 'is-invalid': invalid, 'is-disabled': disabled, 'is-focused': isFocused }"
      dir="ltr"
      aria-hidden="true"
    >
      <span
        v-for="(cell, index) in cells"
        :key="index"
        class="ui-otp-cell"
        :class="{
          'is-filled': cell !== '',
          'is-active': index === activeCellIndex,
          'is-invalid': invalid,
        }"
      >
        {{ cell }}
      </span>
    </div>

    <input
      ref="inputEl"
      v-bind="$attrs"
      class="ui-otp-input"
      :class="{ 'is-invalid': invalid }"
      type="text"
      inputmode="numeric"
      pattern="[0-9]*"
      autocomplete="one-time-code"
      :maxlength="length"
      dir="ltr"
      :disabled="disabled"
      :autofocus="autofocus"
      :aria-invalid="invalid || undefined"
      @input="handleInput"
      @focus="handleFocus"
      @blur="handleBlur"
    />
  </div>
</template>

<style scoped>
/* Self-contained M3 surface: colours come from the global `--md-sys-*` roles so
 * Light/Dark both resolve, and local geometry stays in rem so this component
 * never participates in the V2 product-token cascade. */
.ui-otp-field {
  position: relative;
  min-width: 0;
  /* 56px keeps the whole touch target above the 48px M3 minimum even when the
   * grid picks up a compact font scale. */
  min-block-size: 3.5rem;
}

.ui-otp-grid {
  display: grid;
  min-width: 0;
  grid-auto-columns: minmax(0, 1fr);
  grid-auto-flow: column;
  gap: 0.5rem;
  direction: ltr;
}

.ui-otp-cell {
  box-sizing: border-box;
  display: flex;
  min-block-size: 3.5rem;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--md-sys-color-outline-variant, currentColor);
  border-radius: 0.75rem;
  background: var(--md-sys-color-surface-container-low, transparent);
  color: var(--md-sys-color-on-surface, currentColor);
  font-size: 1.25rem;
  font-variant-numeric: tabular-nums;
  font-weight: 700;
  line-height: 1;
  transition:
    border-color 140ms cubic-bezier(0.2, 0, 0, 1),
    background-color 140ms cubic-bezier(0.2, 0, 0, 1);
}

.ui-otp-cell.is-filled {
  border-color: var(--md-sys-color-outline, currentColor);
  background: var(--md-sys-color-surface-container-highest, transparent);
}

.ui-otp-cell.is-active {
  border-color: var(--md-sys-color-primary, currentColor);
  box-shadow: inset 0 0 0 1px var(--md-sys-color-primary, currentColor);
}

.ui-otp-grid.is-invalid .ui-otp-cell,
.ui-otp-cell.is-invalid {
  border-color: var(--md-sys-color-error, currentColor);
  box-shadow: inset 0 0 0 1px var(--md-sys-color-error, currentColor);
}

.ui-otp-grid.is-disabled .ui-otp-cell {
  background: var(--md-sys-color-surface-container, transparent);
  color: var(--md-sys-color-on-surface-variant, currentColor);
  opacity: 0.8;
}

/* The invisible-but-native input: full grid coverage, >=16px text so iOS
 * Safari never auto-zooms, and zero visual output of its own. */
.ui-otp-input {
  position: absolute;
  inset: 0;
  box-sizing: border-box;
  width: 100%;
  block-size: 100%;
  margin: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: transparent;
  caret-color: transparent;
  font-family: inherit;
  font-size: 1rem;
  line-height: 1.2;
  letter-spacing: 0;
  text-align: center;
  opacity: 0;
  cursor: text;
}

.ui-otp-input:disabled {
  cursor: not-allowed;
}

@media (prefers-reduced-motion: reduce) {
  .ui-otp-cell {
    transition: none;
  }
}
</style>
