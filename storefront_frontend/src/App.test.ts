import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getPublicBootstrap: vi.fn(),
  getMe: vi.fn(),
  getPrices: vi.fn(),
  getOrders: vi.fn(),
  createOrder: vi.fn(),
  getChatMessages: vi.fn(),
  sendChatMessage: vi.fn(),
  fetchAuthenticatedReceiptBlobUrl: vi.fn(),
  configureStorefrontApi: vi.fn(),
  readInjectedBootstrap: vi.fn(),
  bootstrapToPublicInfo: vi.fn((payload: { storefront: Record<string, unknown>; base_url: string }) => ({
    ...payload.storefront,
    full_url: payload.base_url,
    manifest_url: '/manifest.webmanifest',
  })),
  hasSession: vi.fn(),
  getAccessToken: vi.fn(),
  getRefreshToken: vi.fn(),
  setSessionTokens: vi.fn(),
  clearSessionTokens: vi.fn(),
  refreshAccessToken: vi.fn(),
  logout: vi.fn(),
  isPriceChangedError: vi.fn(
    (error: unknown) =>
      typeof error === 'object' &&
      error !== null &&
      (error as { code?: string }).code === 'price_changed',
  ),
}))

const ws = vi.hoisted(() => ({ instances: [] as Array<{ options: Record<string, any> }> }))

vi.mock('./services/storefrontApi', () => {
  class StorefrontApiError extends Error {
    status: number
    detail: string
    code: string | null

    constructor(status: number, detail: string, code: string | null = null) {
      super(detail)
      this.name = 'StorefrontApiError'
      this.status = status
      this.detail = detail
      this.code = code
    }
  }
  return { ...api, StorefrontApiError }
})

vi.mock('./services/storefrontWs', () => {
  class FakeStorefrontWsClient {
    options: Record<string, any>
    connect = vi.fn()
    disconnect = vi.fn()

    constructor(options: Record<string, any>) {
      this.options = options
      ws.instances.push(this)
    }
  }
  return {
    StorefrontWsClient: FakeStorefrontWsClient,
    buildStorefrontWsUrl: (token: string) => `ws://test/${token}`,
  }
})

import App from './App.vue'
import { StorefrontApiError } from './services/storefrontApi'

const publicInfo = {
  id: 1,
  subdomain: 'ali-gold',
  full_url: 'https://ali-gold.storefront.test',
  brand_name: 'طلای علی',
  primary_color: '#8C5A00',
  contact_phone: '02188880000',
  contact_address: 'تهران، خیابان ولیعصر',
  welcome_note: 'خوش آمدید',
  is_trading_open: true,
  order_approval_mode: 'manual_approval',
  order_timeout_seconds: 60,
  version_id: 3,
  has_logo: false,
  logo_url: null,
  icon_192_url: null,
  icon_512_url: null,
  manifest_url: '/manifest.webmanifest',
}

const customerFixture = {
  id: 7,
  storefront_id: 1,
  full_name: 'مشتری نمونه',
  mobile_number: '09120000007',
  commission_rate: 0.5,
  effective_commission_rate: 0.5,
  min_trade_quantity: 1,
  max_trade_quantity: 10,
  max_daily_trades: 5,
  is_active: true,
  trading_restricted_until: null,
  last_login_at: null,
}

const board = {
  is_trading_open: true,
  generated_at: '2026-12-14T12:00:00+00:00',
  items: [
    {
      commodity_id: 9,
      display_name: 'طلای ۱۸ عیار',
      commodity_name: 'طلای ۱۸',
      buy_price_toman: 10_000_000,
      sell_price_toman: 9_900_000,
      buy_available: true,
      sell_available: true,
      pricing_source: 'market_offers',
      min_quantity: 1,
      max_quantity: 5,
    },
  ],
}

const chatMessage = {
  id: 42,
  storefront_id: 1,
  broker_customer_id: 7,
  sender_role: 'broker',
  related_order_id: null,
  text: 'فیش شما تأیید شد.',
  receipt_file_id: null,
  receipt_mime_type: null,
  receipt_size_bytes: null,
  is_read_by_broker: true,
  is_read_by_customer: false,
  created_at: '2026-12-14T12:00:00+00:00',
}

const originalLocation = window.location
let wrapper: VueWrapper | null = null

function setHostname(hostname: string): void {
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: { ...originalLocation, hostname, host: hostname },
  })
}

function restoreHostname(): void {
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: originalLocation,
  })
}

beforeEach(() => {
  Object.values(api).forEach((mock) => {
    if (vi.isMockFunction(mock)) mock.mockReset()
  })
  ws.instances.length = 0
  localStorage.clear()
  api.readInjectedBootstrap.mockReturnValue(null)
  api.hasSession.mockReturnValue(false)
  api.getAccessToken.mockReturnValue(null)
  api.getRefreshToken.mockReturnValue(null)
  api.refreshAccessToken.mockResolvedValue(null)
  api.logout.mockResolvedValue(undefined)
  api.getPrices.mockResolvedValue(board)
  api.getOrders.mockResolvedValue([])
  api.getChatMessages.mockResolvedValue([])
  vi.stubGlobal(
    'WebSocket',
    class {
      close(): void {}
    },
  )
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  restoreHostname()
  vi.unstubAllGlobals()
})

