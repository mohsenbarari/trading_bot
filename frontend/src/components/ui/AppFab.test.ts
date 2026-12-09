import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import AppFab from './AppFab.vue'

const fabSource = readFileSync(resolve(process.cwd(), 'src/components/ui/AppFab.vue'), 'utf8')

describe('AppFab.vue', () => {
  it('renders an accessible 56px primary FAB by default', () => {
    const wrapper = mount(AppFab, {
      props: { label: 'ایجاد پیشنهاد' },
      slots: { default: '<span class="fab-icon">+</span>' },
    })
    const button = wrapper.get('button.ui-fab')

    expect(button.attributes('aria-label')).toBe('ایجاد پیشنهاد')
    expect(button.classes()).toContain('ui-fab--primary')
    expect(button.classes()).toContain('ui-fab--md')
    expect(button.find('.fab-icon').exists()).toBe(true)
    expect(wrapper.find('.ui-fab__label').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the extended label only in the extended size', () => {
    const extended = mount(AppFab, {
      props: { size: 'extended', label: 'پیشنهاد جدید', extendedLabel: 'پیشنهاد جدید' },
      slots: { default: '<span>+</span>' },
    })
    expect(extended.get('button').classes()).toContain('ui-fab--extended')
    expect(extended.get('.ui-fab__label').text()).toBe('پیشنهاد جدید')
    extended.unmount()

    const compact = mount(AppFab, {
      props: { size: 'sm', label: 'بستن', extendedLabel: 'بستن' },
      slots: { default: '<span>×</span>' },
    })
    expect(compact.get('button').classes()).toContain('ui-fab--sm')
    expect(compact.find('.ui-fab__label').exists()).toBe(false)
    compact.unmount()
  })

  it('supports surface and secondary variants and disables cleanly', async () => {
    const surface = mount(AppFab, { props: { variant: 'surface', label: 'جستجو' } })
    expect(surface.get('button').classes()).toContain('ui-fab--surface')
    surface.unmount()

    const secondary = mount(AppFab, {
      props: { variant: 'secondary', label: 'فیلترها', disabled: true },
    })
    const button = secondary.get('button')
    expect(button.classes()).toContain('ui-fab--secondary')
    expect(button.classes()).toContain('is-disabled')
    expect(button.attributes('disabled')).toBeDefined()
    await button.trigger('click')
    expect(secondary.emitted('click')).toBeUndefined()
    secondary.unmount()
  })

  it('keeps the M3 FAB sizes, radius, elevation and state layer', () => {
    expect(fabSource).toMatch(/inline-size:\s*56px/)
    expect(fabSource).toMatch(/block-size:\s*56px/)
    expect(fabSource).toMatch(/inline-size:\s*40px/)
    expect(fabSource).toMatch(/min-inline-size:\s*48px/)
    expect(fabSource).toContain('var(--md-sys-shape-corner-large)')
    expect(fabSource).toContain('var(--md-sys-elevation-level3)')
    expect(fabSource).toContain('var(--md-sys-state-hover-opacity)')
    expect(fabSource).toContain('@media (prefers-reduced-motion: reduce)')
  })
})
