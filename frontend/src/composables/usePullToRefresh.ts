import { computed, onBeforeUnmount, readonly, ref, watch, type Ref } from 'vue'

/**
 * `usePullToRefresh` — native-feeling M3 pull-to-refresh gesture.
 *
 * The gesture only arms when the scroll container is at its very top, ignores
 * multi-touch and horizontal swipes, and applies rubber-band damping so the
 * pull never travels further than `88px`. Releasing past `thresholdPx` awaits
 * `onRefresh()` while `isRefreshing` keeps the indicator honest.
 */

export const PULL_TO_REFRESH_THRESHOLD_PX = 64
export const PULL_TO_REFRESH_MAX_PULL_PX = 88
export const PULL_TO_REFRESH_DAMPING = 0.45
export const PULL_TO_REFRESH_DIRECTION_LOCK_PX = 6
export const PULL_TO_REFRESH_ACTIVATION_SLOP_PX = 18

export type PullToRefreshOptions = {
  scrollElementRef: Readonly<Ref<HTMLElement | null>>
  onRefresh: () => void | Promise<void>
  disabled?: Readonly<Ref<boolean>> | boolean
  thresholdPx?: number
}

export type PullToRefreshState = {
  pullDistance: Readonly<Ref<number>>
  isPulling: Readonly<Ref<boolean>>
  isRefreshing: Readonly<Ref<boolean>>
  /** `0..1` progress towards the refresh threshold. */
  pullProgress: Readonly<Ref<number>>
  thresholdPx: number
}

export function usePullToRefresh(options: PullToRefreshOptions): PullToRefreshState {
  const thresholdPx = Math.max(1, options.thresholdPx ?? PULL_TO_REFRESH_THRESHOLD_PX)

  const pullDistance = ref(0)
  const isPulling = ref(false)
  const isRefreshing = ref(false)

  const pullProgress = computed(() =>
    Math.min(1, Math.max(0, pullDistance.value / thresholdPx)),
  )

  let element: HTMLElement | null = null
  let tracking = false
  let horizontalSwipe = false
  let trackedPointerId: number | null = null
  let startX = 0
  let startY = 0

  function isDisabled(): boolean {
    if (typeof options.disabled === 'boolean') return options.disabled
    return Boolean(options.disabled?.value)
  }

  function scrollTop(): number {
    return element?.scrollTop ?? 0
  }

  function resetPull() {
    pullDistance.value = 0
    isPulling.value = false
  }

  function stopTracking() {
    tracking = false
    horizontalSwipe = false
    trackedPointerId = null
    resetPull()
  }

  function damped(deltaY: number): number {
    const travelled = Math.max(0, deltaY) * PULL_TO_REFRESH_DAMPING
    return Math.min(PULL_TO_REFRESH_MAX_PULL_PX, Math.round(travelled * 100) / 100)
  }

  function onPointerDown(event: PointerEvent) {
    if (isDisabled() || isRefreshing.value) return
    if (event.pointerType === 'mouse') return
    if (typeof event.button === 'number' && event.button > 0) return
    const target = event.target as HTMLElement | null
    if (target?.closest?.('input, textarea, select, [contenteditable="true"]')) return

    // A second finger aborts the gesture instead of mixing touch positions.
    if (tracking || trackedPointerId !== null) {
      stopTracking()
      return
    }

    if (scrollTop() > 0) return

    tracking = true
    horizontalSwipe = false
    trackedPointerId = event.pointerId ?? 0
    startX = event.clientX ?? 0
    startY = event.clientY ?? 0
    resetPull()
  }

  function isTrackedPointer(event: PointerEvent): boolean {
    if (trackedPointerId === null || event.pointerId === undefined) return true
    return event.pointerId === trackedPointerId
  }

  function onPointerMove(event: PointerEvent) {
    if (!tracking || !isTrackedPointer(event)) return

    if (scrollTop() > 0) {
      stopTracking()
      return
    }

    const deltaX = (event.clientX ?? 0) - startX
    const deltaY = (event.clientY ?? 0) - startY

    if (
      !horizontalSwipe &&
      Math.abs(deltaX) > Math.abs(deltaY) &&
      Math.abs(deltaX) > PULL_TO_REFRESH_DIRECTION_LOCK_PX
    ) {
      horizontalSwipe = true
      resetPull()
      return
    }

    if (horizontalSwipe) return
    if (deltaY < PULL_TO_REFRESH_ACTIVATION_SLOP_PX) {
      resetPull()
      return
    }
    if (Math.abs(deltaX) > 0 && deltaY <= Math.abs(deltaX) * 1.25) {
      horizontalSwipe = true
      resetPull()
      return
    }

    pullDistance.value = damped(deltaY)
    isPulling.value = pullDistance.value > 0

    if (isPulling.value) event.preventDefault?.()
  }

  async function finishPointer() {
    if (!tracking) return

    const shouldRefresh = pullDistance.value >= thresholdPx
    tracking = false
    horizontalSwipe = false
    trackedPointerId = null
    resetPull()

    if (!shouldRefresh || isRefreshing.value) return

    isRefreshing.value = true
    try {
      await options.onRefresh()
    } finally {
      isRefreshing.value = false
    }
  }

  function onPointerUp(event: PointerEvent) {
    if (!isTrackedPointer(event)) return
    void finishPointer()
  }

  function onPointerCancel(event: PointerEvent) {
    if (!isTrackedPointer(event)) return
    stopTracking()
  }

  function attach(target: HTMLElement | null) {
    if (element === target) return
    detach()
    element = target
    if (!element) return

    element.addEventListener('pointerdown', onPointerDown)
    element.addEventListener('pointermove', onPointerMove, { passive: false })
    element.addEventListener('pointerup', onPointerUp)
    element.addEventListener('pointercancel', onPointerCancel)
    element.addEventListener('pointerleave', onPointerCancel)
  }

  function detach() {
    if (!element) return
    element.removeEventListener('pointerdown', onPointerDown)
    element.removeEventListener('pointermove', onPointerMove)
    element.removeEventListener('pointerup', onPointerUp)
    element.removeEventListener('pointercancel', onPointerCancel)
    element.removeEventListener('pointerleave', onPointerCancel)
    element = null
    stopTracking()
  }

  watch(options.scrollElementRef, (target) => attach(target), { immediate: true })
  onBeforeUnmount(detach)

  return {
    pullDistance: readonly(pullDistance),
    isPulling: readonly(isPulling),
    isRefreshing: readonly(isRefreshing),
    pullProgress: readonly(pullProgress),
    thresholdPx,
  }
}
