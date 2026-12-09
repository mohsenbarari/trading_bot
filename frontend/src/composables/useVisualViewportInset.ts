import { onBeforeUnmount, onMounted, readonly, ref, type Ref } from 'vue'

/**
 * `useVisualViewportInset` — tracks the on-screen keyboard inset.
 *
 * `window.visualViewport` is the only reliable signal for the software
 * keyboard on iOS Safari and Android Chrome: `window.innerHeight` keeps the
 * full layout height while `visualViewport.height` shrinks and `offsetTop`
 * grows as the page is panned. The inset is the part of the layout viewport
 * that the keyboard currently covers.
 */

export type VisualViewportLike = {
  height: number
  offsetTop: number
}

export const KEYBOARD_INSET_MIN_PX = 0

/** Pure helper so callers (and tests) can resolve an inset without a listener. */
export function computeKeyboardInset(
  viewport: VisualViewportLike | null | undefined,
  layoutHeight: number = typeof window === 'undefined' ? 0 : window.innerHeight,
): number {
  if (!viewport) return KEYBOARD_INSET_MIN_PX

  const inset = layoutHeight - viewport.height - (viewport.offsetTop ?? 0)
  if (!Number.isFinite(inset)) return KEYBOARD_INSET_MIN_PX

  return Math.max(KEYBOARD_INSET_MIN_PX, Math.round(inset))
}

export type VisualViewportInset = {
  /** Height in pixels currently covered by the software keyboard (never `< 0`). */
  keyboardInsetPx: Readonly<Ref<number>>
  /** Re-read the viewport without waiting for the next `resize`/`scroll` event. */
  refresh: () => number
}

export function useVisualViewportInset(): VisualViewportInset {
  const keyboardInsetPx = ref(KEYBOARD_INSET_MIN_PX)
  let viewport: VisualViewport | null = null

  function resolveViewport(): VisualViewport | null {
    if (typeof window === 'undefined') return null
    return window.visualViewport ?? null
  }

  function sync() {
    if (!viewport) viewport = resolveViewport()
    keyboardInsetPx.value = computeKeyboardInset(viewport)
    return keyboardInsetPx.value
  }

  function attach() {
    viewport = resolveViewport()
    if (!viewport) {
      keyboardInsetPx.value = KEYBOARD_INSET_MIN_PX
      return
    }

    viewport.addEventListener('resize', sync)
    viewport.addEventListener('scroll', sync)
    sync()
  }

  function detach() {
    if (!viewport) return
    viewport.removeEventListener('resize', sync)
    viewport.removeEventListener('scroll', sync)
    viewport = null
    keyboardInsetPx.value = KEYBOARD_INSET_MIN_PX
  }

  onMounted(attach)
  onBeforeUnmount(detach)

  return {
    keyboardInsetPx: readonly(keyboardInsetPx),
    refresh: sync,
  }
}
