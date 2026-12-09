import { afterEach, describe, expect, it, vi } from 'vitest'
import { RIPPLE_FADE_MS, vRipple } from './ripple'

const RECT = {
  width: 120,
  height: 48,
  left: 10,
  top: 20,
  right: 130,
  bottom: 68,
  x: 10,
  y: 20,
  toJSON: () => ({}),
}

function createTarget(options: { rect?: DOMRect } = {}): HTMLButtonElement {
  const element = document.createElement('button')
  document.body.appendChild(element)
  vi.spyOn(element, 'getBoundingClientRect').mockReturnValue((options.rect ?? RECT) as DOMRect)
  vRipple.mounted(element, { value: undefined } as never)
  return element
}

function pointer(
  type: 'pointerdown' | 'pointerup' | 'pointercancel' | 'pointerleave',
  init: PointerEventInit = {},
): PointerEvent {
  return new PointerEvent(type, { bubbles: true, cancelable: true, ...init })
}

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('vRipple', () => {
  it('expands one circular ripple from the pointer, holds it, and removes it on pointerup', async () => {
    vi.useFakeTimers()
    const element = createTarget()
    expect(element.classList.contains('ripple-container')).toBe(true)

    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40, pointerType: 'touch' }))
    const ripples = element.querySelectorAll<HTMLElement>('.ripple-effect')
    expect(ripples).toHaveLength(1)

    // Furthest corner from (20, 20) inside a 120×48 box → hypot(100, 28) * 2.
    expect(ripples[0]!.style.width).toBe('208px')
    expect(ripples[0]!.style.height).toBe('208px')
    expect(ripples[0]!.style.left).toBe('-84px')
    expect(ripples[0]!.style.top).toBe('-84px')
    expect(ripples[0]!.classList.contains('is-pressed')).toBe(true)
    expect(ripples[0]!.style.backgroundColor).toBe('')

    // A second press replaces the previous circle instead of stacking.
    element.dispatchEvent(pointer('pointerdown', { clientX: 50, clientY: 50 }))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(1)

    element.dispatchEvent(pointer('pointerup'))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(1)
    expect(element.querySelector<HTMLElement>('.ripple-effect')!.classList.contains('is-releasing')).toBe(true)

    await vi.advanceTimersByTimeAsync(RIPPLE_FADE_MS)
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)
  })

  it('releases the ripple on pointercancel and pointerleave without leaving DOM behind', async () => {
    vi.useFakeTimers()
    const element = createTarget()

    element.dispatchEvent(pointer('pointerdown', { clientX: 20, clientY: 30 }))
    element.dispatchEvent(pointer('pointercancel'))
    await vi.advanceTimersByTimeAsync(RIPPLE_FADE_MS)
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)

    element.dispatchEvent(pointer('pointerdown', { clientX: 20, clientY: 30 }))
    element.dispatchEvent(pointer('pointerleave'))
    await vi.advanceTimersByTimeAsync(RIPPLE_FADE_MS)
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)
  })

  it('uses the element centre when the pointer reports no coordinates', () => {
    const element = createTarget()
    element.dispatchEvent(pointer('pointerdown'))

    const ripple = element.querySelector<HTMLElement>('.ripple-effect')
    expect(ripple).toBeTruthy()
    // Centre (60, 24) → furthest corner (60, 24) → hypot(60, 24) * 2 = 130.
    expect(ripple!.style.width).toBe('130px')
    expect(ripple!.style.left).toBe('-5px')
    expect(ripple!.style.top).toBe('-41px')
  })

  it('ignores secondary mouse buttons and disabled targets', () => {
    const element = createTarget()
    element.dispatchEvent(pointer('pointerdown', { pointerType: 'mouse', button: 2 }))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)

    element.dispatchEvent(pointer('pointerdown', { pointerType: 'mouse', button: 0 }))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(1)
    document.body.innerHTML = ''

    const disabledElement = createTarget()
    disabledElement.setAttribute('disabled', '')
    disabledElement.dispatchEvent(pointer('pointerdown', { clientX: 12, clientY: 12 }))
    expect(disabledElement.querySelectorAll('.ripple-effect')).toHaveLength(0)
    document.body.innerHTML = ''

    const ariaDisabled = createTarget()
    ariaDisabled.setAttribute('aria-disabled', 'true')
    ariaDisabled.dispatchEvent(pointer('pointerdown', { clientX: 12, clientY: 12 }))
    expect(ariaDisabled.querySelectorAll('.ripple-effect')).toHaveLength(0)
    document.body.innerHTML = ''

    const classDisabled = createTarget()
    classDisabled.classList.add('is-disabled')
    classDisabled.dispatchEvent(pointer('pointerdown', { clientX: 12, clientY: 12 }))
    expect(classDisabled.querySelectorAll('.ripple-effect')).toHaveLength(0)
  })

  it('skips the animated node entirely when the user prefers reduced motion', () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(prefers-reduced-motion: reduce)',
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }))

    const element = createTarget()
    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40 }))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)
  })

  it('applies a custom ripple colour from the binding and refreshes it on update', () => {
    const element = createTarget()
    vRipple.updated(element, { value: 'rgba(10, 20, 30, 0.4)' } as never)
    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40 }))

    expect(element.querySelector<HTMLElement>('.ripple-effect')!.style.backgroundColor).toBe(
      'rgba(10, 20, 30, 0.4)',
    )

    vRipple.updated(element, { value: { color: 'rgb(1, 2, 3)' } } as never)
    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40 }))
    expect(element.querySelector<HTMLElement>('.ripple-effect')!.style.backgroundColor).toBe(
      'rgb(1, 2, 3)',
    )
  })

  it('removes every listener and pending timer on unmounted', async () => {
    vi.useFakeTimers()
    const element = createTarget()
    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40 }))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(1)

    const removeEventListener = vi.spyOn(element, 'removeEventListener')
    vRipple.unmounted(element)

    expect(removeEventListener).toHaveBeenCalledWith('pointerdown', expect.any(Function))
    expect(removeEventListener).toHaveBeenCalledWith('pointerup', expect.any(Function))
    expect(removeEventListener).toHaveBeenCalledWith('pointercancel', expect.any(Function))
    expect(removeEventListener).toHaveBeenCalledWith('pointerleave', expect.any(Function))
    expect(removeEventListener).toHaveBeenCalledTimes(4)
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)
    expect(vi.getTimerCount()).toBe(0)

    // After teardown the directive no longer reacts to pointer events.
    element.dispatchEvent(pointer('pointerdown', { clientX: 30, clientY: 40 }))
    element.dispatchEvent(pointer('pointerup'))
    expect(element.querySelectorAll('.ripple-effect')).toHaveLength(0)
  })
})
