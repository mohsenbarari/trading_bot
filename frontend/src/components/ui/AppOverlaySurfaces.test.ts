import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AppBottomSheet from './AppBottomSheet.vue'
import AppConfirmDialog from './AppConfirmDialog.vue'
import AppResponsiveDialog from './AppResponsiveDialog.vue'
import AppActionOverflow from './AppActionOverflow.vue'
import { getThemeScrimCount, setThemeScrimCount } from '../../composables/useThemeColor'

function pointer(type: string, init: PointerEventInit = {}): PointerEvent {
  return new PointerEvent(type, { bubbles: true, cancelable: true, ...init })
}

beforeEach(() => {
  setThemeScrimCount(-getThemeScrimCount())
})

afterEach(() => {
  vi.restoreAllMocks()
  setThemeScrimCount(-getThemeScrimCount())
  document.body.innerHTML = ''
})

describe('AppBottomSheet M3 overlay surface', () => {
  it('marks the teleported backdrop as a V2 portal and keeps the scrim count balanced', async () => {
    const wrapper = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      attachTo: document.body,
    })
    await nextTick()

    const backdrop = document.body.querySelector<HTMLElement>('.ui-sheet-backdrop')
    expect(backdrop?.getAttribute('data-ui-system')).toBe('v2-portal')
    expect(getThemeScrimCount()).toBe(1)

    // Unmounting while open must never leak a positive scrim count.
    wrapper.unmount()
    await nextTick()
    expect(getThemeScrimCount()).toBe(0)
  })

  it('honours an explicitly supplied portal scope', async () => {
    const wrapper = mount(AppBottomSheet, {
      props: {
        open: true,
        title: 'فیلترها',
        backdropAttrs: { 'data-ui-system': 'v2', 'data-test': 'custom' },
      },
      attachTo: document.body,
    })
    await nextTick()

    const backdrop = document.body.querySelector<HTMLElement>('.ui-sheet-backdrop')
    expect(backdrop?.getAttribute('data-ui-system')).toBe('v2')
    expect(backdrop?.getAttribute('data-test')).toBe('custom')
    wrapper.unmount()
  })

  it('renders the 32x4px drag handle whenever backdrop dismissal is allowed', async () => {
    const dismissable = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      attachTo: document.body,
    })
    await nextTick()
    expect(document.body.querySelectorAll('.ui-bottom-sheet__handle')).toHaveLength(1)
    expect(document.body.querySelector('.ui-bottom-sheet__handle-wrap')).toBeTruthy()
    dismissable.unmount()

    const guarded = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها', closeOnBackdrop: false },
      attachTo: document.body,
    })
    await nextTick()
    expect(document.body.querySelectorAll('.ui-bottom-sheet__handle')).toHaveLength(0)
    guarded.unmount()

    const noHandle = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها', showHandle: false },
      attachTo: document.body,
    })
    await nextTick()
    expect(document.body.querySelectorAll('.ui-bottom-sheet__handle')).toHaveLength(0)
    noHandle.unmount()
  })

  it('dismisses past 96px, on fast downward velocity, and springs back otherwise', async () => {
    let time = 1000
    vi.spyOn(performance, 'now').mockImplementation(() => time)

    const wrapper = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      attachTo: document.body,
    })
    await nextTick()

    const handle = document.body.querySelector<HTMLElement>('.ui-bottom-sheet__handle-wrap')!
    const sheet = () => document.body.querySelector<HTMLElement>('.ui-bottom-sheet')!

    // 50px slow drag springs back without closing.
    handle.dispatchEvent(pointer('pointerdown', { clientY: 100 }))
    time = 2000
    window.dispatchEvent(pointer('pointermove', { clientY: 150 }))
    await nextTick()
    expect(sheet().style.transform).toBe('translate3d(0, 50px, 0)')
    expect(sheet().style.transition).toBe('none')
    window.dispatchEvent(pointer('pointerup'))
    await nextTick()
    expect(wrapper.emitted('close')).toBeUndefined()
    expect(sheet().style.transform).toBe('')

    // 120px drag dismisses on distance alone.
    time = 3000
    handle.dispatchEvent(pointer('pointerdown', { clientY: 100 }))
    time = 3001
    window.dispatchEvent(pointer('pointermove', { clientY: 220 }))
    await nextTick()
    window.dispatchEvent(pointer('pointerup'))
    await nextTick()
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('dismisses on a fast flick even below the distance threshold', async () => {
    let time = 1000
    vi.spyOn(performance, 'now').mockImplementation(() => time)

    const wrapper = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      attachTo: document.body,
    })
    await nextTick()

    const handle = document.body.querySelector<HTMLElement>('.ui-bottom-sheet__handle-wrap')!
    handle.dispatchEvent(pointer('pointerdown', { clientY: 100 }))
    time = 1100
    window.dispatchEvent(pointer('pointermove', { clientY: 180 }))
    await nextTick()
    window.dispatchEvent(pointer('pointerup'))
    await nextTick()

    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('ignores body drags while the sheet body is scrolled', async () => {
    const wrapper = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      attachTo: document.body,
      slots: { default: '<p>محتوا</p>' },
    })
    await nextTick()

    const body = document.body.querySelector<HTMLElement>('.ui-bottom-sheet__body')!
    Object.defineProperty(body, 'scrollTop', { value: 40, writable: true, configurable: true })

    body.dispatchEvent(pointer('pointerdown', { clientY: 100 }))
    window.dispatchEvent(pointer('pointermove', { clientY: 300 }))
    await nextTick()

    expect(document.body.querySelector<HTMLElement>('.ui-bottom-sheet')!.style.transform).toBe('')
    window.dispatchEvent(pointer('pointerup'))
    await nextTick()
    expect(wrapper.emitted('close')).toBeUndefined()
    wrapper.unmount()
  })
})

