import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import BrokerSubdomainField from './BrokerSubdomainField.vue'
import type { SubdomainCheckResult } from '../../services/brokerStorefrontApi'

const checkMock = vi.hoisted(() => vi.fn())
const LOCK_MESSAGE =
  'به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود.'

const lockMessageMock = vi.hoisted(() => ({
  value:
    'به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود.',
}))

vi.mock('../../services/brokerStorefrontApi', () => ({
  SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE: lockMessageMock.value,
  checkSubdomainAvailability: checkMock,
}))

function result(overrides: Partial<SubdomainCheckResult> = {}): SubdomainCheckResult {
  return {
    normalized: 'my-shop',
    full_url: 'https://my-shop.talahub.net',
    valid: true,
    available: true,
    reason_code: null,
    message: null,
    ...overrides,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

async function mountField(props: Record<string, unknown> = {}) {
  const wrapper = mount(BrokerSubdomainField, {
    props: {
      modelValue: '',
      'onUpdate:modelValue': (value: string) => {
        void wrapper.setProps({ modelValue: value })
      },
      ...props,
    },
  })
  await nextTick()
  return wrapper
}

describe('BrokerSubdomainField.vue', () => {
  beforeEach(() => {
    checkMock.mockReset()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders the live full-URL preview with a placeholder', async () => {
    const wrapper = await mountField({ baseDomain: 'talahub.net' })
    expect(wrapper.get('[data-testid="subdomain-preview"]').text()).toContain(
      'https://your-name.talahub.net',
    )

    await wrapper.get('input').setValue('Gold-Shop')
    await nextTick()

    expect(wrapper.get('[data-testid="subdomain-preview"]').text()).toContain(
      'https://gold-shop.talahub.net',
    )
  })

  it('debounces the availability check for 300ms', async () => {
    checkMock.mockResolvedValue(result({ normalized: 'gold-shop' }))
    const wrapper = await mountField()

    await wrapper.get('input').setValue('gold-shop')
    vi.advanceTimersByTime(299)
    expect(checkMock).not.toHaveBeenCalled()

    vi.advanceTimersByTime(1)
    expect(checkMock).toHaveBeenCalledTimes(1)
    expect(checkMock).toHaveBeenCalledWith('gold-shop', expect.anything())

    await flushPromises()
    expect(wrapper.text()).toContain('قابل ثبت')
  })

  it('aborts the previous request and ignores its stale out-of-order response', async () => {
    const first = deferred<SubdomainCheckResult>()
    const second = deferred<SubdomainCheckResult>()
    checkMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)

    const wrapper = await mountField()

    await wrapper.get('input').setValue('sh')
    vi.advanceTimersByTime(300)
    expect(checkMock).toHaveBeenCalledTimes(1)
    const firstSignal = checkMock.mock.calls[0]![1] as AbortSignal

    await wrapper.get('input').setValue('shop')
    expect(firstSignal.aborted).toBe(true)

    first.resolve(result({ normalized: 'sh', available: true, valid: true }))
    await flushPromises()
    expect(wrapper.text()).not.toContain('قابل ثبت')
    expect(wrapper.text()).toContain('در حال بررسی...')

    vi.advanceTimersByTime(300)
    expect(checkMock).toHaveBeenCalledTimes(2)
    expect(checkMock.mock.calls[1]![0]).toBe('shop')

    second.resolve(
      result({
        normalized: 'shop',
        available: false,
        valid: true,
        message: 'این ساب‌دامنه قبلاً ثبت شده است.',
      }),
    )
    await flushPromises()

    expect(wrapper.text()).toContain('غیرقابل ثبت')
    expect(wrapper.text()).toContain('این ساب‌دامنه قبلاً ثبت شده است.')
  })

  it('shows invalid feedback when the server rejects the slug', async () => {
    checkMock.mockResolvedValue(
      result({
        normalized: 'a',
        valid: false,
        available: false,
        reason_code: 'too_short',
        message: 'ساب‌دامنه باید حداقل ۳ کاراکتر باشد.',
      }),
    )
    const wrapper = await mountField()

    await wrapper.get('input').setValue('a')
    vi.advanceTimersByTime(300)
    await flushPromises()

    const status = wrapper.get('[data-testid="subdomain-status"]')
    expect(status.text()).toContain('غیرقابل ثبت')
    expect(status.text()).toContain('ساب‌دامنه باید حداقل ۳ کاراکتر باشد.')
    expect(status.get('.ui-status-badge').classes()).toContain('ui-status-badge--danger')
  })

  it('skips the network entirely when the current edit subdomain is unchanged', async () => {
    const wrapper = await mountField({
      modelValue: 'existing-shop',
      currentSubdomain: 'existing-shop',
    })
    vi.advanceTimersByTime(500)
    await flushPromises()

    expect(checkMock).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="subdomain-status"]').text()).toContain('قابل ثبت')
    expect(wrapper.text()).toContain('ساب‌دامنه فعلی شما')
  })

  it('locks the input and shows the exact lock warning without network calls', async () => {
    const wrapper = await mountField({
      modelValue: 'existing-shop',
      currentSubdomain: 'existing-shop',
      locked: true,
    })
    vi.advanceTimersByTime(500)
    await flushPromises()

    expect(wrapper.get('input').attributes('disabled')).toBeDefined()
    const lockNotice = wrapper.get('[data-testid="subdomain-lock-notice"]')
    expect(lockNotice.attributes('role')).toBe('status')
    expect(lockNotice.text()).toContain(LOCK_MESSAGE)
    expect(checkMock).not.toHaveBeenCalled()
  })

  it('emits availability state for consumers', async () => {
    checkMock.mockResolvedValue(result({ normalized: 'gold' }))
    const wrapper = await mountField()

    await wrapper.get('input').setValue('gold')
    vi.advanceTimersByTime(300)
    await flushPromises()

    const events = wrapper.emitted('availability-change') ?? []
    const last = events.at(-1)![0] as {
      valid: boolean
      available: boolean
      checking: boolean
      normalized: string
    }
    expect(last).toMatchObject({
      valid: true,
      available: true,
      checking: false,
      normalized: 'gold',
    })
  })

  it('hides status badge when input is empty and enforces maxlength 32', async () => {
    const wrapper = await mountField({ modelValue: '' })
    expect(wrapper.get('[data-testid="subdomain-input"]').attributes('maxlength')).toBe('32')
    expect(wrapper.find('[data-testid="subdomain-status"]').exists()).toBe(false)
  })
})

