import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import AppSwitch from './AppSwitch.vue'

const switchSource = readFileSync(
  resolve(process.cwd(), 'src/components/ui/AppSwitch.vue'),
  'utf8',
)

describe('AppSwitch.vue', () => {
  it('exposes an accessible M3 switch and toggles on click', async () => {
    const wrapper = mount(AppSwitch, { props: { label: 'اعلان مرورگر' } })
    const control = wrapper.get('button[role="switch"]')

    expect(control.attributes('aria-checked')).toBe('false')
    expect(control.attributes('aria-label')).toBe('اعلان مرورگر')
    expect(wrapper.find('.ui-switch__check').exists()).toBe(false)

    await control.trigger('click')
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([true])
    wrapper.unmount()
  })

  it('renders the checked track, thumb and check icon', () => {
    const wrapper = mount(AppSwitch, {
      props: { modelValue: true, label: 'حالت تاریک', description: 'همیشه تاریک' },
    })
    const control = wrapper.get('button[role="switch"]')

    expect(control.attributes('aria-checked')).toBe('true')
    expect(control.classes()).toContain('is-checked')
    expect(wrapper.find('.ui-switch__check').exists()).toBe(true)
    expect(wrapper.get('.ui-switch__description').text()).toBe('همیشه تاریک')
    expect(control.attributes('aria-describedby')).toBe(
      wrapper.get('.ui-switch__description').attributes('id'),
    )
    wrapper.unmount()
  })

  it('toggles with Space and Enter but ignores other keys', async () => {
    const wrapper = mount(AppSwitch)
    const control = wrapper.get('button[role="switch"]')

    await control.trigger('keydown', { key: ' ' })
    await control.trigger('keydown', { key: 'Enter' })
    await control.trigger('keydown', { key: 'a' })

    expect(wrapper.emitted('update:modelValue')).toHaveLength(2)
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([true])
    wrapper.unmount()
  })

  it('never emits while disabled', async () => {
    const wrapper = mount(AppSwitch, { props: { disabled: true, label: 'غیرفعال' } })
    const control = wrapper.get('button[role="switch"]')

    expect(control.attributes('disabled')).toBeDefined()
    await control.trigger('click')
    await control.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.get('.ui-switch-field').classes()).toContain('is-disabled')
    wrapper.unmount()
  })

  it('keeps the 48px touch target, 52x32 track and animated 16px to 24px thumb', () => {
    expect(switchSource).toMatch(/min-inline-size:\s*48px/)
    expect(switchSource).toMatch(/min-block-size:\s*48px/)
    expect(switchSource).toMatch(/inline-size:\s*52px/)
    expect(switchSource).toMatch(/block-size:\s*32px/)
    expect(switchSource).toMatch(/inline-size:\s*16px/)
    expect(switchSource).toMatch(/inline-size:\s*24px/)
    expect(switchSource).toContain('var(--md-sys-color-primary)')
    expect(switchSource).toContain('@media (prefers-reduced-motion: reduce)')
  })
})