describe('AppConfirmDialog + AppResponsiveDialog M3 overlay surfaces', () => {
  it('scopes the confirm dialog backdrop and cancels on a backdrop click', async () => {
    const wrapper = mount(AppConfirmDialog, {
      props: { open: true, title: 'حذف', message: 'ادامه؟' },
      attachTo: document.body,
    })
    await nextTick()

    const backdrop = document.body.querySelector<HTMLElement>('.ui-dialog-backdrop')!
    expect(backdrop.getAttribute('data-ui-system')).toBe('v2-portal')
    expect(getThemeScrimCount()).toBe(1)

    backdrop.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.emitted('cancel')).toHaveLength(1)

    await wrapper.setProps({ busy: true })
    backdrop.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.emitted('cancel')).toHaveLength(1)

    wrapper.unmount()
    await nextTick()
    expect(getThemeScrimCount()).toBe(0)
  })

  it('scopes the responsive dialog backdrop and keeps the scrim balanced', async () => {
    const wrapper = mount(AppResponsiveDialog, {
      props: { open: true, title: 'جزئیات' },
      attachTo: document.body,
    })
    await nextTick()

    const backdrop = document.body.querySelector<HTMLElement>('.ui-responsive-dialog-backdrop')!
    expect(backdrop.getAttribute('data-ui-system')).toBe('v2-portal')
    expect(getThemeScrimCount()).toBe(1)

    await wrapper.setProps({ open: false })
    await nextTick()
    expect(getThemeScrimCount()).toBe(0)
    wrapper.unmount()
    expect(getThemeScrimCount()).toBe(0)
  })
})

describe('AppActionOverflow menu placement', () => {
  it('flips upward and clamps horizontally inside the viewport', async () => {
    vi.stubGlobal('innerHeight', 600)
    vi.stubGlobal('innerWidth', 360)

    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(
      function (this: HTMLElement) {
        const empty = { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0, x: 0, y: 0, toJSON: () => ({}) }
        if (this.getAttribute('role') === 'menu') {
          // Overflows the 360px viewport by 28px on the right edge.
          return { ...empty, top: 590, bottom: 740, left: 220, right: 380, width: 160, height: 150, x: 220, y: 590 } as DOMRect
        }
        if (this.getAttribute('aria-label') === 'بیشتر') {
          return { ...empty, top: 540, bottom: 580, left: 300, right: 340, width: 40, height: 40, x: 300, y: 540 } as DOMRect
        }
        return empty as DOMRect
      },
    )

    const wrapper = mount(AppActionOverflow, {
      attachTo: document.body,
      props: {
        actions: [
          { id: 'copy-web', label: 'کپی لینک وب' },
          { id: 'cancel', label: 'لغو دعوت', tone: 'danger' },
        ],
      },
      slots: { default: '<button type="button">بررسی دعوت</button>' },
    })
    await nextTick()

    await wrapper.get('button[aria-label="بیشتر"]').trigger('click')
    await nextTick()
    await nextTick()
    await nextTick()

    const panel = wrapper.get('[role="menu"]')
    expect(panel.classes()).toContain('ui-action-overflow__panel--above')
    expect((panel.element as HTMLElement).style.getPropertyValue('--ui-overflow-shift-x')).toBe(
      '-28px',
    )

    wrapper.unmount()
    rect.mockRestore()
    vi.unstubAllGlobals()
  })
})
