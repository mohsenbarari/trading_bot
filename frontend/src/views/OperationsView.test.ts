import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OperationsView from './OperationsView.vue'

const operationsViewMocks = vi.hoisted(() => ({
  routerPushMock: vi.fn(),
  routerBackMock: vi.fn(),
  currentUserSummary: {
    value: null as null | Record<string, unknown>,
  },
  loadCurrentUserSummaryMock: vi.fn(),
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: operationsViewMocks.routerPushMock,
    back: operationsViewMocks.routerBackMock,
  }),
}))

vi.mock('../utils/currentUser', () => ({
  currentUserSummary: operationsViewMocks.currentUserSummary,
  loadCurrentUserSummary: operationsViewMocks.loadCurrentUserSummaryMock,
  isAuthoritativeCurrentUserSummary: (value: Record<string, unknown> | null | undefined) =>
    Boolean(
      value &&
        typeof value.role === 'string' &&
        value.role.trim() &&
        (value.account_status === 'active' || value.account_status === 'inactive') &&
        typeof value.is_accountant === 'boolean' &&
        typeof value.is_customer === 'boolean',
    ),
  // Mirrors utils/currentUser.canAccessBrokerStorefront so the view test
  // exercises real eligibility (role allow-list + capability toggle).
  canAccessBrokerStorefront: (value: Record<string, unknown> | null | undefined) => {
    if (!value || typeof value.role !== 'string' || !value.role.trim()) return false
    if (value.account_status !== 'active' && value.account_status !== 'inactive') return false
    if (typeof value.is_accountant !== 'boolean' || typeof value.is_customer !== 'boolean') return false
    if (value.account_status === 'inactive') return false
    if (value.is_customer === true || value.is_accountant === true) return false
    if (value.can_use_storefront === false) return false
    return new Set(['عادی', 'پلیس', 'مدیر میانی', 'مدیر ارشد']).has(value.role.trim())
  },
}))

const operationsViewSource = readFileSync(
  resolve(process.cwd(), 'src/views/OperationsView.vue'),
  'utf8',
)

async function mountView() {
  const wrapper = mount(OperationsView)
  await flushPromises()
  return wrapper
}

function findAction(wrapper: ReturnType<typeof mount>, label: string) {
  return wrapper.findAll('.operations-action-tile').find((action) => action.text().includes(label))
}

function actionTitles(wrapper: ReturnType<typeof mount>) {
  return wrapper
    .findAll('.operations-action-tile')
    .map((action) => action.get('.ui-list-item__copy strong').text())
}

function setIdentity(identity: Record<string, unknown>) {
  operationsViewMocks.currentUserSummary.value = identity
}

