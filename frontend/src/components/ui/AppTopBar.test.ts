import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AppTopBar from './AppTopBar.vue'

type ObserverCallback = (entries: Array<{ isIntersecting: boolean }>) => void

class MockIntersectionObserver {
  static instances: MockIntersectionObserver[] = []
  callback: ObserverCallback
  observed: Element[] = []
  disconnected = false

  constructor(callback: ObserverCallback) {
    this.callback = callback
    MockIntersectionObserver.instances.push(this)
  }

  observe(element: Element) {
    this.observed.push(element)
  }

  disconnect() {
    this.disconnected = true
  }
}

const topBarSource = readFileSync(
  resolve(process.cwd(), 'src/components/ui/AppTopBar.vue'),
  'utf8',
)

afterEach(() => {
  vi.unstubAllGlobals()
  MockIntersectionObserver.instances = []
})

describe('AppTopBar.vue', () => {
  it('renders the leading, title, subtitle and actions slots', () => {
    const wrapper = mount(AppTopBar, {
      props: { title: 'تنظیمات', subtitle: 'مدیریت حساب' },
      slots: {
        leading: '<button class="back">بازگشت</button>',
        actions: '<button class="action">ذخیره</button>',
      },
    })

    const header = wrapper.get('header.ui-top-bar')
    expect(header.classes()).not.toContain('ui-top-bar--elevated')
    expect(header.get('h1.ui-top-bar__title').text()).toBe('تنظیمات')
    expect(header.get('.ui-top-bar__subtitle').text()).toBe('مدیریت حساب')
    expect(header.find('.ui-top-bar__leading .back').exists()).toBe(true)
    expect(header.find('.ui-top-bar__actions .action').exists()).toBe(true)
    wrapper.unmount()
  })

  it('supports a custom heading level and a default slot title', () => {
    const wrapper = mount(AppTopBar, {
      props: { headingLevel: 'h2' },
      slots: { default: 'پروفایل من' },
    })

    expect(wrapper.find('h1').exists()).toBe(false)
    expect(wrapper.get('h2.ui-top-bar__title').text()).toBe('پروفایل من')
    wrapper.unmount()
  })

  it('elevates after scrolling past its sentinel and disconnects on unmount', async () => {
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver)
    const wrapper = mount(AppTopBar, { props: { title: 'اعلان‌ها' } })

    const observer = MockIntersectionObserver.instances[0]
    expect(observer).toBeTruthy()
    expect(observer?.observed).toHaveLength(1)

    observer?.callback([{ isIntersecting: false }])
    await nextTick()
    expect(wrapper.get('header.ui-top-bar').classes()).toContain('ui-top-bar--elevated')

    observer?.callback([{ isIntersecting: true }])
    await nextTick()
    expect(wrapper.get('header.ui-top-bar').classes()).not.toContain('ui-top-bar--elevated')

    wrapper.unmount()
    expect(observer?.disconnected).toBe(true)
  })

  it('honours the explicit elevated prop without an observer', () => {
    const wrapper = mount(AppTopBar, { props: { title: 'کیف پول', elevated: true } })
    expect(wrapper.get('header.ui-top-bar').classes()).toContain('ui-top-bar--elevated')
    expect(MockIntersectionObserver.instances).toHaveLength(0)
    wrapper.unmount()
  })

  it('keeps the 64px M3 sticky surface and safe-area contract in CSS', () => {
    expect(topBarSource).toMatch(/min-height:\s*64px/)
    expect(topBarSource).toMatch(/padding-top:\s*var\(--ds-safe-area-top/)
    expect(topBarSource).toContain('position: sticky')
    expect(topBarSource).toContain('var(--md-sys-color-surface-container)')
    expect(topBarSource).toContain('var(--md-sys-elevation-level2)')
    expect(topBarSource).toContain('@media (prefers-reduced-motion: reduce)')
  })
})
