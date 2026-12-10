import { mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  PULL_TO_REFRESH_ACTIVATION_SLOP_PX,
  PULL_TO_REFRESH_DAMPING,
  PULL_TO_REFRESH_MAX_PULL_PX,
  usePullToRefresh,
  type PullToRefreshOptions,
  type PullToRefreshState,
} from './usePullToRefresh'

function createScroller(scrollTop = 0): HTMLElement {
  const element = document.createElement('div')
  Object.defineProperty(element, 'scrollTop', {
    value: scrollTop,
    writable: true,
    configurable: true,
  })
  document.body.appendChild(element)
  return element
}

function mountGesture(options: Partial<PullToRefreshOptions> = {}) {
  const element = createScroller()
  let state!: PullToRefreshState

  const Probe = defineComponent({
    template: '<div />',
    setup() {
      state = usePullToRefresh({
        scrollElementRef: ref(element),
        onRefresh: () => undefined,
        ...options,
      })
      return () => null
    },
  })

  const wrapper = mount(Probe)
  return { wrapper, element, state }
}

function pointer(type: string, init: PointerEventInit = {}): PointerEvent {
  return new PointerEvent(type, { bubbles: true, cancelable: true, ...init })
}

async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0))
}

afterEach(() => {
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('usePullToRefresh', () => {
  it('exposes the documented defaults', () => {
    const { state, wrapper } = mountGesture()
    expect(state.thresholdPx).toBe(64)
    expect(PULL_TO_REFRESH_MAX_PULL_PX).toBe(88)
    expect(PULL_TO_REFRESH_DAMPING).toBe(0.45)
    expect(state.pullDistance.value).toBe(0)
    expect(state.pullProgress.value).toBe(0)
    expect(state.isPulling.value).toBe(false)
    wrapper.unmount()
  })

  it('tracks a damped downward pull with progress and caps at 88px', () => {
    const { wrapper, element, state } = mountGesture()

    element.dispatchEvent(pointer('pointerdown', { clientX: 10, clientY: 10 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 10, clientY: 110 }))

    expect(state.pullDistance.value).toBeCloseTo(45, 2)
    expect(state.isPulling.value).toBe(true)
    expect(state.pullProgress.value).toBeCloseTo(45 / 64, 4)

    element.dispatchEvent(pointer('pointermove', { clientX: 10, clientY: 600 }))
    expect(state.pullDistance.value).toBe(PULL_TO_REFRESH_MAX_PULL_PX)
    expect(state.pullProgress.value).toBe(1)

    element.dispatchEvent(pointer('pointerup'))
    wrapper.unmount()
  })

  it('ignores gestures when the scroller is not at the top', () => {
    const { wrapper, element, state } = mountGesture()
    ;(element as HTMLElement & { scrollTop: number }).scrollTop = 24

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120 }))

    expect(state.pullDistance.value).toBe(0)
    expect(state.isPulling.value).toBe(false)
    wrapper.unmount()
  })

  it('ignores horizontal swipes and upward drags', () => {
    const { wrapper, element, state } = mountGesture()

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 80, clientY: 12 }))
    expect(state.pullDistance.value).toBe(0)

    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: -60 }))
    expect(state.pullDistance.value).toBe(0)
    expect(state.isPulling.value).toBe(false)
    wrapper.unmount()
  })

  it('ignores multi-touch and disabled state', () => {
    const disabled = ref(false)
    const { wrapper, element, state } = mountGesture({ disabled })

    // A second finger aborts the gesture instead of mixing touch positions.
    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerId: 1 }))
    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerId: 2 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120, pointerId: 2 }))
    expect(state.pullDistance.value).toBe(0)

    disabled.value = true
    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120 }))
    expect(state.pullDistance.value).toBe(0)
    wrapper.unmount()
  })

  it('calls onRefresh only when released past the threshold', async () => {
    const refreshGate: { resolve: (() => void) | null } = { resolve: null }
    const onRefresh = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          refreshGate.resolve = resolve
        }),
    )

    const { wrapper, element, state } = mountGesture({ onRefresh, thresholdPx: 40 })

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 40 }))
    expect(state.pullDistance.value).toBe(18)
    element.dispatchEvent(pointer('pointerup'))
    await flush()
    expect(onRefresh).not.toHaveBeenCalled()
    expect(state.isRefreshing.value).toBe(false)

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 200 }))
    expect(state.pullDistance.value).toBe(88)
    element.dispatchEvent(pointer('pointerup'))
    await flush()

    expect(onRefresh).toHaveBeenCalledTimes(1)
    expect(state.isRefreshing.value).toBe(true)
    expect(state.pullDistance.value).toBe(0)
    expect(state.isPulling.value).toBe(false)

    refreshGate.resolve?.()
    await flush()
    expect(state.isRefreshing.value).toBe(false)

    wrapper.unmount()
  })

  it('resets and stops tracking when the scroller leaves the top mid-gesture', () => {
    const { wrapper, element, state } = mountGesture()

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 100 }))
    expect(state.pullDistance.value).toBeCloseTo(45, 2)

    ;(element as HTMLElement & { scrollTop: number }).scrollTop = 12
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 140 }))
    expect(state.pullDistance.value).toBe(0)

    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 200 }))
    expect(state.pullDistance.value).toBe(0)
    wrapper.unmount()
  })

  it('ignores tap jitter below the vertical activation slop, mouse/secondary buttons, inputs, and diagonal swipes', () => {
    const input = document.createElement('input')
    const { wrapper, element, state } = mountGesture()
    element.appendChild(input)

    // Micro-jitter during taps (2px, 10px, 17px < 18px) must never arm pull-to-refresh.
    for (const dy of [2, 10, PULL_TO_REFRESH_ACTIVATION_SLOP_PX - 1]) {
      const move = pointer('pointermove', { clientX: 10, clientY: 10 + dy })
      const preventSpy = vi.spyOn(move, 'preventDefault')
      element.dispatchEvent(pointer('pointerdown', { clientX: 10, clientY: 10 }))
      element.dispatchEvent(move)
      expect(state.isPulling.value).toBe(false)
      expect(state.pullDistance.value).toBe(0)
      expect(preventSpy).not.toHaveBeenCalled()
      element.dispatchEvent(pointer('pointerup'))
    }

    // Desktop mouse drags and right-clicks do not arm mobile pull-to-refresh.
    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerType: 'mouse' }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120, pointerType: 'mouse' }))
    expect(state.isPulling.value).toBe(false)

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerType: 'touch', button: 2 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120, pointerType: 'touch' }))
    expect(state.isPulling.value).toBe(false)

    // Starting on an input inside the scroller must not arm pull-to-refresh.
    input.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerType: 'touch' }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 120, pointerType: 'touch' }))
    expect(state.isPulling.value).toBe(false)

    // Weak diagonal swipes (deltaY <= 1.25 * |deltaX|) are ignored as horizontal gestures.
    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0, pointerType: 'touch' }))
    element.dispatchEvent(pointer('pointermove', { clientX: 20, clientY: 22, pointerType: 'touch' }))
    expect(state.isPulling.value).toBe(false)

    wrapper.unmount()
  })

  it('detaches every listener on unmount', () => {
    const { wrapper, element, state } = mountGesture()
    const removeEventListener = vi.spyOn(element, 'removeEventListener')

    wrapper.unmount()

    const removed = removeEventListener.mock.calls.map(([type]) => type)
    expect(removed).toEqual(
      expect.arrayContaining(['pointerdown', 'pointermove', 'pointerup', 'pointercancel']),
    )

    element.dispatchEvent(pointer('pointerdown', { clientX: 0, clientY: 0 }))
    element.dispatchEvent(pointer('pointermove', { clientX: 0, clientY: 200 }))
    element.dispatchEvent(pointer('pointerup'))
    expect(state.pullDistance.value).toBe(0)
    expect(state.isRefreshing.value).toBe(false)
  })
})
