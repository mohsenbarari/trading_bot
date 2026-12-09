import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import AppSegmentedButton from './AppSegmentedButton.vue'

const segmentedSource = readFileSync(
  resolve(process.cwd(), 'src/components/ui/AppSegmentedButton.vue'),
  'utf8',
)

const baseOptions = [
  { key: 'all', label: 'همه' },
  { key: 'buy', label: 'خرید' },
  { key: 'sell', label: 'فروش' },
]

afterEach(() => {
  document.documentElement.removeAttribute('dir')
})

describe('AppSegmentedButton.vue', () => {
  it('renders a single-select M3 segmented group with an active checkmark', () => {
    const wrapper = mount(AppSegmentedButton, {
      props: { modelValue: 'buy', options: baseOptions, label: 'نوع معامله' },
    })

    const group = wrapper.get('[role="radiogroup"]')
    expect(group.attributes('aria-label')).toBe('نوع معامله')
    const options = wrapper.findAll('[role="radio"]')
    expect(options).toHaveLength(3)
    expect(options[0]?.attributes('aria-checked')).toBe('false')
    expect(options[1]?.attributes('aria-checked')).toBe('true')
    expect(options[1]?.classes()).toContain('is-active')
    expect(options[1]?.attributes('tabindex')).toBe('0')
    expect(options[0]?.attributes('tabindex')).toBe('-1')
    expect(options[1]?.find('.ui-segmented-button__check').exists()).toBe(true)
    expect(options[0]?.find('.ui-segmented-button__check').exists()).toBe(false)
    wrapper.unmount()
  })

  it('emits the selected key and ignores disabled segments', async () => {
    const wrapper = mount(AppSegmentedButton, {
      props: {
        modelValue: 'all',
        options: [baseOptions[0]!, { ...baseOptions[1]!, disabled: true }, baseOptions[2]!],
        label: 'فیلتر',
      },
    })

    await wrapper.findAll('[role="radio"]')[1]!.trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()

    await wrapper.findAll('[role="radio"]')[2]!.trigger('click')
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['sell'])
    wrapper.unmount()
  })

  it('moves selection with LTR arrow keys and skips disabled segments', async () => {
    const wrapper = mount(AppSegmentedButton, {
      attachTo: document.body,
      props: {
        modelValue: 'all',
        options: [baseOptions[0]!, { ...baseOptions[1]!, disabled: true }, baseOptions[2]!],
        label: 'مرتب‌سازی',
      },
    })

    const options = wrapper.findAll('[role="radio"]')
    await options[0]!.trigger('keydown', { key: 'ArrowRight' })
    await nextTick()
    await nextTick()

    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['sell'])
    expect(document.activeElement).toBe(options[2]!.element)

    await options[2]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.[1]).toEqual(['all'])
    wrapper.unmount()
  })

  it('mirrors ArrowRight and ArrowLeft in RTL', async () => {
    document.documentElement.setAttribute('dir', 'rtl')
    const wrapper = mount(AppSegmentedButton, {
      attachTo: document.body,
      props: { modelValue: 'all', options: baseOptions, label: 'جهت' },
    })

    const options = wrapper.findAll('[role="radio"]')
    await options[0]!.trigger('keydown', { key: 'ArrowRight' })
    await nextTick()
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['sell'])

    await options[2]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.[1]).toEqual(['all'])
    wrapper.unmount()
  })

  it('keeps the 48px pill outline and secondary-container active fill', () => {
    expect(segmentedSource).toMatch(/min-height:\s*48px/)
    expect(segmentedSource).toMatch(/border:\s*1px solid var\(--md-sys-color-outline\)/)
    expect(segmentedSource).toContain('var(--md-sys-color-secondary-container)')
    expect(segmentedSource).toContain('var(--md-sys-color-on-secondary-container)')
    expect(segmentedSource).toContain('@media (prefers-reduced-motion: reduce)')
  })
})
