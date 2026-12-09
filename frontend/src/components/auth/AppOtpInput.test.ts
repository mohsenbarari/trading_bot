import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import AppOtpInput from './AppOtpInput.vue'

function mountOtpInput(props: Record<string, unknown> = {}, attachTo?: HTMLElement) {
  return mount(AppOtpInput, {
    props: { modelValue: '', ...props },
    ...(attachTo ? { attachTo } : {}),
  })
}

function lastEmitted(wrapper: ReturnType<typeof mountOtpInput>) {
  const events = wrapper.emitted('update:modelValue') ?? []
  return events.at(-1)?.[0]
}

describe('AppOtpInput', () => {
  it('renders exactly five tonal cells backed by one native input', () => {
    const wrapper = mountOtpInput()

    expect(wrapper.findAll('.ui-otp-cell')).toHaveLength(5)
    expect(wrapper.findAll('input')).toHaveLength(1)

    const input = wrapper.get('input')
    expect(input.attributes('type')).toBe('text')
    expect(input.attributes('inputmode')).toBe('numeric')
    expect(input.attributes('pattern')).toBe('[0-9]*')
    expect(input.attributes('autocomplete')).toBe('one-time-code')
    expect(input.attributes('maxlength')).toBe('5')
    expect(input.attributes('dir')).toBe('ltr')

    wrapper.unmount()
  })

  it('forwards element attributes and classes onto the native input', () => {
    const wrapper = mountOtpInput({
      id: 'otp-code',
      'aria-describedby': 'otp-code-error',
      class: 'ui-v2-auth-login-input--code',
      enterkeyhint: 'done',
    })

    const input = wrapper.get('input')
    expect(input.attributes('id')).toBe('otp-code')
    expect(input.attributes('aria-describedby')).toBe('otp-code-error')
    expect(input.attributes('enterkeyhint')).toBe('done')
    expect(input.classes()).toContain('ui-v2-auth-login-input--code')

    wrapper.unmount()
  })

  it('renders the stored digits in the cell grid', () => {
    const wrapper = mountOtpInput({ modelValue: '12345' })
    const cellText = wrapper.findAll('.ui-otp-cell').map((cell) => cell.text())

    expect(cellText).toEqual(['1', '2', '3', '4', '5'])
    expect(wrapper.findAll('.ui-otp-cell.is-filled')).toHaveLength(5)

    wrapper.unmount()
  })

  it('normalizes Persian digits typed into the native input', async () => {
    const wrapper = mountOtpInput()

    await wrapper.get('input').setValue('۱۲۳۴۵')

    expect(lastEmitted(wrapper)).toBe('12345')
    wrapper.unmount()
  })

  it('normalizes Arabic-Indic digits typed into the native input', async () => {
    const wrapper = mountOtpInput()

    await wrapper.get('input').setValue('١٢٣٤٥')

    expect(lastEmitted(wrapper)).toBe('12345')
    wrapper.unmount()
  })

  it('strips non-digit characters and respects the configured length', async () => {
    const wrapper = mountOtpInput()

    await wrapper.get('input').setValue('1a۲b۳c4۵67')

    expect(lastEmitted(wrapper)).toBe('12345')
    wrapper.unmount()
  })

  it('does not emit when the sanitized value is unchanged', async () => {
    const wrapper = mountOtpInput({ modelValue: '12345' })

    await wrapper.get('input').setValue('12345')

    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('marks the grid and input invalid when the error state is active', () => {
    const wrapper = mountOtpInput({ invalid: true })

    expect(wrapper.get('.ui-otp-grid').classes()).toContain('is-invalid')
    expect(wrapper.findAll('.ui-otp-cell.is-invalid')).toHaveLength(5)
    expect(wrapper.get('input').attributes('aria-invalid')).toBe('true')

    wrapper.unmount()
  })

  it('disables the native input and dims the cells', () => {
    const wrapper = mountOtpInput({ disabled: true })

    expect(wrapper.get('input').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.ui-otp-grid').classes()).toContain('is-disabled')

    wrapper.unmount()
  })

  it('exposes focus() and highlights the next empty cell while focused', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountOtpInput({ modelValue: '123' }, host)

    ;(wrapper.vm as unknown as { focus: (options?: FocusOptions) => void }).focus()
    await wrapper.vm.$nextTick()

    expect(document.activeElement).toBe(wrapper.get('input').element)
    expect(wrapper.get('.ui-otp-cell.is-active').text()).toBe('')

    wrapper.unmount()
    host.remove()
  })
})
