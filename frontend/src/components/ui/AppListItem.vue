<script setup lang="ts">
import { vRipple } from '../../directives/ripple'

withDefaults(defineProps<{
  title: string
  description?: string
  meta?: string
  interactive?: boolean
  disabled?: boolean
  variant?: 'grouped' | 'card'
}>(), {
  interactive: false,
  disabled: false,
  variant: 'grouped',
})

const emit = defineEmits<{
  select: []
}>()
</script>

<template>
  <button
    v-if="interactive"
    v-ripple
    type="button"
    :disabled="disabled"
    class="ui-list-item"
    :class="{
      'ui-list-item--interactive': interactive,
      'ui-list-item--card': variant === 'card',
      'ui-list-item--grouped': variant === 'grouped',
    }"
    @click="emit('select')"
  >
    <span v-if="$slots.leading" class="ui-list-item__leading" aria-hidden="true">
      <slot name="leading" />
    </span>
    <span class="ui-list-item__copy">
      <strong><slot name="title">{{ title }}</slot></strong>
      <span v-if="description">{{ description }}</span>
    </span>
    <span v-if="meta || $slots.trailing" class="ui-list-item__trailing">
      <slot name="trailing">
        {{ meta }}
      </slot>
    </span>
  </button>
  <article
    v-else
    class="ui-list-item"
    :class="{
      'ui-list-item--card': variant === 'card',
      'ui-list-item--grouped': variant === 'grouped',
    }"
  >
    <span v-if="$slots.leading" class="ui-list-item__leading" aria-hidden="true">
      <slot name="leading" />
    </span>
    <span class="ui-list-item__copy">
      <strong><slot name="title">{{ title }}</slot></strong>
      <span v-if="description">{{ description }}</span>
    </span>
    <span v-if="meta || $slots.trailing" class="ui-list-item__trailing">
      <slot name="trailing">
        {{ meta }}
      </slot>
    </span>
  </article>
</template>
