<script setup lang="ts">
import { computed, useAttrs } from 'vue'

type CheckboxValue = string | number | boolean

defineOptions({ inheritAttrs: false })

const props = withDefaults(defineProps<{
  modelValue?: boolean | CheckboxValue[]
  value?: CheckboxValue
  trueValue?: CheckboxValue
  falseValue?: CheckboxValue
  checked?: unknown
  disabled?: boolean
  invalid?: boolean
}>(), {
  modelValue: false,
  value: true,
  trueValue: true,
  falseValue: false,
  disabled: false,
  invalid: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean | CheckboxValue[] | CheckboxValue]
}>()

const attrs = useAttrs()

const isChecked = computed(() => {
  if (typeof props.checked === 'boolean') {
    return props.checked
  }
  if (Array.isArray(props.modelValue)) {
    return props.modelValue.includes(props.value)
  }
  return props.modelValue === props.trueValue
})

function handleChange(event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  if (Array.isArray(props.modelValue)) {
    const nextValues = [...props.modelValue]
    const index = nextValues.indexOf(props.value)
    if (checked && index === -1) {
      nextValues.push(props.value)
    } else if (!checked && index !== -1) {
      nextValues.splice(index, 1)
    }
    emit('update:modelValue', nextValues)
    return
  }
  emit('update:modelValue', checked ? props.trueValue : props.falseValue)
}
</script>

<template>
  <label
    class="ui-checkbox-field"
    :class="{
      'is-disabled': disabled,
      'is-invalid': invalid,
      'is-checked': isChecked,
    }"
  >
    <input
      v-bind="attrs"
      type="checkbox"
      class="ui-checkbox"
      :checked="isChecked"
      :disabled="disabled"
      :aria-invalid="invalid || undefined"
      @change="handleChange"
    >
    <span class="ui-checkbox__box" aria-hidden="true">
      <svg
        class="ui-checkbox__check"
        viewBox="0 0 24 24"
        fill="currentColor"
        focusable="false"
        aria-hidden="true"
      >
        <path d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z" />
      </svg>
    </span>
    <span v-if="$slots.default" class="ui-checkbox__label">
      <slot />
    </span>
  </label>
</template>
