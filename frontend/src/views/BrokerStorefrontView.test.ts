import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import BrokerStorefrontView from './BrokerStorefrontView.vue'
import BrokerStorefrontNav from '../components/broker-storefront/BrokerStorefrontNav.vue'
import { BrokerConsoleApiError } from '../services/brokerStorefrontApi'
import type {
  BrokerChatMessage,
  BrokerChatThread,
  BrokerCustomer,
  BrokerOrder,
  BrokerStorefront,
} from '../services/brokerStorefrontApi'

const mocks = vi.hoisted(() => ({
  eligibility: vi.fn(),
  storefrontGet: vi.fn(),
  storefrontCreate: vi.fn(),
  storefrontUpdate: vi.fn(),
  logoUpload: vi.fn(),
  logoDelete: vi.fn(),
  media: vi.fn(),
  catalog: vi.fn(),
  commoditiesGet: vi.fn(),
  commodityUpsert: vi.fn(),
  commodityDelete: vi.fn(),
  commoditiesSync: vi.fn(),
  customersGet: vi.fn(),
  customerCreate: vi.fn(),
  customerUpdate: vi.fn(),
  customerDelete: vi.fn(),
  ordersGet: vi.fn(),
  approve: vi.fn(),
  reject: vi.fn(),
  threads: vi.fn(),
  messages: vi.fn(),
  send: vi.fn(),
  checkSubdomain: vi.fn(),
  push: vi.fn(),
  replace: vi.fn(),
  back: vi.fn(),
  playSound: vi.fn(),
  unlockAudio: vi.fn(),
  wsListeners: {} as Record<string, (data: unknown) => void>,
}))

vi.mock('../services/brokerStorefrontApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/brokerStorefrontApi')>()
  return {
    ...actual,
    getBrokerEligibility: mocks.eligibility,
    getBrokerStorefront: mocks.storefrontGet,
    createBrokerStorefront: mocks.storefrontCreate,
    updateBrokerStorefront: mocks.storefrontUpdate,
    uploadStorefrontLogo: mocks.logoUpload,
    deleteStorefrontLogo: mocks.logoDelete,
    fetchAuthenticatedMediaBlobUrl: mocks.media,
    getCommodityCatalog: mocks.catalog,
    getStorefrontCommodities: mocks.commoditiesGet,
    upsertStorefrontCommodity: mocks.commodityUpsert,
    deleteStorefrontCommodity: mocks.commodityDelete,
    syncEstimatorStorefrontCommodities: mocks.commoditiesSync,
    getBrokerCustomers: mocks.customersGet,
    createBrokerCustomer: mocks.customerCreate,
    updateBrokerCustomer: mocks.customerUpdate,
    deleteBrokerCustomer: mocks.customerDelete,
    getBrokerOrders: mocks.ordersGet,
    approveBrokerOrder: mocks.approve,
    rejectBrokerOrder: mocks.reject,
    getBrokerChatThreads: mocks.threads,
    getBrokerChatMessages: mocks.messages,
    sendBrokerChatMessage: mocks.send,
    checkSubdomainAvailability: mocks.checkSubdomain,
  }
})

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: mocks.push,
    replace: mocks.replace,
    back: mocks.back,
  }),
}))

vi.mock('../composables/useWebSocket', () => ({
  useWebSocket: () => ({
    on: (event: string, callback: (data: unknown) => void) => {
      mocks.wsListeners[event] = callback
    },
    off: (event: string) => {
      delete mocks.wsListeners[event]
    },
  }),
}))

vi.mock('../utils/audio', () => ({
  playNotificationSound: mocks.playSound,
  unlockAudioContext: mocks.unlockAudio,
}))

enableAutoUnmount(afterEach)

function makeStorefront(overrides: Partial<BrokerStorefront> = {}): BrokerStorefront {
  const isTradingOpen = overrides.is_trading_open ?? true
  const effectiveTradingOpen = overrides.effective_trading_open ?? isTradingOpen
  const defaultCalendar = {
    cash_visible: true,
    cash_cutoff_time: null,
    suggested_tomorrow: {
      weekday: 'چهارشنبه',
      jalali_date: '1405/09/27',
      label: 'فردا — چهارشنبه 1405/09/27',
    },
    suggested_day_after: {
      weekday: 'پنج‌شنبه',
      jalali_date: '1405/09/28',
      label: 'پس‌فردا — پنج‌شنبه 1405/09/28',
    },
    effective_tomorrow: {
      weekday: 'چهارشنبه',
      jalali_date: '1405/09/27',
      label: 'فردا — چهارشنبه 1405/09/27',
    },
    effective_day_after: {
      weekday: 'پنج‌شنبه',
      jalali_date: '1405/09/28',
      label: 'پس‌فردا — پنج‌شنبه 1405/09/28',
    },
    overrides: {
      tomorrow_weekday: null,
      tomorrow_date: null,
      day_after_weekday: null,
      day_after_date: null,
    },
  }
  return {
    id: 1,
    subdomain: 'gold-shop',
    full_url: 'https://gold-shop.talahub.net',
    brand_name: 'طلای من',
    primary_color: '#8C5A00',
    contact_phone: null,
    contact_address: null,
    welcome_note: null,
    is_active: true,
    is_trading_open: isTradingOpen,
    order_approval_mode: 'manual_approval',
    order_timeout_seconds: 120,
    default_commission_rate: 0,
    default_commissions_toman: {},
    trading_schedule_enabled: false,
    trading_days: 'sat,sun,mon,tue,wed,thu',
    trading_open_time: null,
    trading_close_time: null,
    cash_cutoff_time: null,
    tomorrow_weekday_override: null,
    tomorrow_date_override: null,
    day_after_weekday_override: null,
    day_after_date_override: null,
    market_header_message: null,
    entry_notice_message: null,
    effective_trading_open: effectiveTradingOpen,
    trading_status: {
      is_open: effectiveTradingOpen,
      manual_is_open: isTradingOpen,
      schedule_enabled: Boolean(overrides.trading_schedule_enabled),
      trading_days: ['sat', 'sun', 'mon', 'tue', 'wed', 'thu'],
      trading_open_time: overrides.trading_open_time ?? null,
      trading_close_time: overrides.trading_close_time ?? null,
      reason_code: effectiveTradingOpen ? null : 'manual_closed',
      reason_label_fa: effectiveTradingOpen
        ? 'معاملات باز است.'
        : 'معاملات به صورت دستی بسته شده است.',
      ...(overrides.trading_status ?? {}),
    },
    settlement_calendar: {
      ...defaultCalendar,
      ...(overrides.settlement_calendar ?? {}),
    },
    version_id: 1,
    has_logo: false,
    logo_url: null,
    active_customer_count: 0,
    subdomain_locked: false,
    subdomain_lock_message: null,
    ...overrides,
  }
}

function makeOrder(overrides: Partial<BrokerOrder> = {}): BrokerOrder {
  return {
    id: 10,
    order_public_id: 'ORD-10',
    storefront_id: 1,
    broker_customer_id: 1,
    customer_name: 'علی',
    customer_mobile: '09120000000',
    commodity_id: 1,
    commodity_name_snapshot: 'طلای ۱۸ عیار',
    side: 'buy',
    quantity: 1.5,
    base_reference_price_toman: 5000000,
    quoted_price_toman: 5010000,
    commission_rate_snapshot: 0.5,
    commission_amount_toman_snapshot: 0,
    settlement_type: 'cash',
    settlement_label_snapshot: null,
    total_amount_toman: 7515000,
    status: 'pending',
    customer_note: null,
    rejection_reason: null,
    expires_at: new Date(Date.now() + 45000).toISOString(),
    decided_at: null,
    decided_by_user_id: null,
    version_id: 1,
    created_at: new Date().toISOString(),
    ...overrides,
  }
}

function makeCustomer(overrides: Partial<BrokerCustomer> = {}): BrokerCustomer {
  return {
    id: 1,
    storefront_id: 1,
    full_name: 'علی',
    mobile_number: '09120000000',
    normalized_mobile_number: '09120000000',
    commission_rate: null,
    commodity_commissions_toman: {},
    min_trade_quantity: null,
    max_trade_quantity: null,
    max_daily_trades: null,
    is_active: true,
    trading_restricted_until: null,
    notes: null,
    custom_market_header_message: null,
    custom_entry_notice_message: null,
    created_at: new Date().toISOString(),
    ...overrides,
  }
}

function makeCommodityRow(
  overrides: Partial<{
    id: number
    storefront_id: number
    commodity_id: number
    commodity_name: string | null
    display_name: string | null
    display_order: number
    is_enabled: boolean
    pricing_mode: 'auto_market' | 'manual'
    spread_type: 'fixed_toman' | 'percent'
    buy_spread_value: number
    sell_spread_value: number
    manual_buy_price_toman: number | null
    manual_sell_price_toman: number | null
    min_quantity: number | null
    max_quantity: number | null
    default_commission_toman: number
  }> = {},
) {
  return {
    id: 100,
    storefront_id: 1,
    commodity_id: 1,
    commodity_name: 'امام',
    display_name: null,
    display_order: 0,
    is_enabled: true,
    pricing_mode: 'auto_market' as const,
    spread_type: 'fixed_toman' as const,
    buy_spread_value: 0,
    sell_spread_value: 0,
    manual_buy_price_toman: null,
    manual_sell_price_toman: null,
    min_quantity: null,
    max_quantity: null,
    default_commission_toman: 0,
    ...overrides,
  }
}

function makeThread(overrides: Partial<BrokerChatThread> = {}): BrokerChatThread {
  return {
    customer_id: 1,
    customer_name: 'علی',
    mobile_number: '09120000000',
    last_message_text: 'سلام',
    has_receipt: false,
    last_message_at: new Date().toISOString(),
    unread_count: 0,
    ...overrides,
  }
}

function makeMessage(overrides: Partial<BrokerChatMessage> = {}): BrokerChatMessage {
  return {
    id: 1,
    storefront_id: 1,
    broker_customer_id: 1,
    sender_role: 'customer',
    sender_user_id: null,
    related_order_id: null,
    text: 'سلام',
    receipt_file_id: null,
    receipt_mime_type: null,
    receipt_size_bytes: null,
    is_read_by_broker: false,
    is_read_by_customer: true,
    created_at: new Date().toISOString(),
    ...overrides,
  }
}