describe('App boot states', () => {
  it('shows the apex landing on a bare base domain when bootstrap is 404', async () => {
    api.getPublicBootstrap.mockRejectedValue(
      new StorefrontApiError(404, 'وب‌اپ اختصاصی یافت نشد.', 'storefront_not_found'),
    )

    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('تالاهاب')
    expect(wrapper.text()).toContain('زیرمجموعهٔ آن مجموعه را در مرورگر باز کنید')
    expect(wrapper.find('.sf-app').exists()).toBe(false)
  })

  it('shows the not-found screen for an unknown subdomain host', async () => {
    setHostname('nobody.storefront.test')
    api.getPublicBootstrap.mockRejectedValue(
      new StorefrontApiError(404, 'وب‌اپ اختصاصی یافت نشد.', 'storefront_not_found'),
    )

    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('وب‌اپ مورد نظر یافت نشد')
  })

  it('shows the suspended screen for a 503 tenant', async () => {
    api.getPublicBootstrap.mockRejectedValue(
      new StorefrontApiError(503, 'این وب‌اپ در حال حاضر غیرفعال است.', 'storefront_suspended'),
    )

    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('وب‌اپ موقتاً غیرفعال است')
  })

  it('renders the OTP login view with tenant branding when no session exists', async () => {
    api.getPublicBootstrap.mockResolvedValue(publicInfo)

    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('طلای علی')
    expect(wrapper.text()).toContain('خوش آمدید')
    expect(wrapper.text()).toContain('ارسال کد ورود')
    expect(wrapper.find('.sf-bottom-nav').exists()).toBe(false)
  })
})

