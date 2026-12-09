import type { DirectiveBinding } from 'vue'

/**
 * `v-ripple` — Material Design 3 pointer state ripple.
 *
 * The directive paints a single circular state layer that grows from the exact
 * pointer position, holds for as long as the pointer stays pressed and fades
 * out on release. It listens to Pointer Events so touch, pen and mouse share
 * one code path, ignores secondary mouse buttons and disabled targets, and
 * never mounts an animated node for users who ask for reduced motion.
 */

export const RIPPLE_FADE_MS = 200

type RippleState = {
  color: string
  pressed: boolean
  circle: HTMLSpanElement | null
  fadeTimer: number | null
  teardown: () => void
}

const rippleStates = new WeakMap<HTMLElement, RippleState>()

function prefersReducedMotion(): boolean {
  return Boolean(
    typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)')?.matches,
  )
}

function isDisabledTarget(el: HTMLElement): boolean {
  return (
    el.hasAttribute('disabled') ||
    el.getAttribute('aria-disabled') === 'true' ||
    el.classList.contains('is-disabled')
  )
}

function isNonPrimaryMouse(event: PointerEvent): boolean {
  return event.pointerType === 'mouse' && event.button !== 0
}

function resolveColor(binding: DirectiveBinding): string {
  const value: unknown = binding.value
  if (typeof value === 'string') return value.trim()
  if (value && typeof value === 'object') {
    const color = (value as { color?: unknown }).color
    if (typeof color === 'string') return color.trim()
  }
  return ''
}

function resolveDiameter(rect: DOMRect, x: number, y: number): number {
  const furthestX = Math.max(x, rect.width - x)
  const furthestY = Math.max(y, rect.height - y)
  return Math.max(1, Math.ceil(Math.hypot(furthestX, furthestY) * 2))
}

function clearFadeTimer(state: RippleState): void {
  if (state.fadeTimer === null) return
  window.clearTimeout(state.fadeTimer)
  state.fadeTimer = null
}

function removeCircle(state: RippleState): void {
  clearFadeTimer(state)
  state.circle?.remove()
  state.circle = null
  state.pressed = false
}

function pressRipple(el: HTMLElement, state: RippleState, event: PointerEvent): void {
  if (prefersReducedMotion() || isDisabledTarget(el) || isNonPrimaryMouse(event)) return

  removeCircle(state)

  const rect = el.getBoundingClientRect()
  const usesElementCenter = event.clientX === 0 && event.clientY === 0
  const x = usesElementCenter ? rect.width / 2 : event.clientX - rect.left
  const y = usesElementCenter ? rect.height / 2 : event.clientY - rect.top
  const diameter = resolveDiameter(rect, x, y)

  const circle = document.createElement('span')
  circle.className = 'ripple-effect'
  circle.setAttribute('aria-hidden', 'true')
  circle.style.width = `${diameter}px`
  circle.style.height = `${diameter}px`
  circle.style.left = `${x - diameter / 2}px`
  circle.style.top = `${y - diameter / 2}px`
  if (state.color) circle.style.backgroundColor = state.color

  el.appendChild(circle)
  // Force one reflow so the browser animates scale(0) → pressed instead of
  // painting the fully expanded circle on its first frame.
  void circle.offsetWidth
  circle.classList.add('is-pressed')

  state.circle = circle
  state.pressed = true
}

function releaseRipple(state: RippleState): void {
  const circle = state.circle
  if (!circle || !state.pressed) return

  state.pressed = false
  circle.classList.remove('is-pressed')
  circle.classList.add('is-releasing')

  clearFadeTimer(state)
  state.fadeTimer = window.setTimeout(() => {
    state.fadeTimer = null
    circle.remove()
    if (state.circle === circle) state.circle = null
  }, RIPPLE_FADE_MS)
}

function mountRipple(el: HTMLElement, binding: DirectiveBinding): void {
  const state: RippleState = {
    color: resolveColor(binding),
    pressed: false,
    circle: null,
    fadeTimer: null,
    teardown: () => undefined,
  }

  const onPointerDown = (event: PointerEvent) => {
    // A new press always replaces the previous circle (one ripple at a time).
    pressRipple(el, state, event)
  }
  const onPointerUp = () => releaseRipple(state)
  const onPointerCancel = () => releaseRipple(state)
  const onPointerLeave = () => releaseRipple(state)

  el.addEventListener('pointerdown', onPointerDown)
  el.addEventListener('pointerup', onPointerUp)
  el.addEventListener('pointercancel', onPointerCancel)
  el.addEventListener('pointerleave', onPointerLeave)

  state.teardown = () => {
    el.removeEventListener('pointerdown', onPointerDown)
    el.removeEventListener('pointerup', onPointerUp)
    el.removeEventListener('pointercancel', onPointerCancel)
    el.removeEventListener('pointerleave', onPointerLeave)
    removeCircle(state)
  }

  rippleStates.set(el, state)
}

function unmountRipple(el: HTMLElement): void {
  const state = rippleStates.get(el)
  if (!state) return
  state.teardown()
  rippleStates.delete(el)
}

export const vRipple = {
  mounted(el: HTMLElement, binding: DirectiveBinding) {
    el.classList.add('ripple-container')
    // Re-mounting the same element must never duplicate listeners.
    unmountRipple(el)
    mountRipple(el, binding)
  },
  updated(el: HTMLElement, binding: DirectiveBinding) {
    const state = rippleStates.get(el)
    if (state) state.color = resolveColor(binding)
  },
  unmounted(el: HTMLElement) {
    unmountRipple(el)
  },
}

export default vRipple

