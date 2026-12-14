import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import BrokerStorefrontView from './BrokerStorefrontView.vue'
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
    is_trading_open: true,
    order_approval_mode: 'manual_approval',
    order_timeout_seconds: 120,
    default_commission_rate: 0,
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
    min_trade_quantity: null,
    max_trade_quantity: null,
    max_daily_trades: null,
    is_active: true,
    trading_restricted_until: null,
    notes: null,
    created_at: new Date().toISOString(),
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
  const tab = wrapper.findAll('.ui-tabs__tab').find((node) => node.text().includes(label))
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
    expect(wrapper.get('.ui-tabs').text()).toContain('فیش و چت (۲)')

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
})