async function mountView() {
  const wrapper = mount(BrokerStorefrontView, {
    global: { stubs: { teleport: true } },
  })
  await flushPromises()
  return wrapper
}

async function selectTab(wrapper: ReturnType<typeof mount>, label: string) {
  const nav = wrapper.find('[data-testid="storefront-tabs"]')
  expect(nav.exists()).toBe(true)
  let tab = nav.findAll('[role="tab"]').find((node) => node.text().includes(label))
  if (!tab && label.includes('مشتری')) {
    tab = nav.find('[data-testid="storefront-nav-customers"]')
  }
  if (!tab && label.includes('سفارش')) {
    tab = nav.find('[data-testid="storefront-nav-orders"]')
  }
  if (!tab && label.includes('فیش')) {
    tab = nav.find('[data-testid="storefront-nav-chat"]')
  }
  if (!tab && label.includes('برند')) {
    const settingsBtn = wrapper.find('[data-testid="quick-open-settings"]')
    if (settingsBtn.exists()) {
      await settingsBtn.trigger('click')
      await flushPromises()
      return
    }
  }
  expect(tab, `tab ${label}`).toBeTruthy()
  await tab!.trigger('click')
  await flushPromises()
}


describe('BrokerStorefrontView.vue', () => {
  beforeEach(() => {
    vi.useRealTimers()
    for (const [key, value] of Object.entries(mocks)) {
      if (key === 'wsListeners') continue
      ;(value as ReturnType<typeof vi.fn>).mockReset()
    }
    mocks.wsListeners = {}

    mocks.eligibility.mockResolvedValue({
      eligible: true,
      reason_code: null,
      has_storefront: true,
      base_domain: 'talahub.net',
      subdomain_lock_message: null,
    })
    mocks.storefrontGet.mockResolvedValue(makeStorefront())
    mocks.ordersGet.mockResolvedValue([])
    mocks.threads.mockResolvedValue([])
    mocks.catalog.mockResolvedValue([])
    mocks.commoditiesGet.mockResolvedValue([])
    mocks.commoditiesSync.mockResolvedValue([])
    mocks.customersGet.mockResolvedValue([])
    mocks.media.mockResolvedValue('blob:media')

    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(() => 'blob:media'),
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    })
  })

  it('renders the ineligible notice without requesting a storefront', async () => {
    mocks.eligibility.mockResolvedValue({
      eligible: false,
      reason_code: 'role_not_allowed',
      has_storefront: false,
      base_domain: 'talahub.net',
      subdomain_lock_message: null,
    })

    const wrapper = await mountView()

    expect(mocks.storefrontGet).not.toHaveBeenCalled()
    const notice = wrapper.get('[data-testid="storefront-ineligible"]')
    expect(notice.text()).toContain('دسترسی وب‌اپ اختصاصی برای این حساب فعال نیست.')

    await notice.get('button').trigger('click')
    expect(mocks.push).toHaveBeenCalledWith({ name: 'operations' })
  })

  it('creates the storefront from onboarding and opens the console', async () => {
    vi.useFakeTimers()
    mocks.eligibility.mockResolvedValue({
      eligible: true,
      reason_code: null,
      has_storefront: false,
      base_domain: 'talahub.net',
      subdomain_lock_message: null,
    })
    mocks.storefrontGet.mockResolvedValue(null)
    mocks.checkSubdomain.mockResolvedValue({
      normalized: 'gold-shop',
      full_url: 'https://gold-shop.talahub.net',
      valid: true,
      available: true,
      reason_code: null,
      message: null,
    })
    mocks.storefrontCreate.mockResolvedValue(makeStorefront({ brand_name: 'طلای من' }))

    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="storefront-onboarding"]').exists()).toBe(true)

    await wrapper.get('[data-testid="brand-name"]').setValue('طلای من')
    await wrapper.get('[data-testid="subdomain-input"]').setValue('gold-shop')
    vi.advanceTimersByTime(300)
    await flushPromises()

    expect(mocks.checkSubdomain).toHaveBeenCalledWith('gold-shop', expect.anything())

    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.storefrontCreate).toHaveBeenCalledWith(
      expect.objectContaining({ subdomain: 'gold-shop', brand_name: 'طلای من' }),
    )
    expect(wrapper.find('[data-testid="storefront-summary"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="storefront-summary"]').text()).toContain('طلای من')
  })

  it('toggles trading state and rolls back on failure', async () => {
    mocks.storefrontUpdate.mockResolvedValue(makeStorefront({ is_trading_open: false }))
    const wrapper = await mountView()

    const summary = wrapper.get('[data-testid="trading-open-summary"]')
    await summary.get('button').trigger('click')
    await flushPromises()

    expect(mocks.storefrontUpdate).toHaveBeenCalledWith({ is_trading_open: false })

    mocks.storefrontUpdate.mockRejectedValueOnce(new Error('تغییر ممکن نشد.'))
    await summary.get('button').trigger('click')
    await flushPromises()

    expect(mocks.storefrontUpdate).toHaveBeenLastCalledWith({ is_trading_open: true })
    expect(summary.get('button').attributes('aria-checked')).toBe('false')
    expect(wrapper.text()).toContain('تغییر ممکن نشد.')
  })


  it('locks the subdomain live after adding a customer and unlocks after deleting the last one', async () => {
    const LOCK_MESSAGE =
      'به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود.'
    mocks.customersGet.mockResolvedValue([makeCustomer()])
    mocks.customerCreate.mockResolvedValue(makeCustomer({ id: 2, full_name: 'رضا', normalized_mobile_number: '09121111111' }))
    mocks.customerDelete.mockResolvedValue({
      deleted: true,
      remaining_customer_count: 0,
      subdomain_locked: false,
      subdomain_lock_message: null,
    })
    mocks.storefrontGet
      .mockResolvedValueOnce(makeStorefront())
      .mockResolvedValueOnce(
        makeStorefront({
          active_customer_count: 1,
          subdomain_locked: true,
          subdomain_lock_message: LOCK_MESSAGE,
        }),
      )

    const wrapper = await mountView()
    await selectTab(wrapper, 'مشتریان')
    expect(mocks.customersGet).toHaveBeenCalledWith(
      expect.objectContaining({ include_inactive: true }),
      expect.anything(),
    )

    await wrapper.get('[data-testid="add-customer"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="customer-name"]').setValue('رضا')
    await wrapper.get('[data-testid="customer-mobile"]').setValue('۰۹۱۲۱۱۱۱۱۱۱')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()

    expect(mocks.customerCreate).toHaveBeenCalledWith(
      expect.objectContaining({ full_name: 'رضا', mobile_number: '09121111111' }),
    )
    expect(mocks.storefrontGet).toHaveBeenCalledTimes(2)

    await selectTab(wrapper, 'برند و تنظیمات')
    expect(wrapper.get('[data-testid="subdomain-lock-notice"]').text()).toContain(LOCK_MESSAGE)

    await selectTab(wrapper, 'مشتریان')
    expect(mocks.customersGet).toHaveBeenCalled()
    await wrapper.get('[data-testid="customer-delete"]').trigger('click')
    await flushPromises()
    const confirmButtons = wrapper
      .get('.ui-confirm-dialog')
      .findAll('button')
      .filter((button) => button.text().includes('حذف مشتری'))
    expect(confirmButtons).toHaveLength(1)
    await confirmButtons[0]!.trigger('click')
    await flushPromises()

    expect(mocks.customerDelete).toHaveBeenCalledWith(1)
    expect(mocks.storefrontGet).toHaveBeenCalledTimes(2)

    await selectTab(wrapper, 'برند و تنظیمات')
    expect(wrapper.find('[data-testid="subdomain-lock-notice"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="subdomain-input"]').attributes('disabled')).toBeUndefined()
  })

  it('updates live orders from WebSocket events and only plays sound when enabled', async () => {
    mocks.ordersGet.mockResolvedValue([])
    const wrapper = await mountView()
    await selectTab(wrapper, 'سفارش‌ها')

    mocks.wsListeners['broker_storefront:order_created']!(
      makeOrder({ id: 11, order_public_id: 'ORD-11' }),
    )
    await flushPromises()

    expect(wrapper.findAll('[data-testid="order-card"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('ORD-11')
    expect(mocks.playSound).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-testid="sound-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="sound-toggle"]').text()).toContain('خاموش')

    mocks.wsListeners['broker_storefront:order_created']!(
      makeOrder({ id: 12, order_public_id: 'ORD-12' }),
    )
    await flushPromises()

    expect(wrapper.text()).toContain('ORD-12')
    expect(mocks.playSound).toHaveBeenCalledTimes(1)
  })

  it('approves and rejects pending orders', async () => {
    mocks.ordersGet.mockResolvedValue([makeOrder()])
    const wrapper = await mountView()

    mocks.approve.mockResolvedValue(makeOrder({ status: 'approved', decided_at: new Date().toISOString() }))
    await wrapper.get('[data-testid="approve-order"]').trigger('click')
    await flushPromises()

    expect(mocks.approve).toHaveBeenCalledWith(10)
    expect(mocks.playSound).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="order-card"]').text()).toContain('تأیید شده')

    mocks.ordersGet.mockResolvedValue([makeOrder({ id: 20, order_public_id: 'ORD-20' })])
    await wrapper.get('[data-testid="orders-refresh"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="reject-order"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="reject-reason"]').setValue('مبلغ نامعتبر است')
    mocks.reject.mockResolvedValue(
      makeOrder({
        id: 20,
        order_public_id: 'ORD-20',
        status: 'rejected',
        rejection_reason: 'مبلغ نامعتبر است',
      }),
    )
    await wrapper.get('[data-testid="confirm-reject"]').trigger('click')
    await flushPromises()

    expect(mocks.reject).toHaveBeenCalledWith(20, 'مبلغ نامعتبر است')
    expect(wrapper.text()).toContain('رد شده')
  })

  it('turns a 409 order_expired decision into an inline expiry error', async () => {
    mocks.ordersGet.mockResolvedValue([makeOrder()])
    mocks.approve.mockRejectedValue(
      new BrokerConsoleApiError(409, 'مهلت تأیید سفارش به پایان رسیده است.', 'order_expired'),
    )
    const wrapper = await mountView()

    await wrapper.get('[data-testid="approve-order"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="order-error-10"]').text()).toContain('مهلت')
    expect(wrapper.get('[data-testid="order-card"]').text()).toContain('منقضی شده')
  })

  it('marks orders expired from the realtime order_expired event', async () => {
    mocks.ordersGet.mockResolvedValue([makeOrder()])
    const wrapper = await mountView()

    mocks.wsListeners['broker_storefront:order_expired']!({
      order_id: 10,
      decided_at: '2026-12-14T10:00:00Z',
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="order-card"]').text()).toContain('منقضی شده')
    expect(wrapper.find('[data-testid="approve-order"]').exists()).toBe(false)
  })


  it('adds, edits and deletes commodities with manual-price validation', async () => {
    mocks.catalog.mockResolvedValue([
      { id: 1, name: 'طلای ۱۸ عیار' },
      { id: 2, name: 'نقره' },
    ])
    mocks.commoditiesGet.mockResolvedValue([])
    mocks.commodityUpsert.mockImplementation(
      async (commodityId: number, payload: Record<string, unknown>) => ({
        id: 100,
        storefront_id: 1,
        commodity_id: commodityId,
        commodity_name: commodityId === 1 ? 'طلای ۱۸ عیار' : 'نقره',
        display_name: (payload.display_name as string | null) ?? null,
        display_order: payload.display_order as number,
        is_enabled: payload.is_enabled as boolean,
        pricing_mode: payload.pricing_mode,
        spread_type: payload.spread_type,
        buy_spread_value: payload.buy_spread_value as number,
        sell_spread_value: payload.sell_spread_value as number,
        manual_buy_price_toman: (payload.manual_buy_price_toman as number | null) ?? null,
        manual_sell_price_toman: (payload.manual_sell_price_toman as number | null) ?? null,
        min_quantity: (payload.min_quantity as number | null) ?? null,
        max_quantity: (payload.max_quantity as number | null) ?? null,
      }),
    )
    mocks.commodityDelete.mockResolvedValue({ deleted: true })

    const wrapper = await mountView()
    await selectTab(wrapper, 'کالاها')

    await wrapper.get('[data-testid="add-commodity"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="commodity-select"]').setValue('1')
    await wrapper.get('[data-testid="commodity-pricing-mode"]').setValue('manual')
    await flushPromises()

    await wrapper.get('[data-testid="commodity-manual-buy"]').setValue('1000')
    await wrapper.get('[data-testid="commodity-manual-sell"]').setValue('2000')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain('قیمت خرید')

    await wrapper.get('[data-testid="commodity-manual-buy"]').setValue('3000')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).toHaveBeenCalledWith(
      1,
      expect.objectContaining({
        pricing_mode: 'manual',
        manual_buy_price_toman: 3000,
        manual_sell_price_toman: 2000,
      }),
    )
    expect(wrapper.get('[data-testid="commodity-card"]').text()).toContain('طلای ۱۸ عیار')

    await wrapper.get('[data-testid="commodity-edit"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="commodity-display-name"]').setValue('طلای آب‌شده')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ display_name: 'طلای آب‌شده' }),
    )
    expect(wrapper.get('[data-testid="commodity-card"]').text()).toContain('طلای آب‌شده')

    await wrapper.get('[data-testid="commodity-delete"]').trigger('click')
    await flushPromises()
    const confirmButton = wrapper
      .get('.ui-confirm-dialog')
      .findAll('button')
      .find((button) => button.text().includes('حذف کالا'))
    expect(confirmButton).toBeTruthy()
    await confirmButton!.trigger('click')
    await flushPromises()

    expect(mocks.commodityDelete).toHaveBeenCalledWith(1)
    expect(wrapper.find('[data-testid="commodity-card"]').exists()).toBe(false)
  })

  it('displays estimator live rows and syncs storefront commodities with the estimator model', async () => {
    const baseRow = {
      id: 100,
      storefront_id: 1,
      commodity_id: 1,
      commodity_name: 'امام',
      display_name: null,
      display_order: 0,
      is_enabled: true,
      pricing_mode: 'auto_market' as const,
      spread_type: 'fixed_toman' as const,
      buy_spread_value: 0,
      sell_spread_value: 0,
      manual_buy_price_toman: null,
      manual_sell_price_toman: null,
      min_quantity: null,
      max_quantity: null,
      live_rows: [
        {
          settlement_type: 'cash',
          title: 'نقد',
          label: 'نقد',
          buy_price_toman: 10_000_000,
          sell_price_toman: 9_500_000,
          buy_available: true,
          sell_available: true,
          pricing_source: 'market_offers',
          pricing_regime: 'full_signal',
        },
        {
          settlement_type: 'tomorrow',
          title: 'فردا',
          label: 'فردا — سه‌شنبه 1405/10/01',
          buy_price_toman: null,
          sell_price_toman: null,
          buy_available: false,
          sell_available: false,
          pricing_source: 'unavailable',
          pricing_regime: 'unavailable',
        },
      ],
    }
    mocks.commoditiesGet.mockResolvedValue([baseRow])
    mocks.commoditiesSync.mockResolvedValue([
      { ...baseRow, id: 101, commodity_id: 2, commodity_name: 'بهار', display_order: 1 },
    ])

    const wrapper = await mountView()
    await selectTab(wrapper, 'کالاها')

    const liveStrip = wrapper.get('[data-testid="commodity-live-rows"]')
    expect(liveStrip.text()).toContain('نقد')
    expect(liveStrip.text()).toContain('فردا')
    expect(liveStrip.text()).toContain('خرید')
    expect(liveStrip.text()).toContain('فروش')
    expect(liveStrip.text()).toContain('ناموجود (لنگر بیش از ۲۰ دقیقه)')

    await wrapper.get('[data-testid="sync-estimator-commodities"]').trigger('click')
    await flushPromises()

    expect(mocks.commoditiesSync).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="commodity-card"]').text()).toContain('بهار')
  })

  it('opens chat threads, loads authenticated receipts, sends replies and revokes object URLs', async () => {
    mocks.threads.mockResolvedValue([makeThread({ unread_count: 2 })])
    mocks.messages.mockResolvedValue([
      makeMessage({ id: 1, text: null, receipt_file_id: 'rcpt-1' }),
    ])
    mocks.send.mockResolvedValue(
      makeMessage({ id: 2, sender_role: 'broker', text: 'پاسخ بنکدار' }),
    )
    mocks.media.mockResolvedValue('blob:rcpt-1')

    const wrapper = await mountView()
    const chatNav = wrapper.get('[data-testid="storefront-nav-chat"]')
    expect(chatNav.text()).toContain('چت')
    expect(chatNav.text()).toContain('۲')

    await selectTab(wrapper, 'فیش و چت')
    await wrapper.get('[data-testid="chat-thread"]').trigger('click')
    await flushPromises()

    expect(mocks.messages).toHaveBeenCalledWith(1, {}, expect.anything())
    expect(mocks.media).toHaveBeenCalledWith('/api/broker-console/chat/receipts/rcpt-1', expect.anything())
    expect(wrapper.find('[data-testid="chat-receipt-thumb"]').exists()).toBe(true)

    await wrapper.get('[data-testid="chat-reply"]').setValue('پاسخ بنکدار')
    await wrapper.get('[data-testid="chat-send"]').trigger('click')
    await flushPromises()

    expect(mocks.send).toHaveBeenCalledWith(1, {
      text: 'پاسخ بنکدار',
      receipt: null,
    })
    expect(wrapper.text()).toContain('پاسخ بنکدار')

    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:rcpt-1')
  })

  it('validates fractional timeout and preserves unsaved branding draft when header toggles trading', async () => {
    mocks.storefrontUpdate.mockResolvedValue(makeStorefront({ is_trading_open: false }))
    const wrapper = await mountView()

    await selectTab(wrapper, 'برند و تنظیمات')
    expect(wrapper.get('[data-testid="branding-commission-empty-hint"]').text()).toContain(
      'ابتدا از تب کالاها',
    )
    await wrapper.get('[data-testid="brand-name"]').setValue('برند ویرایش‌نشده')

    const summary = wrapper.get('[data-testid="trading-open-summary"]')
    await summary.get('button').trigger('click')
    await flushPromises()

    expect((wrapper.get('[data-testid="brand-name"]').element as HTMLInputElement).value).toBe(
      'برند ویرایش‌نشده',
    )

    await wrapper.get('[data-testid="order-timeout"]').setValue('120.5')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.storefrontUpdate).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('مهلت تأیید سفارش باید عدد صحیح بین ۱۵ تا ۶۰۰ ثانیه باشد.')
  })

  it('validates commodity percent cap, integer manual prices, positive bounds, and disables add when catalog exhausted', async () => {
    mocks.catalog.mockResolvedValue([{ id: 1, name: 'طلای ۱۸ عیار' }])
    mocks.commoditiesGet.mockResolvedValue([])
    mocks.commodityUpsert.mockResolvedValue({
      id: 100,
      storefront_id: 1,
      commodity_id: 1,
      commodity_name: 'طلای ۱۸ عیار',
      display_name: null,
      display_order: 0,
      is_enabled: true,
      pricing_mode: 'auto_market',
      spread_type: 'percent',
      buy_spread_value: 2,
      sell_spread_value: 2,
      manual_buy_price_toman: null,
      manual_sell_price_toman: null,
      min_quantity: 1,
      max_quantity: null,
    })

    const wrapper = await mountView()
    await selectTab(wrapper, 'کالاها')

    await wrapper.get('[data-testid="add-commodity"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="commodity-form"]').text()).toContain('اختلاف خرید مشتری از شما')
    expect(wrapper.get('[data-testid="commodity-form"]').text()).toContain('اختلاف فروش مشتری به شما')

    await wrapper.get('[data-testid="commodity-select"]').setValue('1')
    await wrapper.get('[data-testid="commodity-spread-type"]').setValue('percent')
    await wrapper.get('[data-testid="commodity-buy-spread"]').setValue('30')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain('۲۵ درصد')

    await wrapper.get('[data-testid="commodity-buy-spread"]').setValue('2')
    await wrapper.get('[data-testid="commodity-min-quantity"]').setValue('0')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain('بزرگ‌تر از صفر')

    await wrapper.get('[data-testid="commodity-min-quantity"]').setValue('1')
    await wrapper.get('[data-testid="commodity-pricing-mode"]').setValue('manual')
    await flushPromises()
    await wrapper.get('[data-testid="commodity-manual-buy"]').setValue('500000.5')
    await wrapper.get('[data-testid="commodity-manual-sell"]').setValue('490000')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain('عدد صحیح مثبت')

    await wrapper.get('[data-testid="commodity-pricing-mode"]').setValue('auto_market')
    await flushPromises()
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()

    expect(mocks.commodityUpsert).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="add-commodity"]').attributes('disabled')).toBeDefined()
  })

  it('opens chat for a customer without a thread, ignores broker WS unread events, and revokes late receipt URL on unmount', async () => {
    mocks.customersGet.mockResolvedValue([
      makeCustomer({
        id: 7,
        full_name: 'حسین',
        mobile_number: '09127777777',
        normalized_mobile_number: '09127777777',
      }),
    ])
    mocks.threads.mockResolvedValue([])
    mocks.messages.mockResolvedValue([])
    mocks.send.mockResolvedValue(
      makeMessage({ id: 50, broker_customer_id: 7, sender_role: 'broker', text: 'سلام جدید' }),
    )

    const wrapper = await mountView()
    const initialThreadCalls = mocks.threads.mock.calls.length

    mocks.wsListeners['broker_storefront:chat_message']!({
      id: 41,
      storefront_id: 1,
      broker_customer_id: 99,
      sender_role: 'broker',
      text: 'خروجی',
      receipt_file_id: null,
      created_at: new Date().toISOString(),
    })
    await flushPromises()
    expect(mocks.threads).toHaveBeenCalledTimes(initialThreadCalls)

    mocks.wsListeners['broker_storefront:chat_message']!({
      id: 42,
      storefront_id: 1,
      broker_customer_id: 99,
      sender_role: 'customer',
      text: 'ورودی',
      receipt_file_id: null,
      created_at: new Date().toISOString(),
    })
    await flushPromises()
    expect(mocks.threads).toHaveBeenCalledTimes(initialThreadCalls + 1)

    await selectTab(wrapper, 'مشتریان')
    await wrapper.get('[data-testid="customer-chat"]').trigger('click')
    await flushPromises()

    expect(mocks.messages).toHaveBeenCalledWith(7, {}, expect.anything())
    expect(wrapper.find('.broker-chat__thread-header').text()).toContain('حسین')

    await wrapper.get('[data-testid="chat-reply"]').setValue('سلام جدید')
    await wrapper.get('[data-testid="chat-send"]').trigger('click')
    await flushPromises()

    expect(mocks.send).toHaveBeenCalledWith(7, { text: 'سلام جدید', receipt: null })
    expect(wrapper.text()).toContain('سلام جدید')

    let resolveMedia!: (value: string) => void
    mocks.media.mockImplementation(
      () =>
        new Promise<string>((resolve) => {
          resolveMedia = resolve
        }),
    )

    mocks.wsListeners['broker_storefront:chat_message']!({
      id: 55,
      storefront_id: 1,
      broker_customer_id: 7,
      sender_role: 'customer',
      text: null,
      receipt_file_id: 'rcpt-late',
      created_at: new Date().toISOString(),
    })
    await flushPromises()

    wrapper.unmount()
    resolveMedia('blob:late-rcpt')
    await flushPromises()

    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:late-rcpt')
  })

  it('unlocks audio context once on first pointerdown when sound is enabled', async () => {
    await mountView()

    window.dispatchEvent(new Event('pointerdown'))
    window.dispatchEvent(new Event('pointerdown'))
    await flushPromises()

    expect(mocks.unlockAudio).toHaveBeenCalledTimes(1)
  })

  it('lands on overview with the setup checklist when no pending orders exist, and on orders when they do', async () => {
    const overviewWrapper = await mountView()

    expect(overviewWrapper.find('[data-testid="storefront-overview"]').exists()).toBe(true)
    expect(overviewWrapper.get('[data-testid="storefront-checklist"]').text()).toContain(
      'چک‌لیست شروع سریع (۲ از ۴)',
    )
    expect(overviewWrapper.find('[data-testid="orders-panel"]').exists()).toBe(false)

    mocks.ordersGet.mockResolvedValue([makeOrder()])
    const ordersWrapper = await mountView()

    expect(ordersWrapper.find('[data-testid="orders-panel"]').exists()).toBe(true)
    expect(ordersWrapper.find('[data-testid="storefront-checklist"]').exists()).toBe(false)
  })

  it('walks the overview checklist CTAs: invite opens create, trading opens, and commodity jumps into auto-create', async () => {
    mocks.catalog.mockResolvedValue([{ id: 1, name: 'طلای ۱۸ عیار' }])
    mocks.commoditiesGet.mockResolvedValue([])
    mocks.storefrontGet.mockResolvedValue(makeStorefront({ is_trading_open: false }))
    mocks.storefrontUpdate.mockResolvedValue(makeStorefront({ is_trading_open: true }))

    const wrapper = await mountView()
    const checklist = wrapper.get('[data-testid="storefront-checklist"]')
    expect(checklist.text()).toContain('چک‌لیست شروع سریع (۱ از ۴)')

    await wrapper.get('[data-testid="checklist-invite-customer"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="invite-customer-name"]').exists()).toBe(true)
    await wrapper.get('[data-testid="invite-cancel"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="checklist-open-trading"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).toHaveBeenCalledWith({ is_trading_open: true })

    await wrapper.get('[data-testid="checklist-add-commodity"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="commodities-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="commodity-form"]').exists()).toBe(true)
  })

  it('navigates from overview KPI cards and opens pending orders filtered to pending', async () => {
    mocks.ordersGet.mockResolvedValue([makeOrder()])
    mocks.commoditiesGet.mockResolvedValue([
      {
        id: 1,
        storefront_id: 1,
        commodity_id: 1,
        commodity_name: 'طلای ۱۸ عیار',
        display_name: null,
        display_order: 0,
        is_enabled: true,
        pricing_mode: 'auto_market',
        spread_type: 'fixed_toman',
        buy_spread_value: 0,
        sell_spread_value: 0,
        manual_buy_price_toman: null,
        manual_sell_price_toman: null,
        min_quantity: null,
        max_quantity: null,
      },
    ])
    const wrapper = await mountView()

    // Pending orders exist, so the smart landing tab is orders first.
    expect(wrapper.find('[data-testid="orders-panel"]').exists()).toBe(true)
    await selectTab(wrapper, 'پیشخوان')
    expect(wrapper.get('[data-testid="overview-kpi-orders"]').classes()).toContain(
      'broker-overview__kpi--alert',
    )
    expect(wrapper.get('[data-testid="overview-kpi-orders"]').text()).toContain('۱')
    expect(wrapper.get('[data-testid="overview-kpi-commodities"]').text()).toContain('۱ از ۱')
    expect(wrapper.get('[data-testid="overview-kpi-chat"]').classes()).not.toContain(
      'broker-overview__kpi--info',
    )

    await wrapper.get('[data-testid="overview-kpi-orders"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="orders-panel"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="orders-filter-chips"]').text()).toContain('در انتظار (۱)')
    expect(wrapper.get('.ui-filter-chip.is-active').text()).toContain('در انتظار')

    await selectTab(wrapper, 'پیشخوان')
    await wrapper.get('[data-testid="overview-kpi-customers"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="customers-panel"]').exists()).toBe(true)

    await selectTab(wrapper, 'پیشخوان')
    await wrapper.get('[data-testid="overview-kpi-commodities"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="commodities-panel"]').exists()).toBe(true)

    await selectTab(wrapper, 'پیشخوان')
    await wrapper.get('[data-testid="overview-kpi-chat"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="chat-panel"]').exists()).toBe(true)
  })

  it('creates a customer from the quick invite button, transitions to share, copies the Persian invite and refreshes the storefront', async () => {
    mocks.storefrontGet
      .mockResolvedValueOnce(makeStorefront({ active_customer_count: 0 }))
      .mockResolvedValue(makeStorefront({ active_customer_count: 1 }))
    mocks.customerCreate.mockResolvedValue(
      makeCustomer({
        id: 9,
        full_name: 'سارا',
        mobile_number: '09123334444',
        normalized_mobile_number: '09123334444',
      }),
    )
    const writeText = vi.fn().mockResolvedValue(undefined)
    const originalClipboard = navigator.clipboard
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    try {
      const wrapper = await mountView()

      await wrapper.get('[data-testid="quick-invite-customer"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="invite-customer-name"]').exists()).toBe(true)

      await wrapper.get('[data-testid="invite-customer-name"]').setValue('سارا')
      await wrapper.get('[data-testid="invite-customer-mobile"]').setValue('۰۹۱۲۳۳۳۴۴۴۴')
      await wrapper.get('[data-testid="invite-submit"]').trigger('click')
      await flushPromises()

      expect(mocks.customerCreate).toHaveBeenCalledWith(
        expect.objectContaining({
          full_name: 'سارا',
          mobile_number: '09123334444',
        }),
      )
      expect(wrapper.find('[data-testid="invite-share-step"]').exists()).toBe(true)
      const shareStep = wrapper.get('[data-testid="invite-share-step"]')
      expect(shareStep.text()).toContain('مشتری جدید اضافه شد')
      expect(shareStep.text()).toContain('سارا')
      expect(shareStep.text()).toContain('طلای من')
      expect(shareStep.text()).toContain('https://gold-shop.talahub.net')
      expect(mocks.storefrontGet).toHaveBeenCalledTimes(2)
      expect(wrapper.get('[data-testid="storefront-customer-count"]').text()).toContain('۱')

      await wrapper.get('[data-testid="invite-copy-message"]').trigger('click')
      await flushPromises()
      expect(writeText).toHaveBeenCalledTimes(1)
      const copiedText = writeText.mock.calls[0]![0] as string
      expect(copiedText).toContain('سلام سارا عزیز،')
      expect(copiedText).toContain('دسترسی شما به وب‌اپ اختصاصی «طلای من» فعال شد.')
      expect(copiedText).toContain('https://gold-shop.talahub.net')
      expect(wrapper.get('[data-testid="invite-copy-message"]').text()).toContain('کپی شد')
    } finally {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: originalClipboard,
      })
    }
  })

  it('opens a direct share sheet from a customer card invite link', async () => {
    mocks.customersGet.mockResolvedValue([
      makeCustomer({
        id: 7,
        full_name: 'حسین',
        mobile_number: '09127777777',
        normalized_mobile_number: '09127777777',
      }),
    ])

    const wrapper = await mountView()
    await selectTab(wrapper, 'مشتریان')
    await wrapper.get('[data-testid="customer-share-invite"]').trigger('click')
    await flushPromises()

    const shareStep = wrapper.get('[data-testid="invite-share-step"]')
    expect(shareStep.text()).toContain('آماده ارسال برای مشتری')
    expect(shareStep.text()).not.toContain('مشتری جدید اضافه شد')
    expect(shareStep.text()).toContain('حسین')
    expect(shareStep.text()).toContain('09127777777')
    expect(shareStep.text()).toContain('سلام حسین عزیز،')
    expect(mocks.customerCreate).not.toHaveBeenCalled()
  })

  it('renders filter chips instead of nested tabs in orders and offers setup actions when new', async () => {
    const wrapper = await mountView()
    await selectTab(wrapper, 'سفارش‌ها')

    const panel = wrapper.get('[data-testid="orders-panel"]')
    expect(panel.find('.ui-tabs').exists()).toBe(false)
    expect(panel.find('.ui-filter-chips').exists()).toBe(true)
    expect(panel.findAll('.ui-filter-chip')).toHaveLength(5)
    expect(wrapper.get('[data-testid="orders-empty"]').text()).toContain('سفارشی با این وضعیت وجود ندارد')
    expect(wrapper.find('[data-testid="orders-empty-invite"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="orders-empty-add-commodity"]').exists()).toBe(true)

    await wrapper.get('[data-testid="orders-empty-invite"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="invite-customer-name"]').exists()).toBe(true)

    mocks.ordersGet.mockResolvedValue([makeOrder()])
    const pendingWrapper = await mountView()
    const chips = pendingWrapper.get('[data-testid="orders-filter-chips"]')
    expect(chips.text()).toContain('در انتظار (۱)')
    expect(pendingWrapper.find('[data-testid="orders-panel"] .ui-tabs').exists()).toBe(false)
  })

  it('moves focus and emits selection through the storefront nav mobile and desktop keyboard contracts', async () => {
    const mobileWrapper = mount(BrokerStorefrontNav, {
      attachTo: document.body,
      props: {
        modelValue: 'branding',
        pendingOrdersCount: 1,
        chatUnreadCount: 2,
      },
    })
    await flushPromises()

    const mobileOverview = mobileWrapper.get('[data-testid="storefront-nav-overview"]')
    expect(mobileWrapper.find('[data-testid="storefront-nav-branding"]').exists()).toBe(false)
    expect(mobileOverview.attributes('tabindex')).toBe('0')

    await mobileOverview.trigger('keydown', { key: 'End' })
    await flushPromises()
    expect(mobileWrapper.emitted('update:modelValue')?.at(-1)).toEqual(['chat'])
    expect(document.activeElement).toBe(
      mobileWrapper.get('[data-testid="storefront-nav-chat"]').element,
    )
    expect(
      mobileWrapper.get('[data-testid="storefront-nav-chat"]').attributes('aria-label'),
    ).toBe('فیش و چت')
    mobileWrapper.unmount()

    const originalMatchMedia = window.matchMedia
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query.includes('min-width: 960px'),
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    })

    try {
      const wrapper = mount(BrokerStorefrontNav, {
        attachTo: document.body,
        props: {
          modelValue: 'overview',
          pendingOrdersCount: 1,
          chatUnreadCount: 2,
        },
      })
      await flushPromises()

      const overview = wrapper.get('[data-testid="storefront-nav-overview"]')
      expect(overview.attributes('role')).toBe('tab')
      expect(overview.attributes('aria-selected')).toBe('true')
      expect(overview.attributes('tabindex')).toBe('0')
      expect(wrapper.get('[data-testid="storefront-nav-orders"]').text()).toContain('۱')

      await overview.trigger('keydown', { key: 'ArrowLeft' })
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['orders'])
      expect(document.activeElement).toBe(
        wrapper.get('[data-testid="storefront-nav-orders"]').element,
      )

      await wrapper.get('[data-testid="storefront-nav-orders"]').trigger('keydown', { key: 'End' })
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['branding'])
      expect(document.activeElement).toBe(
        wrapper.get('[data-testid="storefront-nav-branding"]').element,
      )

      await wrapper
        .get('[data-testid="storefront-nav-branding"]')
        .trigger('keydown', { key: 'Home' })
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['overview'])
      expect(document.activeElement).toBe(overview.element)

      await overview.trigger('keydown', { key: 'ArrowRight' })
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['branding'])

      await overview.trigger('keydown', { key: 'ArrowDown' })
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['orders'])

      wrapper.unmount()
    } finally {
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        value: originalMatchMedia,
      })
    }
  })

  it('validates notes length, surfaces clipboard fallback errors, and isolates dashboard partial failures', async () => {
    mocks.ordersGet.mockResolvedValue([makeOrder()])
    mocks.threads.mockRejectedValue(new Error('chat temporarily unavailable'))
    mocks.commoditiesGet.mockRejectedValue(new Error('commodities unavailable'))
    mocks.customersGet.mockResolvedValue([
      makeCustomer({
        id: 7,
        full_name: 'حسین',
        mobile_number: '09127777777',
        normalized_mobile_number: '09127777777',
      }),
    ])

    const writeText = vi.fn().mockRejectedValue(new Error('clipboard blocked'))
    const originalClipboard = navigator.clipboard
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    try {
      const wrapper = await mountView()
      // Orders still loaded and resolved landing tab despite chat/commodities errors.
      expect(wrapper.find('[data-testid="orders-panel"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="orders-error"]').exists()).toBe(false)

      await wrapper.get('[data-testid="quick-invite-customer"]').trigger('click')
      await flushPromises()
      const notesField = wrapper.get('[data-testid="invite-customer-notes"]')
      expect(notesField.attributes('maxlength')).toBe('300')
      await wrapper.get('[data-testid="invite-customer-name"]').setValue('نگار')
      await wrapper.get('[data-testid="invite-customer-mobile"]').setValue('09124445566')
      await notesField.setValue('ا'.repeat(301))
      await wrapper.get('[data-testid="invite-submit"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('[data-testid="invite-form-error"]').text()).toContain('۳۰۰ کاراکتر')
      expect(mocks.customerCreate).not.toHaveBeenCalled()
      await wrapper.get('[data-testid="invite-cancel"]').trigger('click')
      await flushPromises()

      await selectTab(wrapper, 'مشتریان')
      await wrapper.get('[data-testid="customer-share-invite"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="invite-copy-message"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('[data-testid="invite-share-step"]').text()).toContain(
        'کپی خودکار ممکن نشد',
      )
    } finally {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: originalClipboard,
      })
    }
  })

  it('consumes autoOpenCreate cleanly when commodity catalog is exhausted', async () => {
    mocks.catalog.mockResolvedValue([])
    mocks.commoditiesGet.mockResolvedValue([])
    const wrapper = await mountView()

    await wrapper.get('[data-testid="checklist-add-commodity"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="commodities-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="commodity-form"]').exists()).toBe(false)
  })

  it('starts dashboard queries in parallel while getBrokerStorefront is in flight when has_storefront is true', async () => {
    let resolveStorefront!: (value: BrokerStorefront) => void
    mocks.storefrontGet.mockImplementation(
      () =>
        new Promise<BrokerStorefront>((resolve) => {
          resolveStorefront = resolve
        }),
    )

    const wrapper = mount(BrokerStorefrontView, {
      global: { stubs: { teleport: true } },
    })
    await flushPromises()

    expect(mocks.eligibility).toHaveBeenCalledTimes(1)
    expect(mocks.storefrontGet).toHaveBeenCalledTimes(1)
    expect(mocks.ordersGet).toHaveBeenCalledTimes(1)
    expect(mocks.threads).toHaveBeenCalledTimes(1)
    expect(mocks.commoditiesGet).toHaveBeenCalledTimes(1)

    resolveStorefront(makeStorefront())
    await flushPromises()
    expect(wrapper.find('[data-testid="storefront-summary"]').exists()).toBe(true)
  })

  it('shows instant local and adaptive mask previews when choosing a logo file', async () => {
    const wrapper = await mountView()
    await selectTab(wrapper, 'برند و تنظیمات')

    const input = wrapper.get('[data-testid="logo-file"]').element as HTMLInputElement
    const file = new File(['png-bytes'], 'brand.png', { type: 'image/png' })
    Object.defineProperty(input, 'files', { configurable: true, value: [file] })
    await wrapper.get('[data-testid="logo-file"]').trigger('change')
    await flushPromises()

    expect(wrapper.find('[data-testid="logo-preview"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="logo-mask-previews"]').exists()).toBe(true)
    expect(URL.createObjectURL).toHaveBeenCalledWith(file)
  })

  it('renders the compact Plan-3 summary bar with pill trading switch and three quick actions', async () => {
    mocks.storefrontGet.mockResolvedValue(makeStorefront({ active_customer_count: 1 }))
    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="storefront-summary"]').text()).toContain('طلای من')
    expect(wrapper.get('[data-testid="storefront-url"]').text()).toBe('gold-shop.talahub.net')
    expect(wrapper.get('[data-testid="storefront-customer-count"]').text()).toContain('۱')
    expect(wrapper.find('[data-testid="storefront-open"]').exists()).toBe(false)

    const pill = wrapper.get('[data-testid="trading-open-summary"] button')
    expect(pill.classes()).toContain('broker-trading-pill')
    expect(pill.classes()).toContain('is-open')
    expect(pill.attributes('aria-checked')).toBe('true')
    expect(pill.text()).toContain('معاملات باز')

    const quick = wrapper.get('[data-testid="storefront-quick-actions"]')
    expect(quick.findAll('button')).toHaveLength(3)
    expect(quick.text()).toContain('دعوت مشتری')
    expect(quick.text()).toContain('کپی لینک')
    expect(quick.text()).toContain('تنظیمات')
  })

  it('marks the trading pill closed when the active schedule blocks trading', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({
        is_trading_open: true,
        effective_trading_open: false,
        trading_schedule_enabled: true,
        trading_open_time: '09:00',
        trading_close_time: '17:00',
        trading_status: {
          is_open: false,
          manual_is_open: true,
          schedule_enabled: true,
          trading_days: ['sat', 'sun', 'mon', 'tue', 'wed', 'thu'],
          trading_open_time: '09:00',
          trading_close_time: '17:00',
          reason_code: 'outside_trading_hours',
          reason_label_fa: 'معاملات فقط در بازه 09:00 تا 17:00 باز است.',
        },
      }),
    )
    const wrapper = await mountView()

    const pill = wrapper.get('[data-testid="trading-open-summary"] button')
    expect(pill.classes()).toContain('is-closed')
    expect(pill.text()).toContain('خارج از برنامه')
    expect(wrapper.get('[data-testid="storefront-overview"]').text()).toContain(
      'معاملات فقط در بازه 09:00 تا 17:00 باز است.',
    )
  })

  it('renders the Plan-3 compact checklist with inline actions and KPI cards', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({
        is_trading_open: false,
        effective_trading_open: false,
        active_customer_count: 0,
        trading_schedule_enabled: true,
        trading_open_time: '09:00',
        trading_close_time: '17:00',
        cash_cutoff_time: '15:00',
      }),
    )
    const wrapper = await mountView()

    const checklist = wrapper.get('[data-testid="storefront-checklist"]')
    expect(checklist.text()).toContain('چک‌لیست شروع سریع (۱ از ۴)')
    expect(checklist.text()).toContain('۲۵')
    expect(checklist.get('[data-testid="checklist-add-commodity"]').text()).toContain(
      'افزودن کالا ←',
    )
    expect(checklist.get('[data-testid="checklist-invite-customer"]').text()).toContain(
      '+ دعوت مشتری ←',
    )
    expect(checklist.get('[data-testid="checklist-open-trading"]').text()).toContain(
      'باز کردن ←',
    )

    for (const testId of [
      'overview-kpi-orders',
      'overview-kpi-customers',
      'overview-kpi-commodities',
      'overview-kpi-chat',
    ]) {
      expect(wrapper.find(`[data-testid="${testId}"]`).exists()).toBe(true)
    }

    const identity = wrapper.get('.broker-overview__identity')
    expect(identity.text()).toContain('09:00 تا 17:00')
    expect(identity.text()).toContain('تسویه فردا')
    expect(identity.text()).toContain('فردا — چهارشنبه 1405/09/27')
    expect(identity.text()).toContain('تسویه پس‌فردا')
    expect(identity.text()).toContain('15:00')
  })

  it('renders order settlement snapshot badges with fallback labels', async () => {
    mocks.ordersGet.mockResolvedValue([
      makeOrder({
        id: 21,
        order_public_id: 'ORD-21',
        settlement_type: 'tomorrow',
        settlement_label_snapshot: null,
      }),
      makeOrder({
        id: 22,
        order_public_id: 'ORD-22',
        status: 'approved',
        settlement_type: 'day_after',
        settlement_label_snapshot: 'پس‌فردا — جمعه 1405/09/28',
      }),
      makeOrder({
        id: 23,
        order_public_id: 'ORD-23',
        status: 'approved',
        settlement_type: 'cash',
        settlement_label_snapshot: null,
      }),
    ])
    const wrapper = await mountView()

    expect(wrapper.find('[data-testid="orders-panel"]').exists()).toBe(true)
    const badges = wrapper.findAll('[data-testid="order-settlement-badge"]')
    expect(badges).toHaveLength(3)
    expect(badges.some((badge) => badge.text().trim() === 'فردا')).toBe(true)
    expect(
      badges.some((badge) => badge.text().includes('پس‌فردا — جمعه 1405/09/28')),
    ).toBe(true)
    expect(badges.some((badge) => badge.text().trim() === 'نقد')).toBe(true)
  })

  it('saves trading schedule, cash cutoff, settlement overrides and header/entry messages', async () => {
    mocks.storefrontUpdate.mockResolvedValue(
      makeStorefront({
        trading_schedule_enabled: true,
        trading_days: 'sat,sun,mon,tue,wed,thu,fri',
        trading_open_time: '09:00',
        trading_close_time: '17:00',
        cash_cutoff_time: '15:00',
        tomorrow_weekday_override: 'پنج‌شنبه',
        tomorrow_date_override: '1405/09/27',
        day_after_weekday_override: 'جمعه',
        day_after_date_override: '1405/09/28',
        market_header_message: 'پیام جدید بازار',
        entry_notice_message: 'لطفا اطلاعیه ورود را تایید کنید.',
      }),
    )
    const wrapper = await mountView()
    await selectTab(wrapper, 'برند و تنظیمات')

    await wrapper.get('[data-testid="trading-schedule-enabled"] button').trigger('click')
    await wrapper.get('[data-testid="trading-open-time"]').setValue('09:00')
    await wrapper.get('[data-testid="trading-close-time"]').setValue('17:00')
    await wrapper.get('[data-testid="trading-day-fri"]').trigger('click')
    await wrapper.get('[data-testid="cash-cutoff-time"]').setValue('15:00')

    const suggestion = wrapper.get('[data-testid="settlement-suggestion"]')
    expect(suggestion.text()).toContain('فردا — چهارشنبه 1405/09/27')
    expect(suggestion.text()).toContain('پس‌فردا — پنج‌شنبه 1405/09/28')

    await wrapper.get('[data-testid="tomorrow-weekday-override"]').setValue('پنج‌شنبه')
    await wrapper.get('[data-testid="tomorrow-date-override"]').setValue('1405/09/27')
    await wrapper.get('[data-testid="day-after-weekday-override"]').setValue('جمعه')
    await wrapper.get('[data-testid="day-after-date-override"]').setValue('1405/09/28')
    await wrapper.get('[data-testid="market-header-message"]').setValue('پیام جدید بازار')
    await wrapper
      .get('[data-testid="entry-notice-message"]')
      .setValue('لطفا اطلاعیه ورود را تایید کنید.')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.storefrontUpdate).toHaveBeenCalledWith(
      expect.objectContaining({
        trading_schedule_enabled: true,
        trading_days: 'sat,sun,mon,tue,wed,thu,fri',
        trading_open_time: '09:00',
        trading_close_time: '17:00',
        cash_cutoff_time: '15:00',
        tomorrow_weekday_override: 'پنج‌شنبه',
        tomorrow_date_override: '1405/09/27',
        day_after_weekday_override: 'جمعه',
        day_after_date_override: '1405/09/28',
        market_header_message: 'پیام جدید بازار',
        entry_notice_message: 'لطفا اطلاعیه ورود را تایید کنید.',
      }),
    )
  })

  it('validates schedule hours, cash cutoff and Jalali dates, and resets overrides to system suggestion', async () => {
    mocks.storefrontUpdate.mockResolvedValue(makeStorefront())
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({
        trading_schedule_enabled: true,
        trading_open_time: '18:00',
        trading_close_time: '09:00',
        cash_cutoff_time: '25:99',
        tomorrow_weekday_override: 'پنج‌شنبه',
        tomorrow_date_override: '1405/09/27',
        day_after_weekday_override: 'جمعه',
        day_after_date_override: '1405/09/28',
      }),
    )
    const wrapper = await mountView()
    await selectTab(wrapper, 'برند و تنظیمات')

    expect(wrapper.get('[data-testid="trading-hours-error"]').text()).toContain(
      'ساعت شروع معاملات باید قبل از ساعت پایان باشد.',
    )
    expect(wrapper.text()).toContain('ساعت باید در قالب HH:MM باشد')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).not.toHaveBeenCalled()

    await wrapper.get('[data-testid="trading-open-time"]').setValue('09:00')
    await wrapper.get('[data-testid="trading-close-time"]').setValue('17:00')
    await wrapper.get('[data-testid="cash-cutoff-time"]').setValue('')
    expect(wrapper.find('[data-testid="trading-hours-error"]').exists()).toBe(false)

    await wrapper.get('[data-testid="tomorrow-date-override"]').setValue('bad-date')
    expect(wrapper.text()).toContain('تاریخ باید در قالب YYYY/MM/DD باشد')
    await wrapper.get('[data-testid="tomorrow-date-override"]').setValue('1405/09/27')

    await wrapper.get('[data-testid="reset-settlement-overrides"]').trigger('click')
    expect(
      (wrapper.get('[data-testid="tomorrow-weekday-override"]').element as HTMLSelectElement)
        .value,
    ).toBe('')
    expect(
      (wrapper.get('[data-testid="tomorrow-date-override"]').element as HTMLInputElement).value,
    ).toBe('')
    expect(
      (wrapper.get('[data-testid="day-after-weekday-override"]').element as HTMLSelectElement)
        .value,
    ).toBe('')
    expect(
      (wrapper.get('[data-testid="day-after-date-override"]').element as HTMLInputElement)
        .value,
    ).toBe('')

    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).toHaveBeenCalledWith(
      expect.objectContaining({
        trading_schedule_enabled: true,
        trading_open_time: '09:00',
        trading_close_time: '17:00',
        cash_cutoff_time: null,
        tomorrow_weekday_override: null,
        tomorrow_date_override: null,
        day_after_weekday_override: null,
        day_after_date_override: null,
      }),
    )
  })

  it('creates and edits per-customer custom header and entry notice messages', async () => {
    const existing = makeCustomer({
      id: 5,
      full_name: 'مریم',
      mobile_number: '09125556677',
      normalized_mobile_number: '09125556677',
      custom_market_header_message: 'هدر اختصاصی مریم',
      custom_entry_notice_message: 'اطلاعیه اختصاصی مریم',
    })
    mocks.customersGet.mockResolvedValue([existing])
    mocks.customerUpdate.mockResolvedValue({
      ...existing,
      custom_market_header_message: 'هدر جدید',
      custom_entry_notice_message: 'اطلاعیه جدید',
    })
    mocks.customerCreate.mockResolvedValue(
      makeCustomer({ id: 6, full_name: 'زهرا', normalized_mobile_number: '09127778899' }),
    )
    const wrapper = await mountView()
    await selectTab(wrapper, 'مشتریان')

    expect(wrapper.get('[data-testid="customer-custom-message-badge"]').text()).toContain(
      'پیام اختصاصی',
    )
    await wrapper.get('[data-testid="customer-edit"]').trigger('click')
    await flushPromises()

    const headerField = wrapper.get('[data-testid="customer-custom-header"]')
    const noticeField = wrapper.get('[data-testid="customer-custom-notice"]')
    expect((headerField.element as HTMLTextAreaElement).value).toBe('هدر اختصاصی مریم')
    expect((noticeField.element as HTMLTextAreaElement).value).toBe('اطلاعیه اختصاصی مریم')
    await headerField.setValue('هدر جدید')
    await noticeField.setValue('اطلاعیه جدید')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()
    expect(mocks.customerUpdate).toHaveBeenCalledWith(
      5,
      expect.objectContaining({
        custom_market_header_message: 'هدر جدید',
        custom_entry_notice_message: 'اطلاعیه جدید',
      }),
    )

    await wrapper.get('[data-testid="add-customer"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="customer-name"]').setValue('زهرا')
    await wrapper.get('[data-testid="customer-mobile"]').setValue('09127778899')
    await wrapper.get('[data-testid="customer-custom-header"]').setValue('هدر زهرا')
    await wrapper.get('[data-testid="customer-custom-notice"]').setValue('اطلاعیه زهرا')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()
    expect(mocks.customerCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        full_name: 'زهرا',
        custom_market_header_message: 'هدر زهرا',
        custom_entry_notice_message: 'اطلاعیه زهرا',
      }),
    )
  })

  it('collects optional custom messages in the invite dialog advanced section', async () => {
    mocks.customerCreate.mockResolvedValue(
      makeCustomer({ id: 7, full_name: 'نگار', normalized_mobile_number: '09124445566' }),
    )
    const wrapper = await mountView()

    await wrapper.get('[data-testid="quick-invite-customer"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="invite-customer-name"]').setValue('نگار')
    await wrapper.get('[data-testid="invite-customer-mobile"]').setValue('09124445566')
    await wrapper.get('[data-testid="invite-custom-header"]').setValue('هدر نگار')
    await wrapper.get('[data-testid="invite-custom-notice"]').setValue('اطلاعیه نگار')
    await wrapper.get('[data-testid="invite-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.customerCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        custom_market_header_message: 'هدر نگار',
        custom_entry_notice_message: 'اطلاعیه نگار',
      }),
    )
  })
  it('renders per-coin Toman commission inputs in branding, previews values and saves fresh map', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 100000, '2': 0 } }),
    )
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({ commodity_id: 1, commodity_name: 'امام', display_order: 0 }),
      makeCommodityRow({
        id: 101,
        commodity_id: 2,
        commodity_name: 'بهار',
        display_order: 1,
      }),
    ])
    mocks.storefrontUpdate.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 123456, '2': 250000 } }),
    )

    const wrapper = await mountView()
    await selectTab(wrapper, 'برند و تنظیمات')

    expect(wrapper.text()).toContain('کارمزد پیش‌فرض هر سکه (تومان)')
    const coinOne = wrapper.get('[data-testid="commission-toman-1"]')
    const coinTwo = wrapper.get('[data-testid="commission-toman-2"]')
    expect((coinOne.element as HTMLInputElement).value).toBe('100000')
    expect((coinTwo.element as HTMLInputElement).value).toBe('0')
    expect(wrapper.get('[data-testid="commission-toman-preview-1"]').text()).toContain(
      '۱۰۰٬۰۰۰ تومان',
    )

    await coinOne.setValue('۱۲۳٬۴۵۶')
    await coinTwo.setValue('250,000')
    expect(wrapper.get('[data-testid="commission-toman-preview-1"]').text()).toContain(
      '۱۲۳٬۴۵۶ تومان',
    )

    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.storefrontUpdate).toHaveBeenCalledWith(
      expect.objectContaining({
        default_commission_rate: 0,
        default_commissions_toman: { '1': 123456, '2': 250000 },
      }),
    )
  })

  it('validates per-coin Toman commission bounds and clears blank entries', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 100000 } }),
    )
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({ commodity_id: 1, commodity_name: 'امام', display_order: 0 }),
    ])
    mocks.storefrontUpdate.mockResolvedValue(makeStorefront())

    const wrapper = await mountView()
    await selectTab(wrapper, 'برند و تنظیمات')

    await wrapper.get('[data-testid="commission-toman-1"]').setValue('1.5')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="branding-commission-error"]').text()).toContain(
      'عدد صحیح',
    )

    await wrapper.get('[data-testid="commission-toman-1"]').setValue('500000001')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="branding-commission-error"]').text()).toContain(
      '۵۰۰٬۰۰۰٬۰۰۰',
    )

    await wrapper.get('[data-testid="commission-toman-1"]').setValue('')
    await wrapper.get('[data-testid="branding-submit"]').trigger('click')
    await flushPromises()
    expect(mocks.storefrontUpdate).toHaveBeenCalledWith(
      expect.objectContaining({
        default_commission_rate: 0,
        default_commissions_toman: {},
      }),
    )
  })


  it('displays and saves per-coin default_commission_toman in the commodities panel', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '2': 75000 } }),
    )
    mocks.catalog.mockResolvedValue([{ id: 1, name: 'امام' }])
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({
        commodity_id: 1,
        commodity_name: 'امام',
        default_commission_toman: 120000,
      }),
      makeCommodityRow({
        id: 101,
        commodity_id: 2,
        commodity_name: 'بهار',
        display_order: 1,
        default_commission_toman: undefined as unknown as number,
      }),
    ])
    mocks.commodityUpsert.mockImplementation(
      async (commodityId: number, payload: Record<string, unknown>) => ({
        ...makeCommodityRow({ commodity_id: commodityId }),
        id: commodityId === 1 ? 100 : 101,
        commodity_name: commodityId === 1 ? 'امام' : 'بهار',
        display_name: (payload.display_name as string | null) ?? null,
        display_order: payload.display_order as number,
        is_enabled: payload.is_enabled as boolean,
        pricing_mode: payload.pricing_mode as 'auto_market' | 'manual',
        spread_type: payload.spread_type as 'fixed_toman' | 'percent',
        buy_spread_value: payload.buy_spread_value as number,
        sell_spread_value: payload.sell_spread_value as number,
        manual_buy_price_toman: (payload.manual_buy_price_toman as number | null) ?? null,
        manual_sell_price_toman: (payload.manual_sell_price_toman as number | null) ?? null,
        min_quantity: (payload.min_quantity as number | null) ?? null,
        max_quantity: (payload.max_quantity as number | null) ?? null,
        default_commission_toman: (payload.default_commission_toman as number) ?? 0,
      }),
    )

    const wrapper = await mountView()
    await selectTab(wrapper, 'کالاها')

    const cards = wrapper.findAll('[data-testid="commodity-card"]')
    expect(cards).toHaveLength(2)
    expect(cards[0].get('.broker-commodities__meta').text()).toContain('کارمزد پیش‌فرض')
    expect(cards[0].get('.broker-commodities__meta').text()).toContain('۱۲۰٬۰۰۰ تومان')
    expect(cards[1].get('.broker-commodities__meta').text()).toContain('۷۵٬۰۰۰ تومان')

    await cards[0].get('[data-testid="commodity-edit"]').trigger('click')
    await flushPromises()
    const commissionInput = wrapper.get('[data-testid="commodity-default-commission"]')
    expect((commissionInput.element as HTMLInputElement).value).toBe('120000')

    await commissionInput.setValue('1.5')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()
    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain('عدد صحیح')

    await wrapper.get('[data-testid="commodity-default-commission"]').setValue('500000001')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()
    expect(mocks.commodityUpsert).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="commodity-form-error"]').text()).toContain(
      '۵۰۰٬۰۰۰٬۰۰۰',
    )

    await wrapper.get('[data-testid="commodity-default-commission"]').setValue('۱۲۳٬۴۵۶')
    await wrapper.get('[data-testid="commodity-save"]').trigger('click')
    await flushPromises()
    expect(mocks.commodityUpsert).toHaveBeenCalledWith(
      1,
      expect.objectContaining({ default_commission_toman: 123456 }),
    )
    expect(wrapper.get('[data-testid="commodity-card"]').text()).toContain(
      '۱۲۳٬۴۵۶ تومان',
    )
  })

  it('renders Toman order commission snapshots with legacy percent fallback', async () => {
    mocks.ordersGet.mockResolvedValue([
      makeOrder({
        id: 31,
        order_public_id: 'ORD-31',
        commission_rate_snapshot: 0,
        commission_amount_toman_snapshot: 0,
      }),
      makeOrder({
        id: 32,
        order_public_id: 'ORD-32',
        commission_rate_snapshot: 0,
        commission_amount_toman_snapshot: 100000,
      }),
      makeOrder({
        id: 33,
        order_public_id: 'ORD-33',
        commission_rate_snapshot: 0.5,
        commission_amount_toman_snapshot: 0,
      }),
    ])
    const wrapper = await mountView()
    await selectTab(wrapper, 'سفارش')

    const card31 = wrapper.get('[data-order-id="31"]')
    const card32 = wrapper.get('[data-order-id="32"]')
    const card33 = wrapper.get('[data-order-id="33"]')
    expect(card31.get('[data-testid="order-commission"]').text()).toBe('۰ تومان')
    expect(card32.get('[data-testid="order-commission"]').text()).toBe('۱۰۰٬۰۰۰ تومان')
    expect(card33.get('[data-testid="order-commission"]').text()).toContain('٪')
    expect(card33.get('[data-testid="order-commission"]').text()).not.toContain('تومان')
  })


  it('shows per-coin Toman customer commissions, legacy fallback and saves overrides', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 100000, '2': 50000 } }),
    )
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({ commodity_id: 1, commodity_name: 'امام', display_order: 0 }),
      makeCommodityRow({
        id: 101,
        commodity_id: 2,
        commodity_name: 'بهار',
        display_order: 1,
      }),
    ])
    const customer = makeCustomer({
      id: 7,
      full_name: 'امیر',
      commodity_commissions_toman: { '1': 200000, '2': 0 },
    })
    const legacyCustomer = makeCustomer({
      id: 8,
      full_name: 'سارا',
      normalized_mobile_number: '09121112233',
      commission_rate: 1.5,
      commodity_commissions_toman: {},
    })
    mocks.customersGet.mockResolvedValue([customer, legacyCustomer])
    mocks.customerUpdate.mockResolvedValue({
      ...customer,
      commodity_commissions_toman: { '2': 0 },
    })
    mocks.customerCreate.mockResolvedValue(
      makeCustomer({ id: 9, full_name: 'زهرا', normalized_mobile_number: '09127778899' }),
    )

    const wrapper = await mountView()
    await selectTab(wrapper, 'مشتریان')

    const cards = wrapper.findAll('[data-testid="customer-card"]')
    expect(cards).toHaveLength(2)
    const firstSummary = cards[0].get('[data-testid="customer-commission-summary"]').text()
    expect(firstSummary).toContain('امام: ۲۰۰٬۰۰۰ تومان')
    expect(firstSummary).toContain('بهار: ۰ تومان')
    const legacySummary = cards[1].get('[data-testid="customer-commission-summary"]').text()
    expect(legacySummary).toContain('٪')
    expect(legacySummary).not.toContain('تومان')

    await cards[0].get('[data-testid="customer-edit"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('خالی = پیش‌فرض سکه؛ برای کارمزد صفر عدد ۰ وارد کنید')
    const coinOne = wrapper.get('[data-testid="customer-commission-1"]')
    const coinTwo = wrapper.get('[data-testid="customer-commission-2"]')
    expect((coinOne.element as HTMLInputElement).value).toBe('200000')
    expect((coinTwo.element as HTMLInputElement).value).toBe('0')
    expect(coinTwo.attributes('placeholder')).toContain('پیش‌فرض: ۵۰٬۰۰۰ تومان')

    await coinOne.setValue('1.5')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()
    expect(mocks.customerUpdate).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="customer-form-error"]').text()).toContain('عدد صحیح')

    await wrapper.get('[data-testid="customer-commission-1"]').setValue('')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()
    expect(mocks.customerUpdate).toHaveBeenCalledWith(
      7,
      expect.objectContaining({
        commission_rate: null,
        commodity_commissions_toman: { '2': 0 },
      }),
    )

    await wrapper.get('[data-testid="add-customer"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="customer-name"]').setValue('زهرا')
    await wrapper.get('[data-testid="customer-mobile"]').setValue('09127778899')
    await wrapper.get('[data-testid="customer-commission-1"]').setValue('100000')
    await wrapper.get('[data-testid="customer-save"]').trigger('click')
    await flushPromises()
    expect(mocks.customerCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        full_name: 'زهرا',
        commission_rate: null,
        commodity_commissions_toman: { '1': 100000 },
      }),
    )
  })


  it('collects per-coin Toman commissions in the invite dialog and keeps explicit zero', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 100000, '2': 50000 } }),
    )
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({ commodity_id: 1, commodity_name: 'امام', display_order: 0 }),
      makeCommodityRow({
        id: 101,
        commodity_id: 2,
        commodity_name: 'بهار',
        display_order: 1,
      }),
    ])
    mocks.customerCreate.mockResolvedValue(
      makeCustomer({ id: 7, full_name: 'نگار', normalized_mobile_number: '09124445566' }),
    )
    const wrapper = await mountView()

    await wrapper.get('[data-testid="quick-invite-customer"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('کارمزد اختصاصی هر سکه (تومان)')
    await wrapper.get('[data-testid="invite-customer-name"]').setValue('نگار')
    await wrapper.get('[data-testid="invite-customer-mobile"]').setValue('09124445566')
    const coinOne = wrapper.get('[data-testid="invite-customer-commission-1"]')
    const coinTwo = wrapper.get('[data-testid="invite-customer-commission-2"]')
    expect(coinTwo.attributes('placeholder')).toContain('پیش‌فرض: ۵۰٬۰۰۰ تومان')
    await coinOne.setValue('۰')
    await coinTwo.setValue('150,000')
    await wrapper.get('[data-testid="invite-submit"]').trigger('click')
    await flushPromises()

    expect(mocks.customerCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        commission_rate: null,
        commodity_commissions_toman: { '1': 0, '2': 150000 },
      }),
    )
  })

  it('polls console chat every 4 seconds, merges new messages without flicker, pauses when hidden, syncs on visibility and reconnect, and clears the timer on unmount', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    let visibility: DocumentVisibilityState = 'visible'
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => visibility,
    })
    try {
      mocks.threads.mockResolvedValue([
        makeThread({ customer_id: 1, customer_name: 'علی', unread_count: 1 }),
        makeThread({
          customer_id: 2,
          customer_name: 'سارا',
          mobile_number: '09121112233',
          last_message_text: 'سلام سارا',
          unread_count: 0,
        }),
      ])
      mocks.messages.mockResolvedValue([
        makeMessage({ id: 1, broker_customer_id: 1, text: 'سلام اولیه' }),
      ])

      const wrapper = await mountView()
      await selectTab(wrapper, 'فیش و چت')
      await wrapper.get('[data-testid="chat-thread"][data-customer-id="1"]').trigger('click')
      await flushPromises()
      expect(wrapper.findAll('[data-testid="chat-message"]')).toHaveLength(1)

      mocks.threads.mockResolvedValue([
        makeThread({ customer_id: 1, customer_name: 'علی', unread_count: 0 }),
        makeThread({
          customer_id: 2,
          customer_name: 'سارا',
          mobile_number: '09121112233',
          last_message_text: 'پیام تازه سارا',
          unread_count: 2,
        }),
      ])
      mocks.messages.mockResolvedValue([
        makeMessage({ id: 1, broker_customer_id: 1, text: 'سلام اولیه' }),
        makeMessage({ id: 2, broker_customer_id: 1, text: 'پیام تازه مشتری' }),
      ])

      vi.advanceTimersByTime(4000)
      await flushPromises()

      const renderedMessages = wrapper.findAll('[data-testid="chat-message"]')
      expect(renderedMessages).toHaveLength(2)
      expect(renderedMessages[0].text()).toContain('سلام اولیه')
      expect(renderedMessages[1].text()).toContain('پیام تازه مشتری')
      expect(wrapper.text()).not.toContain('در حال دریافت پیام‌ها')
      const saraThread = wrapper.get('[data-testid="chat-thread"][data-customer-id="2"]')
      expect(saraThread.get('[data-testid="chat-thread-unread"]').text()).toContain('۲')

      visibility = 'hidden'
      mocks.threads.mockClear()
      mocks.messages.mockClear()
      vi.advanceTimersByTime(4000)
      await flushPromises()
      expect(mocks.threads).not.toHaveBeenCalled()
      expect(mocks.messages).not.toHaveBeenCalled()

      visibility = 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
      await flushPromises()
      expect(mocks.threads).toHaveBeenCalledTimes(1)
      expect(mocks.messages).toHaveBeenCalledTimes(1)

      mocks.threads.mockClear()
      mocks.messages.mockClear()
      mocks.messages.mockResolvedValue([
        makeMessage({ id: 1, broker_customer_id: 1, text: 'سلام اولیه' }),
        makeMessage({ id: 2, broker_customer_id: 1, text: 'پیام تازه مشتری' }),
        makeMessage({ id: 3, broker_customer_id: 1, text: 'پیام پس از اتصال' }),
      ])
      mocks.wsListeners['ws:reconnect']?.({})
      await flushPromises()
      expect(mocks.messages).toHaveBeenCalledTimes(1)
      expect(wrapper.text()).toContain('پیام پس از اتصال')

      expect(vi.getTimerCount()).toBeGreaterThan(0)
      wrapper.unmount()
      expect(vi.getTimerCount()).toBe(0)
      mocks.threads.mockClear()
      mocks.messages.mockClear()
      vi.advanceTimersByTime(12000)
      await flushPromises()
      expect(mocks.threads).not.toHaveBeenCalled()
      expect(mocks.messages).not.toHaveBeenCalled()
    } finally {
      delete (document as any).visibilityState
      vi.useRealTimers()
    }
  })

  it('renders invite commission inputs outside the collapsed advanced details', async () => {
    mocks.storefrontGet.mockResolvedValue(
      makeStorefront({ default_commissions_toman: { '1': 100000 } }),
    )
    mocks.commoditiesGet.mockResolvedValue([
      makeCommodityRow({ commodity_id: 1, commodity_name: 'امام', display_order: 0 }),
    ])
    const wrapper = await mountView()

    await wrapper.get('[data-testid="quick-invite-customer"]').trigger('click')
    await flushPromises()

    const commissionSection = wrapper.get('[data-testid="invite-commission-section"]')
    expect(commissionSection.element.closest('details')).toBeNull()
    const details = wrapper.get('details.broker-invite__advanced')
    expect(details.element.contains(commissionSection.element)).toBe(false)
    expect(details.find('[data-testid="invite-customer-commission-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="invite-customer-commission-1"]').exists()).toBe(true)

    expect(details.find('[data-testid="invite-customer-min-quantity"]').exists()).toBe(true)
    expect(details.find('[data-testid="invite-customer-notes"]').exists()).toBe(true)
    expect(details.find('[data-testid="invite-custom-header"]').exists()).toBe(true)
    expect(details.find('[data-testid="invite-custom-notice"]').exists()).toBe(true)
  })

  it('marks legacy percent customer commissions with قدیمی without Toman and loads the thumb logo once', async () => {
    mocks.storefrontGet.mockResolvedValue(makeStorefront({ has_logo: true, version_id: 5 }))
    mocks.customersGet.mockResolvedValue([
      makeCustomer({
        id: 8,
        full_name: 'سارا',
        normalized_mobile_number: '09121112233',
        commission_rate: 1.5,
        commodity_commissions_toman: {},
      }),
    ])

    const wrapper = await mountView()

    expect(mocks.media).toHaveBeenCalledTimes(1)
    expect(mocks.media).toHaveBeenCalledWith(
      '/api/broker-console/storefront/logo?v=5&variant=thumb',
      expect.anything(),
    )

    await selectTab(wrapper, 'برند و تنظیمات')
    expect(mocks.media).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="logo-preview"]').attributes('src')).toBe('blob:media')

    await selectTab(wrapper, 'مشتریان')
    const legacySummary = wrapper.get('[data-testid="customer-commission-summary"]').text()
    expect(legacySummary).toContain('٪')
    expect(legacySummary).toContain('قدیمی')
    expect(legacySummary).not.toContain('تومان')
  })
})

