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
import {
  STOREFRONT_PWA_DISMISSED_KEY,
  STOREFRONT_PWA_DISMISS_TTL_MS,
  __resetStorefrontPwaInstallForTests,
} from './utils/pwaInstall'

const entryNoticeFixture = {
  message: 'امروز معاملات نقدی تا ساعت ۱۲ ادامه دارد.',
  tomorrow: { weekday: 'شنبه', jalali_date: '1405/09/28', label: 'فردا — شنبه 1405/09/28' },
  day_after: { weekday: 'یکشنبه', jalali_date: '1405/09/29', label: 'پس‌فردا — یکشنبه 1405/09/29' },
  cash_cutoff_time: '12:00',
  cash_visible: true,
  notice_version_hash: 'hash-v1',
}

const tradingStatusFixture = {
  is_open: true,
  manual_is_open: true,
  schedule_enabled: false,
  trading_days: ['sat', 'sun', 'mon', 'tue', 'wed', 'thu'],
  trading_open_time: null,
  trading_close_time: null,
  reason_code: null,
  reason_label_fa: 'معاملات باز است.',
}

const settlementCalendarFixture = {
  cash_visible: true,
  cash_cutoff_time: '12:00',
  effective_tomorrow: {
    weekday: 'شنبه',
    jalali_date: '1405/09/28',
    label: 'فردا — شنبه 1405/09/28',
  },
  effective_day_after: {
    weekday: 'یکشنبه',
    jalali_date: '1405/09/29',
    label: 'پس‌فردا — یکشنبه 1405/09/29',
  },
}

function boardRow(
  settlementType: 'cash' | 'tomorrow' | 'day_after',
  title: string,
  buyPrice: number,
  sellPrice: number,
  weekday: string | null = null,
  jalaliDate: string | null = null,
) {
  return {
    settlement_type: settlementType,
    title,
    weekday,
    jalali_date: jalaliDate,
    label: weekday ? `${title} — ${weekday} ${jalaliDate}` : title,
    buy_price_toman: buyPrice,
    sell_price_toman: sellPrice,
    buy_available: true,
    sell_available: true,
    pricing_source: 'market_offers',
    pricing_regime: 'normal',
  }
}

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
  trading_status: tradingStatusFixture,
  settlement_calendar: settlementCalendarFixture,
  market_header_message: null,
  entry_notice: entryNoticeFixture,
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
  min_trade_quantity: 1,
  max_trade_quantity: 10,
  max_daily_trades: 5,
  is_active: true,
  trading_restricted_until: null,
  last_login_at: null,
  market_header_message: null,
  entry_notice: entryNoticeFixture,
}