describe('App authenticated lifecycle', () => {
  beforeEach(() => {
    api.getPublicBootstrap.mockResolvedValue(publicInfo)
    api.hasSession.mockReturnValue(true)
    api.getAccessToken.mockReturnValue('access-token')
    api.getMe.mockResolvedValue(customerFixture)
  })

  it('restores the session, loads the price board and connects realtime', async () => {
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('طلای ۱۸ عیار')
    expect(wrapper.text()).toContain('خرید از بنکدار')
    expect(wrapper.text()).toContain('میز معاملات باز است')
    expect(api.getPrices).toHaveBeenCalled()
    expect(ws.instances).toHaveLength(1)
    expect(ws.instances[0].options.getToken()).toBe('access-token')
  })

  it('navigates between tabs and flags unread chat messages when off the chat tab', async () => {
    wrapper = mount(App)
    await flushPromises()

    expect(api.getChatMessages).not.toHaveBeenCalled()

    const navButtons = wrapper.findAll('.sf-nav-item')
    expect(navButtons.length).toBe(4)
    await navButtons[1].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('تاریخچه سفارش‌ها')

    const connection = ws.instances[0]
    connection.options.onEvent({
      event: 'broker_storefront:chat_message',
      data: { ...chatMessage, id: 41, sender_role: 'customer', text: 'پیام مشتری' },
    })
    await flushPromises()
    expect(wrapper.find('.sf-nav-item__dot').exists()).toBe(false)

    connection.options.onEvent({
      event: 'broker_storefront:chat_message',
      data: chatMessage,
    })
    await flushPromises()
    expect(wrapper.find('.sf-nav-item__dot').exists()).toBe(true)

    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.sf-nav-item__dot').exists()).toBe(false)
    expect(wrapper.text()).toContain('فیش شما تأیید شد.')
  })

  it('refreshes prices on board_updated realtime events', async () => {
    wrapper = mount(App)
    await flushPromises()
    api.getPrices.mockClear()

    ws.instances[0].options.onEvent({
      event: 'broker_storefront:board_updated',
      data: {},
    })
    await flushPromises()

    expect(api.getPrices).toHaveBeenCalledTimes(1)
  })

  it('falls back to the login view when session restore is rejected', async () => {
    api.getMe.mockRejectedValue(
      new StorefrontApiError(401, 'نشست شما معتبر نیست.', 'invalid_storefront_token'),
    )

    wrapper = mount(App)
    await flushPromises()

    expect(api.clearSessionTokens).toHaveBeenCalled()
    expect(wrapper.text()).toContain('ارسال کد ورود')
  })

  it('hydrates synchronously from injected bootstrap without flashing an error screen', async () => {
    api.hasSession.mockReturnValue(false)
    api.readInjectedBootstrap.mockReturnValue({
      storefront: publicInfo,
      base_url: publicInfo.full_url,
    })
    api.getPublicBootstrap.mockImplementation(() => new Promise(() => {}))

    wrapper = mount(App)
    expect(wrapper.text()).toContain('طلای علی')
    expect(wrapper.text()).not.toContain('اتصال برقرار نشد')
  })

  it('handles partial broker_storefront:order_expired WS payloads in history', async () => {
    api.getOrders.mockResolvedValue([
      {
        id: 91,
        order_public_id: 'ORD-91',
        storefront_id: 1,
        commodity_id: 9,
        commodity_name_snapshot: 'طلای ۱۸ عیار',
        side: 'buy',
        quantity: 1,
        base_reference_price_toman: 10_000_000,
        quoted_price_toman: 10_000_000,
        commission_rate_snapshot: 0.5,
        total_amount_toman: 10_000_000,
        status: 'pending',
        customer_note: null,
        rejection_reason: null,
        expires_at: new Date(Date.now() + 30_000).toISOString(),
        decided_at: null,
        created_at: new Date().toISOString(),
        version_id: 1,
      },
    ])
    wrapper = mount(App)
    await flushPromises()

    await wrapper.findAll('.sf-nav-item')[1].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('در انتظار تأیید')

    ws.instances[0].options.onEvent({
      event: 'broker_storefront:order_expired',
      data: {
        order_id: 91,
        order_public_id: 'ORD-91',
        status: 'expired',
        decided_at: '2026-12-14T12:05:00+00:00',
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('منقضی')
  })

  it('supports order price_changed requotes with idempotency key regeneration', async () => {
    const updatedBoard = {
      ...board,
      items: [{ ...board.items[0], buy_price_toman: 10_200_000 }],
    }
    api.createOrder
      .mockRejectedValueOnce(new StorefrontApiError(409, 'قیمت تغییر کرده است', 'price_changed'))
      .mockResolvedValueOnce({
        id: 101,
        order_public_id: 'ORD-101',
        storefront_id: 1,
        commodity_id: 9,
        commodity_name_snapshot: 'طلای ۱۸ عیار',
        side: 'buy',
        quantity: 1,
        base_reference_price_toman: 10_200_000,
        quoted_price_toman: 10_200_000,
        commission_rate_snapshot: 0.5,
        total_amount_toman: 10_200_000,
        status: 'pending',
        customer_note: null,
        rejection_reason: null,
        expires_at: new Date(Date.now() + 60_000).toISOString(),
        decided_at: null,
        created_at: new Date().toISOString(),
        version_id: 1,
      })

    wrapper = mount(App)
    await flushPromises()

    await wrapper.find('.sf-btn--buy').trigger('click')
    await flushPromises()

    api.getPrices.mockResolvedValueOnce(updatedBoard)
    await wrapper.get('#sf-order-quantity').setValue('1')
    await wrapper.get('.sf-modal form').trigger('submit.prevent')
    await flushPromises()

    expect(api.createOrder).toHaveBeenCalledTimes(1)
    const firstKey = api.createOrder.mock.calls[0][0].idempotency_key
    expect(wrapper.text()).toContain('قیمت تغییر کرده است')

    const confirmBtn = wrapper
      .findAll('.sf-modal button')
      .find((button) => button.text().includes('تأیید قیمت جدید'))
    expect(confirmBtn).toBeTruthy()
    await confirmBtn!.trigger('click')
    await flushPromises()

    expect(api.createOrder).toHaveBeenCalledTimes(2)
    const secondPayload = api.createOrder.mock.calls[1][0]
    expect(secondPayload.expected_price_toman).toBe(10_200_000)
    expect(secondPayload.idempotency_key).not.toBe(firstKey)
    expect(wrapper.text()).toContain('ORD-101')
  })

  it('captures beforeinstallprompt at root and revokes late receipt URL on unmount', async () => {
    const revokeSpy = vi.fn()
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: revokeSpy })
    let resolveReceipt!: (url: string) => void
    api.fetchAuthenticatedReceiptBlobUrl.mockImplementation(
      () =>
        new Promise<string>((resolve) => {
          resolveReceipt = resolve
        }),
    )
    api.getChatMessages.mockResolvedValue([
      { ...chatMessage, id: 88, receipt_file_id: 'rcpt-late', text: null },
    ])

    wrapper = mount(App)
    await flushPromises()

    const promptEvent = Object.assign(new Event('beforeinstallprompt'), {
      prompt: vi.fn().mockResolvedValue(undefined),
      userChoice: Promise.resolve({ outcome: 'accepted' }),
    })
    window.dispatchEvent(promptEvent)

    await wrapper.findAll('.sf-nav-item')[3].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('نصب وب‌اپ')

    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()

    wrapper.unmount()
    wrapper = null
    resolveReceipt('blob:late-receipt')
    await flushPromises()

    expect(revokeSpy).toHaveBeenCalledWith('blob:late-receipt')
  })
})

