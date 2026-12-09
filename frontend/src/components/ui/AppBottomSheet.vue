<script setup lang="ts">
import { computed, onBeforeUnmount, ref, toRef, watch, type CSSProperties } from 'vue'
import AppButton from './AppButton.vue'
import { useOverlayA11y } from './useOverlayA11y'
import { useVisualViewportInset } from '../../composables/useVisualViewportInset'
import { setThemeScrimCount } from '../../composables/useThemeColor'

type ClassValue = string | string[] | Record<string, boolean>
type OverlayInitialFocus = 'first' | 'container'

const SHEET_DRAG_DISMISS_OFFSET_PX = 96
const SHEET_DRAG_DISMISS_VELOCITY_PX_PER_MS = 0.5
const SHEET_DRAG_START_SLOP_PX = 4

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    description?: string
    closeLabel?: string
    showClose?: boolean
    closeOnBackdrop?: boolean
    closeOnEscape?: boolean
    busy?: boolean
    initialFocus?: OverlayInitialFocus
    trapProgrammaticFocus?: boolean
    describedByExtra?: string
    titleClass?: ClassValue
    headerClass?: ClassValue
    teleportTo?: string | HTMLElement
    backdropClass?: ClassValue
    backdropStyle?: CSSProperties
    backdropAttrs?: Record<string, string | undefined>
    panelClass?: ClassValue
    bodyClass?: ClassValue
    actionsClass?: ClassValue
    draggable?: boolean
    showHandle?: boolean
  }>(),
  {
    description: '',
    closeLabel: 'بستن',
    showClose: true,
    closeOnBackdrop: true,
    closeOnEscape: true,
    busy: false,
    initialFocus: 'first',
    trapProgrammaticFocus: false,
    describedByExtra: '',
    titleClass: '',
    headerClass: '',
    teleportTo: 'body',
    backdropClass: '',
    backdropStyle: undefined,
    backdropAttrs: () => ({}),
    panelClass: '',
    bodyClass: '',
    actionsClass: '',
    draggable: true,
    showHandle: true,
  },
)

const emit = defineEmits<{
  close: []
}>()

const containerRef = ref<HTMLElement | null>(null)
const bodyRef = ref<HTMLElement | null>(null)

const { titleId, descriptionId, ariaDescriptionId } = useOverlayA11y({
  open: toRef(props, 'open'),
  description: computed(() => props.description || undefined),
  containerRef,
  close: () => emit('close'),
  closeOnEscape: toRef(props, 'closeOnEscape'),
  initialFocus: toRef(props, 'initialFocus'),
  trapProgrammaticFocus: toRef(props, 'trapProgrammaticFocus'),
})

const describedByValue = computed(() => {
  const ids = [ariaDescriptionId.value, props.describedByExtra].filter((id): id is string => Boolean(id))
  return ids.length ? ids.join(' ') : undefined
})

/* ── M3 portal scope: every teleported sheet is V2+M3 aware ──────────── */
const resolvedBackdropAttrs = computed<Record<string, string | undefined>>(() => ({
  'data-ui-system': 'v2-portal',
  ...props.backdropAttrs,
}))

/* ── Keyboard-safe layout ───────────────────────────────────────────── */
const { keyboardInsetPx } = useVisualViewportInset()

/* ── Scrim bookkeeping (strictly balanced, never leaks on unmount) ───── */
let scrimCounted = false

function syncScrim(active: boolean) {
  if (active === scrimCounted) return
  scrimCounted = active
  setThemeScrimCount(active ? 1 : -1)
}

watch(() => props.open, (open) => syncScrim(Boolean(open)), { immediate: true })

/* ── Drag-to-dismiss ────────────────────────────────────────────────── */
const dragOffsetY = ref(0)
const isDragging = ref(false)

let dragStartY = 0
let dragStartTime = 0
let lastMoveY = 0
let lastMoveTime = 0

const showDragHandle = computed(() => props.showHandle && props.closeOnBackdrop)
const canDrag = computed(() => props.draggable && props.closeOnBackdrop && !props.busy)

function now(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now()
}

function detachDragListeners() {
  if (typeof window === 'undefined') return
  window.removeEventListener('pointermove', onDragMove)
  window.removeEventListener('pointerup', onDragEnd)
  window.removeEventListener('pointercancel', onDragCancel)
}

function resetDrag() {
  detachDragListeners()
  dragOffsetY.value = 0
  isDragging.value = false
}