const board = {
  is_trading_open: true,
  trading_status: tradingStatusFixture,
  settlement_calendar: settlementCalendarFixture,
  refresh_interval_seconds: 60,
  market_header_message: null,
  entry_notice: entryNoticeFixture,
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
      rows: [
        boardRow('cash', 'نقد', 10_000_000, 9_900_000),
        boardRow('tomorrow', 'فردا', 10_100_000, 10_000_000, 'شنبه', '1405/09/28'),
        boardRow('day_after', 'پس‌فردا', 10_200_000, 10_100_000, 'یکشنبه', '1405/09/29'),
      ],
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

async function confirmEntryNotice(target: VueWrapper): Promise<void> {
  const button = target.find('[data-testid="entry-notice-confirm"]')
  if (button.exists()) {
    await button.trigger('click')
    await flushPromises()
  }
}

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

const NAV_KEYS = [
  'userAgent',
  'platform',
  'maxTouchPoints',
  'userAgentData',
  'standalone',
  'clipboard',
] as const
const originalNavigatorDescriptors = new Map<string, PropertyDescriptor | undefined>()
for (const key of NAV_KEYS) {
  originalNavigatorDescriptors.set(key, Object.getOwnPropertyDescriptor(navigator, key))
}
const originalMatchMedia = Object.getOwnPropertyDescriptor(window, 'matchMedia')
let standaloneMatches = false

function setNavigator(overrides: Partial<Record<(typeof NAV_KEYS)[number], unknown>>): void {
  for (const key of NAV_KEYS) {
    if (Object.prototype.hasOwnProperty.call(overrides, key)) {
      Object.defineProperty(navigator, key, { configurable: true, value: overrides[key] })
    } else {
      const descriptor = Object.getOwnPropertyDescriptor(navigator, key)
      if (descriptor) delete (navigator as unknown as Record<string, unknown>)[key]
    }
  }
}

function resetNavigator(): void {
  for (const key of NAV_KEYS) {
    const original = originalNavigatorDescriptors.get(key)
    if (original) {
      Object.defineProperty(navigator, key, original)
    } else {
      const descriptor = Object.getOwnPropertyDescriptor(navigator, key)
      if (descriptor) delete (navigator as unknown as Record<string, unknown>)[key]
    }
  }
}

const IPHONE_SAFARI_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1'
const IPHONE_CRIOS_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/120.0.6099.119 Mobile/15E148 Safari/604.1'
const ANDROID_CHROME_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'
const ANDROID_SAMSUNG_UA =
  'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36'

beforeEach(() => {
  Object.values(api).forEach((mock) => {
    if (vi.isMockFunction(mock)) mock.mockReset()
  })
  ws.instances.length = 0
  localStorage.clear()
  standaloneMatches = false
  resetNavigator()
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: vi.fn((query: string) => ({
      matches: query === '(display-mode: standalone)' ? standaloneMatches : false,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    })),
  })
  __resetStorefrontPwaInstallForTests()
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
  localStorage.clear()
  restoreHostname()
  resetNavigator()
  if (originalMatchMedia) {
    Object.defineProperty(window, 'matchMedia', originalMatchMedia)
  } else {
    delete (window as unknown as Record<string, unknown>).matchMedia
  }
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
    api.getPublicBootstrap.mockResolvedValue({
      ...publicInfo,
      logo_url: '/api/storefront/public/logo?v=3',
      icon_192_url: '/api/storefront/public/icon-192.png?v=3',
    })

    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.text()).toContain('طلای علی')
    expect(wrapper.text()).toContain('خوش آمدید')
    expect(wrapper.text()).toContain('ارسال کد ورود')
    expect(wrapper.find('.sf-bottom-nav').exists()).toBe(false)
    const heroLogo = wrapper.find('.sf-card .sf-brand__logo--hero img')
    expect(heroLogo.exists()).toBe(true)
    await heroLogo.trigger('error')
    await flushPromises()
    expect(wrapper.get('.sf-card .sf-brand__logo--hero').text()).toBe('ط')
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
    await confirmEntryNotice(wrapper)

    expect(wrapper.text()).toContain('طلای ۱۸ عیار')
    expect(wrapper.text()).toContain('بخرید')
    expect(wrapper.text()).toContain('بفروشید')
    expect(wrapper.text()).toContain('میز معاملات باز است')
    expect(api.getPrices).toHaveBeenCalled()
    expect(ws.instances).toHaveLength(1)
    expect(ws.instances[0].options.getToken()).toBe('access-token')
  })

  it('navigates between tabs and flags unread chat messages when off the chat tab', async () => {
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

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
    expect(wrapper.text()).toContain('ارسال کد ورود')
    expect(wrapper.text()).not.toContain('در حال برقراری نشست')
    expect(wrapper.text()).not.toContain('اتصال برقرار نشد')
    await flushPromises()
    expect(api.getPublicBootstrap).not.toHaveBeenCalled()
  })

  it('runs getMe, prices, and orders in parallel on injected bootstrap and clears state on 401', async () => {
    api.hasSession.mockReturnValue(true)
    api.readInjectedBootstrap.mockReturnValue({
      storefront: publicInfo,
      base_url: publicInfo.full_url,
    })
    let resolvePrices!: (value: typeof board) => void
    let rejectMe!: (err: unknown) => void
    api.getPrices.mockImplementation(
      () =>
        new Promise<typeof board>((resolve) => {
          resolvePrices = resolve
        }),
    )
    api.getMe.mockImplementation(
      () =>
        new Promise((_, reject) => {
          rejectMe = reject
        }),
    )

    wrapper = mount(App)
    await flushPromises()

    expect(api.getPublicBootstrap).not.toHaveBeenCalled()
    expect(api.getMe).toHaveBeenCalledTimes(1)
    expect(api.getPrices).toHaveBeenCalledTimes(1)
    expect(api.getOrders).toHaveBeenCalledTimes(1)

    rejectMe(new StorefrontApiError(401, 'نشست نامعتبر است.', 'invalid_storefront_token'))
    await flushPromises()
    resolvePrices(board)
    await flushPromises()

    expect(api.clearSessionTokens).toHaveBeenCalled()
    expect(wrapper.text()).toContain('ارسال کد ورود')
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
        quoted_price_toman: 10_000_000,
        settlement_type: 'cash',
        settlement_label_snapshot: 'نقد',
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
    await confirmEntryNotice(wrapper)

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
      items: [
        {
          ...board.items[0],
          buy_price_toman: 10_200_000,
          rows: board.items[0].rows.map((row) =>
            row.settlement_type === 'cash'
              ? { ...row, buy_price_toman: 10_200_000 }
              : row,
          ),
        },
      ],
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
        quoted_price_toman: 10_200_000,
        settlement_type: 'cash',
        settlement_label_snapshot: 'نقد',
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
    await confirmEntryNotice(wrapper)

    await wrapper.find('[data-testid="price-buy-9-cash"]').trigger('click')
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
    await confirmEntryNotice(wrapper)

    const promptEvent = Object.assign(new Event('beforeinstallprompt'), {
      prompt: vi.fn().mockResolvedValue(undefined),
      userChoice: Promise.resolve({ outcome: 'accepted' }),
    })
    window.dispatchEvent(promptEvent)

    await wrapper.findAll('.sf-nav-item')[3].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('نصب اپلیکیشن')

    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()

    wrapper.unmount()
    wrapper = null
    resolveReceipt('blob:late-receipt')
    await flushPromises()

    expect(revokeSpy).toHaveBeenCalledWith('blob:late-receipt')
  })
})

