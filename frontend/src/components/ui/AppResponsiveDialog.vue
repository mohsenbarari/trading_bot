<script setup lang="ts">
import { computed, onBeforeUnmount, ref, toRef, watch } from 'vue'
import AppButton from './AppButton.vue'
import { useOverlayA11y } from './useOverlayA11y'
import { setThemeScrimCount } from '../../composables/useThemeColor'

type ClassValue = string | string[] | Record<string, boolean>

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    description?: string
    closeLabel?: string
    showClose?: boolean
    closeOnBackdrop?: boolean
    closeOnEscape?: boolean
    teleportTo?: string | HTMLElement
    backdropClass?: ClassValue
    panelClass?: ClassValue
    bodyClass?: ClassValue
    actionsClass?: ClassValue
  }>(),
  {
    description: '',
    closeLabel: 'بستن',
    showClose: true,
    closeOnBackdrop: true,
    closeOnEscape: true,
    teleportTo: 'body',
    backdropClass: '',
    panelClass: '',
    bodyClass: '',
    actionsClass: '',
  },
)

const emit = defineEmits<{
  close: []
}>()

const containerRef = ref<HTMLElement | null>(null)

const { titleId, descriptionId, ariaDescriptionId } = useOverlayA11y({
  open: toRef(props, 'open'),
  description: computed(() => props.description || undefined),
  containerRef,
  close: () => emit('close'),
  closeOnEscape: toRef(props, 'closeOnEscape'),
})

/* Scrim bookkeeping stays balanced even if the dialog unmounts while open. */
let scrimCounted = false

function syncScrim(active: boolean) {
  if (active === scrimCounted) return
  scrimCounted = active
  setThemeScrimCount(active ? 1 : -1)
}

watch(() => props.open, (open) => syncScrim(Boolean(open)), { immediate: true })

onBeforeUnmount(() => syncScrim(false))

function handleBackdropClick() {
  if (props.closeOnBackdrop) {
    emit('close')
  }
}
</script>

<template>
  <Teleport :to="teleportTo" defer>
    <Transition name="m3-sheet-scrim">
      <div
        v-if="open"
        class="ui-responsive-dialog-backdrop"
        :class="backdropClass"
        data-ui-system="v2-portal"
        @click.self="handleBackdropClick"
      >
        <Transition name="m3-dialog">
          <section
            v-if="open"
            ref="containerRef"
            class="ui-responsive-dialog"
            :class="panelClass"
            role="dialog"
            aria-modal="true"
            :aria-labelledby="titleId"
            :aria-describedby="ariaDescriptionId"
            tabindex="-1"
          >
            <header class="ui-responsive-dialog__header">
              <div>
                <h2 :id="titleId">{{ title }}</h2>
                <p v-if="description" :id="descriptionId">{{ description }}</p>
              </div>
              <AppButton v-if="showClose" variant="ghost" size="sm" @click="$emit('close')">{{
                closeLabel
              }}</AppButton>
            </header>
            <div class="ui-responsive-dialog__body" :class="bodyClass">
              <slot />
            </div>
            <footer v-if="$slots.actions" class="ui-responsive-dialog__actions" :class="actionsClass">
              <slot name="actions" />
            </footer>
          </section>
        </Transition>
      </div>
    </Transition>
  </Teleport>
</template>