function beginDrag(event: PointerEvent) {
  if (!canDrag.value) return
  if (event.pointerType === 'mouse' && event.button !== 0) return
  if (typeof window === 'undefined') return

  dragStartY = event.clientY
  lastMoveY = event.clientY
  dragStartTime = now()
  lastMoveTime = dragStartTime
  dragOffsetY.value = 0
  isDragging.value = false

  window.addEventListener('pointermove', onDragMove, { passive: false })
  window.addEventListener('pointerup', onDragEnd)
  window.addEventListener('pointercancel', onDragCancel)
}

function onDragHandlePointerDown(event: PointerEvent) {
  beginDrag(event)
}

function onBodyPointerDown(event: PointerEvent) {
  if ((bodyRef.value?.scrollTop ?? 0) > 0) return
  const target = event.target as Element | null
  if (target?.closest('input, textarea, select, [contenteditable="true"], button, a[href], [role="slider"]')) {
    return
  }
  beginDrag(event)
}

function onDragMove(event: PointerEvent) {
  const deltaY = event.clientY - dragStartY

  if (!isDragging.value) {
    // Only a clearly downward pull on the handle/header starts the gesture so
    // taps and upward scrolls keep their native behaviour.
    if (deltaY <= SHEET_DRAG_START_SLOP_PX) return
    isDragging.value = true
  }

  if (deltaY <= 0) {
    dragOffsetY.value = 0
    return
  }

  dragOffsetY.value = deltaY
  lastMoveY = event.clientY
  lastMoveTime = now()

  if (event.cancelable) event.preventDefault()
}

function dismissDrag() {
  const elapsed = Math.max(1, lastMoveTime - dragStartTime)
  const velocity = (lastMoveY - dragStartY) / elapsed
  return dragOffsetY.value > SHEET_DRAG_DISMISS_OFFSET_PX || velocity > SHEET_DRAG_DISMISS_VELOCITY_PX_PER_MS
}

function onDragEnd() {
  if (!isDragging.value) {
    resetDrag()
    return
  }

  const shouldDismiss = dismissDrag()
  detachDragListeners()
  isDragging.value = false

  if (shouldDismiss) {
    dragOffsetY.value = 0
    emit('close')
    return
  }

  // Spring back through the CSS transition instead of jumping.
  dragOffsetY.value = 0
}

function onDragCancel() {
  dragOffsetY.value = 0
  isDragging.value = false
  detachDragListeners()
}

const sheetStyle = computed<CSSProperties>(() => {
  const style: CSSProperties = {}

  if (props.open && keyboardInsetPx.value > 0) {
    style.paddingBottom = `${keyboardInsetPx.value}px`
  }

  if (dragOffsetY.value > 0) {
    style.transform = `translate3d(0, ${dragOffsetY.value}px, 0)`
  }

  if (isDragging.value) style.transition = 'none'

  return style
})

function handleBackdropClick() {
  if (props.closeOnBackdrop) {
    emit('close')
  }
}

onBeforeUnmount(() => {
  resetDrag()
  syncScrim(false)
})
</script>

<template>
  <Teleport :to="teleportTo" defer>
    <Transition name="m3-sheet-scrim">
      <div
        v-if="open"
        class="ui-sheet-backdrop"
        :class="backdropClass"
        :style="backdropStyle"
        v-bind="resolvedBackdropAttrs"
        @click.self="handleBackdropClick"
      >
        <Transition name="m3-sheet">
          <section
            v-if="open"
            ref="containerRef"
            class="ui-bottom-sheet"
            :class="panelClass"
            role="dialog"
            aria-modal="true"
            :aria-labelledby="titleId"
            :aria-describedby="describedByValue"
            :aria-busy="busy ? 'true' : 'false'"
            :style="sheetStyle"
            tabindex="-1"
          >
            <div
              v-if="showDragHandle"
              class="ui-bottom-sheet__handle-wrap"
              aria-hidden="true"
              @pointerdown="onDragHandlePointerDown"
            >
              <span class="ui-bottom-sheet__handle" />
            </div>
            <header class="ui-bottom-sheet__header" :class="headerClass" @pointerdown="onDragHandlePointerDown">
              <div>
                <h2 :id="titleId" :class="titleClass">{{ title }}</h2>
                <p v-if="description" :id="descriptionId">{{ description }}</p>
              </div>
              <AppButton v-if="showClose" variant="ghost" size="sm" @click="$emit('close')">{{
                closeLabel
              }}</AppButton>
            </header>
            <div
              ref="bodyRef"
              class="ui-bottom-sheet__body"
              :class="bodyClass"
              @pointerdown="onBodyPointerDown"
            >
              <slot />
            </div>
            <footer v-if="$slots.actions" class="ui-bottom-sheet__actions" :class="actionsClass">
              <slot name="actions" />
            </footer>
          </section>
        </Transition>
      </div>
    </Transition>
  </Teleport>
</template>
