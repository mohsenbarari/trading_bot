import { mount } from '@vue/test-utils'
import { defineComponent, type Ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { computeKeyboardInset, useVisualViewportInset } from './useVisualViewportInset'

type FakeViewport = EventTarget & { height: number; offsetTop: number }

function fakeViewport(height: number, offsetTop = 0): FakeViewport {
  const viewport = new EventTarget() as FakeViewport
  viewport.height = height
  viewport.offsetTop = offsetTop
  return viewport
}

function mountInset() {
  const Probe = defineComponent({
    template: '<p data-inset>{{ inset.keyboardInsetPx }}</p>',
    setup() {
      return { inset: useVisualViewportInset() }
    },
  })
  return mount(Probe)
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('computeKeyboardInset', () => {
  it('returns 0 without a visual viewport (jsdom / SSR fallback)', () => {
    expect(computeKeyboardInset(null, 800)).toBe(0)
    expect(computeKeyboardInset(undefined, 800)).toBe(0)
  })

  it('rounds the inset and never reports a negative overlap', () => {
    expect(computeKeyboardInset({ height: 500, offsetTop: 0 }, 800)).toBe(300)
    expect(computeKeyboardInset({ height: 400, offsetTop: 200 }, 800)).toBe(200)
    expect(computeKeyboardInset({ height: 799.4, offsetTop: 0 }, 800)).toBe(1)
    expect(computeKeyboardInset({ height: 800, offsetTop: 0 }, 800)).toBe(0)
    expect(computeKeyboardInset({ height: 900, offsetTop: 0 }, 800)).toBe(0)
  })
})

describe('useVisualViewportInset', () => {
  it('stays at 0 when the environment exposes no visualViewport', () => {
    const wrapper = mountInset()
    expect(wrapper.get('[data-inset]').text()).toBe('0')
    wrapper.unmount()
  })

  it('tracks keyboard height through resize and scroll events', async () => {
    const viewport = fakeViewport(800, 0)
    vi.stubGlobal('visualViewport', viewport)
    vi.stubGlobal('innerHeight', 800)

    const wrapper = mountInset()
    expect(wrapper.get('[data-inset]').text()).toBe('0')

    viewport.height = 480
    viewport.dispatchEvent(new Event('resize'))
    await wrapper.vm.$nextTick()
    expect(wrapper.get('[data-inset]').text()).toBe('320')

    viewport.height = 600
    viewport.offsetTop = 120
    viewport.dispatchEvent(new Event('scroll'))
    await wrapper.vm.$nextTick()
    expect(wrapper.get('[data-inset]').text()).toBe('80')

    wrapper.unmount()
  })

  it('removes both listeners and resets to 0 when the component unmounts', async () => {
    const viewport = fakeViewport(800, 0)
    vi.stubGlobal('visualViewport', viewport)
    vi.stubGlobal('innerHeight', 800)
    const addEventListener = vi.spyOn(viewport, 'addEventListener')
    const removeEventListener = vi.spyOn(viewport, 'removeEventListener')

    const wrapper = mountInset()
    const listened = addEventListener.mock.calls.map(([type]) => type)
    expect(listened).toEqual(expect.arrayContaining(['resize', 'scroll']))

    viewport.height = 400
    viewport.dispatchEvent(new Event('resize'))
    await wrapper.vm.$nextTick()
    expect(wrapper.get('[data-inset]').text()).toBe('400')

    const inset = (wrapper.vm as unknown as { inset: { keyboardInsetPx: Ref<number> } }).inset
      .keyboardInsetPx
    expect(inset.value).toBe(400)

    wrapper.unmount()
    const removed = removeEventListener.mock.calls.map(([type]) => type)
    expect(removed).toEqual(expect.arrayContaining(['resize', 'scroll']))

    // Detach also resets the inset and stops reacting to further events.
    expect(inset.value).toBe(0)
    viewport.height = 100
    viewport.dispatchEvent(new Event('resize'))
    expect(inset.value).toBe(0)
  })
})