describe('Entry notice gate and settlement board', () => {
  beforeEach(() => {
    api.getPublicBootstrap.mockResolvedValue(publicInfo)
    api.hasSession.mockReturnValue(true)
    api.getAccessToken.mockReturnValue('access-token')
    api.getMe.mockResolvedValue(customerFixture)
  })

  it('blocks the price board behind the entry notice until confirmed and ignores backdrop/Escape', async () => {
    const customNotice = {
      ...entryNoticeFixture,
      message: 'سطر اول اطلاعیه\n<b>خبر مهم</b>',
    }
    api.getPrices.mockResolvedValue({ ...board, entry_notice: customNotice })

    wrapper = mount(App)
    await flushPromises()

    const modal = wrapper.find('[data-testid="entry-notice-modal"]')
    expect(modal.exists()).toBe(true)
    expect(modal.attributes('role')).toBe('alertdialog')
    expect(modal.attributes('aria-modal')).toBe('true')
    expect(wrapper.find('.sf-board-grid').exists()).toBe(false)
    expect(wrapper.find('[data-testid="price-buy-9-cash"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('طلای ۱۸ عیار')

    expect(wrapper.get('[data-testid="entry-notice-tomorrow"]').text()).toContain('شنبه')
    expect(wrapper.get('[data-testid="entry-notice-tomorrow"]').text()).toContain('1405/09/28')
    expect(wrapper.get('[data-testid="entry-notice-day-after"]').text()).toContain('یکشنبه')
    expect(wrapper.get('[data-testid="entry-notice-day-after"]').text()).toContain('1405/09/29')
    expect(wrapper.text()).toContain('مهلت ثبت سفارش نقدی: تا ساعت 12:00')

    const messageEl = wrapper.get('[data-testid="entry-notice-message"]')
    expect(messageEl.text()).toContain('<b>خبر مهم</b>')
    expect(messageEl.html()).toContain('&lt;b&gt;خبر مهم&lt;/b&gt;')

    await modal.trigger('click')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(wrapper.find('[data-testid="entry-notice-modal"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="price-buy-9-cash"]').exists()).toBe(false)

    await wrapper.get('[data-testid="entry-notice-confirm"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="entry-notice-modal"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="price-buy-9-cash"]').exists()).toBe(true)
  })

  it('re-blocks the board when notice_version_hash changes live', async () => {
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)
    expect(wrapper.find('[data-testid="entry-notice-modal"]').exists()).toBe(false)

    const nextNotice = {
      ...entryNoticeFixture,
      message: 'اطلاعیه ویرایش‌شده توسط مدیر',
      notice_version_hash: 'hash-v2',
    }
    api.getPrices.mockResolvedValue({ ...board, entry_notice: nextNotice })
    ws.instances[0].options.onEvent({
      event: 'broker_storefront:board_updated',
      data: {},
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="entry-notice-modal"]').exists()).toBe(true)
    expect(wrapper.find('.sf-board-grid').exists()).toBe(false)
    expect(wrapper.get('[data-testid="entry-notice-message"]').text()).toContain(
      'اطلاعیه ویرایش‌شده توسط مدیر',
    )

    await confirmEntryNotice(wrapper)
    expect(wrapper.find('[data-testid="entry-notice-modal"]').exists()).toBe(false)
    expect(wrapper.find('.sf-board-grid').exists()).toBe(true)
  })

  it('renders a custom market_header_message as a plain-text announcement banner', async () => {
    api.getPrices.mockResolvedValue({
      ...board,
      market_header_message: 'خط اول پیام\nخط دوم <b>خام</b>',
    })

    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    const banner = wrapper.get('[data-testid="market-header-banner"]')
    expect(banner.text()).toContain('خط اول پیام')
    expect(banner.text()).toContain('<b>خام</b>')
    expect(banner.html()).toContain('&lt;b&gt;خام&lt;/b&gt;')
  })


  it('renders the 2-column buy/sell and 3-row cash/tomorrow/day-after settlement board', async () => {
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    const headers = wrapper
      .get('.sf-board-head')
      .findAll('span')
      .map((node) => node.text())
    expect(headers).toEqual(['تسویه', 'بخرید', 'بفروشید'])
    expect(wrapper.findAll('.sf-board-row')).toHaveLength(3)
    expect(
      wrapper.findAll('.sf-board-settlement__title').map((node) => node.text()),
    ).toEqual(['نقد', 'فردا', 'پس‌فردا'])
    expect(wrapper.text()).toContain('شنبه 1405/09/28')
    expect(wrapper.text()).toContain('یکشنبه 1405/09/29')
    expect(wrapper.get('[data-testid="price-buy-9-cash"]').text()).toContain('تومان')
    expect(wrapper.get('[data-testid="price-sell-9-tomorrow"]').text()).toContain('تومان')
    expect(wrapper.text()).toContain('به‌روزرسانی هر ۱ دقیقه')
  })

  it('omits the cash row when backend rows exclude cash', async () => {
    api.getPrices.mockResolvedValue({
      ...board,
      items: [
        {
          ...board.items[0],
          rows: board.items[0].rows.filter((row) => row.settlement_type !== 'cash'),
        },
      ],
    })

    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    expect(wrapper.find('[data-testid="price-buy-9-cash"]').exists()).toBe(false)
    expect(wrapper.findAll('.sf-board-row')).toHaveLength(2)
    expect(
      wrapper.findAll('.sf-board-settlement__title').map((node) => node.text()),
    ).toEqual(['فردا', 'پس‌فردا'])
  })

  it('submits the tapped settlement row type and label', async () => {
    api.createOrder.mockResolvedValue({
      id: 111,
      order_public_id: 'ORD-111',
      storefront_id: 1,
      commodity_id: 9,
      commodity_name_snapshot: 'طلای ۱۸ عیار',
      side: 'buy',
      quantity: 2,
      quoted_price_toman: 10_200_000,
      settlement_type: 'day_after',
      settlement_label_snapshot: 'پس‌فردا — یکشنبه 1405/09/29',
      total_amount_toman: 20_400_000,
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
    await confirmEntryNotice(wrapper)

    await wrapper.get('[data-testid="price-buy-9-day_after"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="sheet-settlement-pill"]').text()).toContain('پس‌فردا')
    expect(wrapper.get('.sf-modal .sf-bounds').text()).toContain('تسویه: پس‌فردا')

    await wrapper.get('#sf-order-quantity').setValue('2')
    await wrapper.get('.sf-modal form').trigger('submit.prevent')
    await flushPromises()

    expect(api.createOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        commodity_id: 9,
        side: 'buy',
        settlement_type: 'day_after',
        quantity: 2,
        expected_price_toman: 10_200_000,
      }),
    )
    expect(wrapper.text()).toContain('پس‌فردا — یکشنبه 1405/09/29')
  })

  it('refreshes the matching settlement row price on 409 price_changed', async () => {
    api.createOrder
      .mockRejectedValueOnce(new StorefrontApiError(409, 'قیمت تغییر کرده است', 'price_changed'))
      .mockResolvedValueOnce({
        id: 112,
        order_public_id: 'ORD-112',
        storefront_id: 1,
        commodity_id: 9,
        commodity_name_snapshot: 'طلای ۱۸ عیار',
        side: 'buy',
        quantity: 1,
        quoted_price_toman: 10_300_000,
        settlement_type: 'day_after',
        settlement_label_snapshot: 'پس‌فردا — یکشنبه 1405/09/29',
        total_amount_toman: 10_300_000,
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
    await confirmEntryNotice(wrapper)

    await wrapper.get('[data-testid="price-buy-9-day_after"]').trigger('click')
    await flushPromises()

    const updatedBoard = {
      ...board,
      items: [
        {
          ...board.items[0],
          rows: board.items[0].rows.map((row) =>
            row.settlement_type === 'day_after'
              ? { ...row, buy_price_toman: 10_300_000 }
              : row,
          ),
        },
      ],
    }
    api.getPrices.mockResolvedValueOnce(updatedBoard)
    await wrapper.get('#sf-order-quantity').setValue('1')
    await wrapper.get('.sf-modal form').trigger('submit.prevent')
    await flushPromises()

    expect(api.createOrder).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('قیمت تغییر کرده است')

    const confirmButton = wrapper
      .findAll('.sf-modal button')
      .find((button) => button.text().includes('تأیید قیمت جدید'))
    expect(confirmButton).toBeTruthy()
    await confirmButton!.trigger('click')
    await flushPromises()

    expect(api.createOrder).toHaveBeenCalledTimes(2)
    const secondPayload = api.createOrder.mock.calls[1][0]
    expect(secondPayload.settlement_type).toBe('day_after')
    expect(secondPayload.expected_price_toman).toBe(10_300_000)
    expect(wrapper.text()).toContain('ORD-112')
  })

  it('never shows the word commission across prices, order sheet, orders and contact tabs', async () => {
    api.getOrders.mockResolvedValue([
      {
        id: 121,
        order_public_id: 'ORD-121',
        storefront_id: 1,
        commodity_id: 9,
        commodity_name_snapshot: 'طلای ۱۸ عیار',
        side: 'sell',
        quantity: 2,
        quoted_price_toman: 10_100_000,
        settlement_type: 'day_after',
        settlement_label_snapshot: null,
        total_amount_toman: 20_200_000,
        status: 'approved',
        customer_note: null,
        rejection_reason: null,
        expires_at: null,
        decided_at: null,
        created_at: new Date().toISOString(),
        version_id: 1,
      },
    ])

    wrapper = mount(App)
    await flushPromises()
    expect(wrapper.text()).not.toContain('کمیسیون')

    await confirmEntryNotice(wrapper)
    expect(wrapper.text()).not.toContain('کمیسیون')

    await wrapper.get('[data-testid="price-buy-9-tomorrow"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.sf-modal').text()).not.toContain('کمیسیون')

    await wrapper.get('.sf-modal .sf-icon-btn').trigger('click')
    await flushPromises()

    await wrapper.findAll('.sf-nav-item')[1].trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('کمیسیون')
    expect(wrapper.get('[data-testid="order-settlement-pill"]').text()).toBe('پس‌فردا')

    await wrapper.findAll('.sf-nav-item')[3].trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('کمیسیون')
  })
})

describe('PWA install prompt UX', () => {
  beforeEach(() => {
    api.getPublicBootstrap.mockResolvedValue(publicInfo)
  })

  it('shows Android Chrome guide on login and upgrades to the native install prompt', async () => {
    setNavigator({ userAgent: ANDROID_CHROME_UA, platform: 'Linux armv8l', maxTouchPoints: 5 })
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.find('.sf-pwa-card--login').exists()).toBe(true)
    expect(wrapper.text()).toContain('منوی سه‌نقطه')
    expect(wrapper.find('[data-testid="sf-pwa-install-btn"]').exists()).toBe(false)

    const prompt = vi.fn().mockResolvedValue(undefined)
    const promptEvent = Object.assign(
      new Event('beforeinstallprompt', { cancelable: true }),
      {
        prompt,
        userChoice: Promise.resolve({ outcome: 'accepted' }),
      },
    )
    window.dispatchEvent(promptEvent)
    await flushPromises()

    expect(promptEvent.defaultPrevented).toBe(true)
    const installButton = wrapper.get('[data-testid="sf-pwa-install-btn"]')
    expect(installButton.text()).toContain('نصب اپلیکیشن')

    await installButton.trigger('click')
    await flushPromises()
    expect(prompt).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.sf-pwa-card').exists()).toBe(false)
  })

  it('shows Android non-Chrome intent link and copy link action on login', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    setNavigator({
      userAgent: ANDROID_SAMSUNG_UA,
      platform: 'Linux armv8l',
      maxTouchPoints: 5,
      clipboard: { writeText },
    })
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.find('.sf-pwa-card--login').exists()).toBe(true)
    const chromeLink = wrapper.get('[data-testid="sf-pwa-open-chrome-btn"]')
    expect(chromeLink.attributes('href')).toContain('intent://')
    expect(chromeLink.attributes('href')).toContain('package=com.android.chrome')
    expect(chromeLink.text()).toContain('باز کردن در Chrome')
    expect(wrapper.text()).toContain('در Google Chrome باز کنید')

    await wrapper.get('[data-testid="sf-pwa-copy-link-btn"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="sf-pwa-copy-link-btn"]').text()).toContain('لینک کپی شد')
  })

  it('shows the 3-step iOS Safari Add-to-Home-Screen guide on login', async () => {
    setNavigator({ userAgent: IPHONE_SAFARI_UA, platform: 'iPhone', maxTouchPoints: 5 })
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.findAll('.sf-pwa-card--login .sf-pwa-step')).toHaveLength(3)
    expect(wrapper.text()).toContain('افزودن به صفحهٔ اصلی')
    expect(wrapper.find('[data-testid="sf-pwa-copy-link-btn"]').exists()).toBe(false)
  })

  it('shows the Safari notice and copy action for iOS non-Safari browsers', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    setNavigator({
      userAgent: IPHONE_CRIOS_UA,
      platform: 'iPhone',
      maxTouchPoints: 5,
      clipboard: { writeText },
    })
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.find('.sf-pwa-notice').exists()).toBe(true)
    expect(wrapper.text()).toContain('در مرورگر Safari باز کنید')
    expect(wrapper.findAll('.sf-pwa-card--login .sf-pwa-step')).toHaveLength(3)
    await wrapper.get('[data-testid="sf-pwa-copy-link-btn"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledTimes(1)
  })

  it('re-appears after the 24h dismissal expires', async () => {
    localStorage.setItem(
      STOREFRONT_PWA_DISMISSED_KEY,
      String(Date.now() - STOREFRONT_PWA_DISMISS_TTL_MS - 1000),
    )
    __resetStorefrontPwaInstallForTests()
    setNavigator({ userAgent: ANDROID_CHROME_UA, platform: 'Linux armv8l', maxTouchPoints: 5 })
    wrapper = mount(App)
    await flushPromises()

    expect(wrapper.find('.sf-pwa-card--login').exists()).toBe(true)
  })

  it('keeps manual install in the contact tab after 24h dismissal and hides once installed', async () => {
    setNavigator({ userAgent: ANDROID_CHROME_UA, platform: 'Linux armv8l', maxTouchPoints: 5 })
    api.hasSession.mockReturnValue(true)
    api.getAccessToken.mockReturnValue('access-token')
    api.getMe.mockResolvedValue(customerFixture)
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    expect(wrapper.find('.sf-pwa-card--banner').exists()).toBe(true)
    await wrapper.get('[data-testid="sf-pwa-dismiss"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.sf-pwa-card').exists()).toBe(false)
    expect(localStorage.getItem(STOREFRONT_PWA_DISMISSED_KEY)).not.toBeNull()

    await wrapper.findAll('.sf-nav-item')[3].trigger('click')
    await flushPromises()
    const contactCard = wrapper.get('.sf-pwa-card--contact')
    expect(contactCard.find('[data-testid="sf-pwa-dismiss"]').exists()).toBe(false)
    expect(contactCard.text()).toContain('نصب برنامه')

    window.dispatchEvent(new Event('appinstalled'))
    await flushPromises()
    expect(wrapper.find('.sf-pwa-card').exists()).toBe(false)
  })
})