describe('OperationsView.vue', () => {
  beforeEach(() => {
    operationsViewMocks.routerPushMock.mockReset()
    operationsViewMocks.routerBackMock.mockReset()
    operationsViewMocks.loadCurrentUserSummaryMock.mockReset()
    operationsViewMocks.currentUserSummary.value = null
    operationsViewMocks.loadCurrentUserSummaryMock.mockImplementation(async () => ({
      state: operationsViewMocks.currentUserSummary.value ? 'ready' : 'error',
      source: 'network',
      user: operationsViewMocks.currentUserSummary.value,
      error: operationsViewMocks.currentUserSummary.value
        ? null
        : new Error('identity unavailable'),
    }))
  })

  it('renders the unified M3 hub chrome with the exact super-admin destinations', async () => {
    setIdentity({
      id: 1,
      role: 'مدیر ارشد',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(operationsViewMocks.loadCurrentUserSummaryMock).toHaveBeenCalledWith({ force: true })
    expect(wrapper.find('.ui-page').exists()).toBe(true)
    expect(wrapper.find('.ui-top-bar').exists()).toBe(true)
    expect(wrapper.get('.ui-top-bar__title').text()).toBe('عملیات')
    expect(wrapper.get('.ui-top-bar').classes()).toContain('ui-top-bar--static')
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(2)
    expect(wrapper.findAll('.ui-list-item').length).toBeGreaterThanOrEqual(8)
    expect(wrapper.find('.ds-workspace').exists()).toBe(false)
    expect(actionTitles(wrapper)).toEqual([
      'مشتریان',
      'حسابداران',
      'وب‌اپ شخصی من',
      'ارسال دعوت‌نامه',
      'ساخت کانال',
      'مدیریت کاربران',
      'مدیریت کالاها',
      'پیام‌های مدیریت',
      'تنظیمات سیستم',
    ])
    expect(wrapper.text()).toContain('روابط کاری')
    expect(wrapper.text()).toContain('مدیریت')
    expect(wrapper.text()).not.toMatch(/مسیر فعال|ابزار فعال|وضعیت دسترسی|بر اساس دسترسی/)
    expect(wrapper.find('.operations-header-action').exists()).toBe(false)

    await findAction(wrapper, 'مشتریان')!.trigger('click')
    await findAction(wrapper, 'ساخت کانال')!.trigger('click')
    await findAction(wrapper, 'تنظیمات سیستم')!.trigger('click')

    expect(operationsViewMocks.routerPushMock).toHaveBeenNthCalledWith(1, {
      name: 'operations-customers',
    })
    expect(operationsViewMocks.routerPushMock).toHaveBeenNthCalledWith(2, {
      name: 'admin-channels',
    })
    expect(operationsViewMocks.routerPushMock).toHaveBeenNthCalledWith(3, {
      name: 'admin-system',
    })
  })

  it('renders the truthful relation and storefront destinations for a normal owner', async () => {
    setIdentity({
      id: 2,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual(['مشتریان', 'حسابداران', 'وب‌اپ شخصی من'])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(1)
    expect(wrapper.text()).not.toMatch(/مدیریت کاربران|دسترسی مدیریتی|مسیر فعال|ابزار فعال/)
  })

  it('shows the bounded middle-manager destination set without super-admin tools', async () => {
    setIdentity({
      id: 22,
      role: 'مدیر میانی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual([
      'مشتریان',
      'حسابداران',
      'وب‌اپ شخصی من',
      'ارسال دعوت‌نامه',
      'مدیریت کاربران',
    ])
    expect(wrapper.text()).not.toMatch(/ساخت کانال|مدیریت کالاها|پیام‌های مدیریت|تنظیمات سیستم/)
  })

  it('drops owner relations for an inactive normal owner and keeps the Account continuation', async () => {
    setIdentity({
      id: 23,
      role: 'عادی',
      account_status: 'inactive',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual([])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(0)
    expect(wrapper.get('.operations-empty-state').text()).toContain('اقدام فعالی در این بخش ندارید')
    expect(wrapper.text()).not.toMatch(/مشتریان|حسابداران|ارسال دعوت‌نامه|مدیریت کاربران/)

    await wrapper.get('.operations-empty-state .ui-button').trigger('click')
    expect(operationsViewMocks.routerPushMock).toHaveBeenCalledWith({ name: 'account' })
  })

  it('keeps every super-admin tool for an inactive admin while hiding owner relations', async () => {
    setIdentity({
      id: 24,
      role: 'مدیر ارشد',
      account_status: 'inactive',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual([
      'ارسال دعوت‌نامه',
      'ساخت کانال',
      'مدیریت کاربران',
      'مدیریت کالاها',
      'پیام‌های مدیریت',
      'تنظیمات سیستم',
    ])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(1)
    expect(wrapper.text()).not.toMatch(/مشتریان|حسابداران/)
    expect(wrapper.find('.operations-empty-state').exists()).toBe(false)
  })

  it('gives customer accounts one real continuation without owner or admin tiles', async () => {
    setIdentity({
      id: 3,
      role: 'عادی',
      account_status: 'active',
      is_customer: true,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual([])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(0)
    expect(wrapper.get('.operations-empty-state').text()).toContain('اقدام فعالی در این بخش ندارید')
    expect(wrapper.get('.operations-empty-state').attributes('role')).toBe('status')
    expect(wrapper.text()).not.toMatch(/مشتریان|حسابداران|ارسال دعوت‌نامه|مدیریت کاربران/)

    await wrapper.get('.operations-empty-state .ui-button').trigger('click')
    expect(operationsViewMocks.routerPushMock).toHaveBeenCalledWith({ name: 'account' })
  })

  it('does not misclassify accountants as owners and keeps the same Account continuation', async () => {
    setIdentity({
      id: 4,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: true,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual([])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(0)
    expect(wrapper.get('.operations-empty-state').text()).toContain('رفتن به حساب')
    expect(wrapper.text()).not.toMatch(/مشتریان|حسابداران|دسترسی|مجوز/)
  })

  it('marks authoritative cached actions as stale while the initial refresh is pending', async () => {
    let resolveRefresh: ((value: Record<string, unknown>) => void) | null = null
    setIdentity({
      id: 11,
      role: 'مدیر ارشد',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })
    operationsViewMocks.loadCurrentUserSummaryMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveRefresh = resolve
        }),
    )

    const wrapper = await mountView()

    expect(wrapper.get('.operations-identity-stale').text()).toContain('اقدام‌های ذخیره‌شده قبلی')
    expect(findAction(wrapper, 'تنظیمات سیستم')?.exists()).toBe(true)

    if (!resolveRefresh) throw new Error('Expected identity refresh resolver')
    ;(resolveRefresh as (value: Record<string, unknown>) => void)({
      state: 'ready',
      source: 'network',
      user: operationsViewMocks.currentUserSummary.value,
      error: null,
    })
    await flushPromises()

    expect(wrapper.find('.operations-identity-stale').exists()).toBe(false)
  })

  it('shows no invented actions before identity authority and offers a real retry', async () => {
    operationsViewMocks.loadCurrentUserSummaryMock
      .mockResolvedValueOnce({
        state: 'error',
        source: 'network',
        user: null,
        error: new Error('offline'),
      })
      .mockImplementationOnce(async () => {
        setIdentity({
          id: 7,
          role: 'عادی',
          account_status: 'active',
          is_customer: false,
          is_accountant: false,
        })
        return {
          state: 'ready',
          source: 'network',
          user: operationsViewMocks.currentUserSummary.value,
          error: null,
        }
      })

    const wrapper = await mountView()

    expect(wrapper.find('.operations-identity-error').exists()).toBe(true)
    expect(wrapper.findAll('.operations-action-tile')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('مسیر فعال')

    await wrapper.get('.operations-identity-retry').trigger('click')
    await flushPromises()
    wrapper.vm.$forceUpdate()
    await flushPromises()

    expect(operationsViewMocks.loadCurrentUserSummaryMock).toHaveBeenCalledTimes(2)
  })

  it('renders no actions for a role-only cached identity until authority is complete', async () => {
    setIdentity({
      id: 71,
      role: 'مدیر ارشد',
    })
    operationsViewMocks.loadCurrentUserSummaryMock.mockResolvedValueOnce({
      state: 'ready',
      source: 'cache',
      user: operationsViewMocks.currentUserSummary.value,
      error: null,
    })

    const wrapper = await mountView()

    expect(wrapper.find('.operations-identity-error').exists()).toBe(true)
    expect(actionTitles(wrapper)).toEqual([])
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(0)
    expect(wrapper.text()).not.toMatch(/مشتریان|حسابداران|تنظیمات سیستم/)
  })

  it('retains cached access with an explicit stale marker when refresh fails', async () => {
    setIdentity({
      id: 8,
      role: 'مدیر ارشد',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })
    operationsViewMocks.loadCurrentUserSummaryMock.mockResolvedValueOnce({
      state: 'stale',
      source: 'cache',
      user: operationsViewMocks.currentUserSummary.value,
      error: new Error('refresh failed'),
    })

    const wrapper = await mountView()

    expect(wrapper.get('.operations-identity-stale').text()).toContain('اقدام‌های ذخیره‌شده قبلی')
    expect(findAction(wrapper, 'تنظیمات سیستم')?.exists()).toBe(true)
  })

  it('keeps relation tiles and hides the storefront tile when the capability is disabled', async () => {
    setIdentity({
      id: 25,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
      can_use_storefront: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual(['مشتریان', 'حسابداران'])
    expect(wrapper.text()).not.toContain('وب‌اپ شخصی من')
    expect(wrapper.findAll('.ui-inset-group')).toHaveLength(1)
  })

  it('keeps relation tiles and hides the storefront tile for a disallowed role', async () => {
    setIdentity({
      id: 26,
      role: 'تماشا',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })

    const wrapper = await mountView()

    expect(actionTitles(wrapper)).toEqual(['مشتریان', 'حسابداران'])
    expect(wrapper.text()).not.toContain('وب‌اپ شخصی من')
    expect(findAction(wrapper, 'مشتریان')?.exists()).toBe(true)
    expect(findAction(wrapper, 'حسابداران')?.exists()).toBe(true)
  })

  it('opens the broker storefront console from the owner group', async () => {
    setIdentity({
      id: 27,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
      can_use_storefront: true,
    })

    const wrapper = await mountView()

    await findAction(wrapper, 'وب‌اپ شخصی من')!.trigger('click')
    expect(operationsViewMocks.routerPushMock).toHaveBeenCalledWith({ name: 'operations-storefront' })
  })

  it('explains the owner relation destinations while keeping the storefront invite scope', async () => {
    setIdentity({
      id: 28,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
      can_use_storefront: true,
    })

    const wrapper = await mountView()

    expect(wrapper.text()).toContain('مشتریان و کارمزدهای بازار اصلی')
    expect(wrapper.text()).toContain('گزارش‌گیری و دسترسی حسابداری')
    expect(wrapper.text()).toContain('مدیریت ساب‌دامنه، دعوت مشتریان اختصاصی و سفارش‌ها')
  })

  it('hides the storefront description when the capability is disabled or the role is disallowed', async () => {
    setIdentity({
      id: 29,
      role: 'عادی',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
      can_use_storefront: false,
    })
    let wrapper = await mountView()

    expect(wrapper.text()).toContain('مشتریان و کارمزدهای بازار اصلی')
    expect(wrapper.text()).toContain('گزارش‌گیری و دسترسی حسابداری')
    expect(wrapper.text()).not.toContain('وب‌اپ شخصی من')
    expect(wrapper.text()).not.toContain('مدیریت ساب‌دامنه، دعوت مشتریان اختصاصی و سفارش‌ها')
    wrapper.unmount()

    setIdentity({
      id: 30,
      role: 'تماشا',
      account_status: 'active',
      is_customer: false,
      is_accountant: false,
    })
    wrapper = await mountView()

    expect(wrapper.text()).not.toContain('وب‌اپ شخصی من')
    expect(wrapper.text()).not.toContain('مدیریت ساب‌دامنه، دعوت مشتریان اختصاصی و سفارش‌ها')
  })

  it('owns no duplicate bottom navigation clearance', () => {
    expect(operationsViewSource).not.toMatch(/ds-bottom-nav-height/)
    expect(operationsViewSource).not.toMatch(/padding-bottom:\s*calc\(/)
    expect(operationsViewSource).not.toMatch(/ds-workspace/)
    expect(operationsViewSource).toMatch(/AppTopBar/)
    expect(operationsViewSource).toMatch(/AppInsetGroup/)
    expect(operationsViewSource).toMatch(/AppListItem/)
    expect(operationsViewSource).toMatch(/-md-sys-color-primary-container/)
  })
})
