<script setup lang="ts">
import { nextTick, onUnmounted, ref } from 'vue'
import { Info } from 'lucide-vue-next'

withDefaults(defineProps<{
  text: string
  label?: string
  buttonTest?: string
  noteTest?: string
  floating?: boolean
  comfortableTarget?: boolean
}>(), {
  label: 'توضیحات',
  buttonTest: undefined,
  noteTest: undefined,
  floating: false,
  comfortableTarget: false,
})

const VIEWPORT_GUTTER_PX = 8

const isOpen = ref(false)
const timerId = ref<number | null>(null)
const noteRef = ref<HTMLElement | null>(null)
const popoverShiftX = ref(0)

function clearTimer() {
  if (timerId.value !== null) {
    window.clearTimeout(timerId.value)
    timerId.value = null
  }
}

/** Keep the note fully inside the viewport, including RTL edge cases. */
function clampNoteInViewport() {
  const note = noteRef.value
  if (!note || typeof window === 'undefined') return

  const viewportWidth = window.innerWidth || 0
  if (!viewportWidth) return

  const rect = note.getBoundingClientRect()
  if (!rect.width) return

  let shift = popoverShiftX.value
  const overflowRight = rect.right - (viewportWidth - VIEWPORT_GUTTER_PX)
  if (overflowRight > 0) shift -= Math.round(overflowRight)

  const overflowLeft = VIEWPORT_GUTTER_PX - (rect.left + shift - popoverShiftX.value)
  if (overflowLeft > 0) shift += Math.round(overflowLeft)

  popoverShiftX.value = shift
}

function showHelp() {
  isOpen.value = true
  popoverShiftX.value = 0
  clearTimer()
  void nextTick(clampNoteInViewport)
  timerId.value = window.setTimeout(() => {
    isOpen.value = false
    timerId.value = null
  }, 6000)
}

onUnmounted(clearTimer)
</script>

<template>
  <span
    class="help-popover"
    :class="{
      'help-popover--floating': floating,
      'help-popover--comfortable-target': comfortableTarget,
    }"
  >
    <button
      type="button"
      class="help-popover-trigger"
      :data-test="buttonTest"
      :aria-label="label"
      @click.stop="showHelp"
    >
      <Info :size="18" />
    </button>
    <Transition name="m3-menu">
      <span
        v-if="isOpen"
        ref="noteRef"
        class="help-popover-note"
        :data-test="noteTest"
        role="note"
        :style="{ '--help-popover-shift': `${popoverShiftX}px` }"
      >
        {{ text }}
      </span>
    </Transition>
  </span>
</template>

<style scoped>
.help-popover {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
}

.help-popover--floating {
  position: absolute;
  top: 1rem;
  left: 1rem;
  z-index: var(--md-sys-z-menu, 60);
}

.help-popover-trigger {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  width: 3rem;
  height: 3rem;
  min-width: 3rem;
  min-height: 3rem;
  padding: 0;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full, 999px);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  cursor: pointer;
  transition:
    border-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    background-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard);
}

.help-popover--comfortable-target .help-popover-trigger {
  box-sizing: border-box;
  inline-size: 3rem;
  block-size: 3rem;
  min-inline-size: 3rem;
  min-block-size: 3rem;
}

.help-popover-trigger:hover,
.help-popover-trigger:focus-visible {
  color: var(--md-sys-color-on-primary-container);
  border-color: var(--md-sys-color-primary);
  background: var(--md-sys-color-primary-container);
  box-shadow: none;
  outline: none;
}

.help-popover-note {
  position: absolute;
  top: calc(100% + 0.45rem);
  left: 0;
  width: min(17rem, calc(100vw - 2rem));
  padding: 0.72rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium, 12px);
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-highest);
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-small-size, 0.78rem);
  font-weight: 700;
  line-height: 1.8;
  text-align: right;
  box-shadow: var(--md-sys-elevation-level2);
  white-space: normal;
  z-index: var(--md-sys-z-menu, 60);
  transform: translateX(var(--help-popover-shift, 0px));
  transform-origin: top left;
}

.help-popover-note::before {
  content: '';
  position: absolute;
  top: -6px;
  left: 12px;
  width: 12px;
  height: 12px;
  background: inherit;
  border-left: 1px solid var(--md-sys-color-outline-variant);
  border-top: 1px solid var(--md-sys-color-outline-variant);
  transform: rotate(45deg);
}

@media (prefers-reduced-motion: reduce) {
  .help-popover-trigger {
    transition: none;
  }
}
</style>