describe('Storefront live chat polling and performance optimizations', () => {
  let wrapper: VueWrapper | null = null

  beforeEach(() => {
    ws.instances.length = 0
    vi.clearAllMocks()
    localStorage.clear()
    __resetStorefrontPwaInstallForTests()
    api.readInjectedBootstrap.mockReturnValue(null)
    api.getPublicBootstrap.mockResolvedValue({
      ...publicInfo,
      logo_url: '/api/storefront/public/logo?v=10',
      icon_192_url: '/api/storefront/public/icon-192.png?v=10',
      icon_512_url: '/api/storefront/public/icon-512.png?v=10',
    })
    api.hasSession.mockReturnValue(true)
    api.getAccessToken.mockReturnValue('access-token')
    api.getMe.mockResolvedValue(customerFixture)
    api.getPrices.mockResolvedValue(board)
    api.getOrders.mockResolvedValue([])
    api.getChatMessages.mockResolvedValue([
      {
        id: 1,
        storefront_id: 3,
        broker_customer_id: 9,
        sender_role: 'customer',
        related_order_id: null,
        text: 'پیام اولیه مشتری',
        receipt_file_id: null,
        receipt_mime_type: null,
        receipt_size_bytes: null,
        is_read_by_broker: true,
        is_read_by_customer: true,
        created_at: '2026-12-14T10:00:00Z',
      },
    ])
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    })
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    delete (document as { visibilityState?: string }).visibilityState
  })

  it('polls chat every 4s only while visible on chat tab, merges without duplicates or errors, and pauses on hide/switch/unmount', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    expect(api.getChatMessages).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(8_000)
    await flushPromises()
    expect(api.getChatMessages).not.toHaveBeenCalled()

    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.sf-bubble')).toHaveLength(1)

    api.getChatMessages.mockResolvedValueOnce([
      {
        id: 1,
        storefront_id: 3,
        broker_customer_id: 9,
        sender_role: 'customer',
        related_order_id: null,
        text: 'پیام اولیه مشتری',
        receipt_file_id: null,
        receipt_mime_type: null,
        receipt_size_bytes: null,
        is_read_by_broker: true,
        is_read_by_customer: true,
        created_at: '2026-12-14T10:00:00Z',
      },
      {
        id: 2,
        storefront_id: 3,
        broker_customer_id: 9,
        sender_role: 'broker',
        related_order_id: null,
        text: 'پاسخ زنده مجموعه',
        receipt_file_id: null,
        receipt_mime_type: null,
        receipt_size_bytes: null,
        is_read_by_broker: true,
        is_read_by_customer: true,
        created_at: '2026-12-14T10:00:05Z',
      },
    ])

    await vi.advanceTimersByTimeAsync(4_000)
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(2)
    expect(wrapper.findAll('.sf-bubble')).toHaveLength(2)
    expect(wrapper.text()).toContain('پاسخ زنده مجموعه')

    // Transient polling error must not wipe messages or show an error banner
    api.getChatMessages.mockRejectedValueOnce(new Error('network blip'))
    await vi.advanceTimersByTimeAsync(4_000)
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(3)
    expect(wrapper.findAll('.sf-bubble')).toHaveLength(2)
    expect(wrapper.find('.sf-banner--error').exists()).toBe(false)

    // Pauses while hidden
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'hidden',
    })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(8_000)
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(3)

    // Resumes immediately on visibilitychange -> visible
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(4)

    // Stops on tab switch
    await wrapper.findAll('.sf-nav-item')[0].trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(8_000)
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(4)

    // Stops cleanly on unmount
    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()
    const countBeforeUnmount = api.getChatMessages.mock.calls.length
    wrapper.unmount()
    wrapper = null
    await vi.advanceTimersByTimeAsync(8_000)
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(countBeforeUnmount)
  })

  it('syncs chat messages on WebSocket reconnect while on chat tab', async () => {
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)
    await wrapper.findAll('.sf-nav-item')[2].trigger('click')
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(1)

    const client = ws.instances[ws.instances.length - 1]
    client.options.onStateChange?.('open')
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(1)

    client.options.onStateChange?.('closed')
    client.options.onStateChange?.('open')
    await flushPromises()
    expect(api.getChatMessages).toHaveBeenCalledTimes(2)
  })

  it('deduplicates concurrent overlapping loadPrices calls and prefers icon_192_url for BrandMark', async () => {
    let resolvePrices!: (value: unknown) => void
    api.getPrices.mockImplementationOnce(() => Promise.resolve(board))
    wrapper = mount(App)
    await flushPromises()
    await confirmEntryNotice(wrapper)

    expect(wrapper.get('.sf-topbar .sf-brand__logo img').attributes('src')).toBe(
      '/api/storefront/public/icon-192.png?v=10',
    )

    api.getPrices.mockClear()
    api.getPrices.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePrices = resolve
        }),
    )

    const client = ws.instances[ws.instances.length - 1]
    client.options.onEvent({ event: 'broker_storefront:board_updated', data: {} })
    client.options.onEvent({ event: 'broker_storefront:board_updated', data: {} })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(api.getPrices).toHaveBeenCalledTimes(1)

    resolvePrices(board)
    await flushPromises()
  })
})

