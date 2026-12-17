import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  clearSessionTokens,
  configureStorefrontApi,
  createOrder,
  fetchAuthenticatedReceiptBlobUrl,
  getOrders,
  getPrices,
  hasSession,
  isPriceChangedError,
  logout,
  readInjectedBootstrap,
  refreshAccessToken,
  requestOtp,
  sendChatMessage,
  StorefrontApiError,
} from './storefrontApi'

const fetchMock = vi.fn()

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
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  })
}

function primeSession(
  handlers: {
    onSessionExpired?: (reason?: string) => void
    onStorefrontUnavailable?: () => void
    clearTokens?: () => void
    writeTokens?: (tokens: { access_token: string; refresh_token: string }) => void
  } = {},
) {
  configureStorefrontApi({
    readTokens: () => ({ access_token: 'old-token', refresh_token: 'refresh-old' }),
    writeTokens: handlers.writeTokens ?? vi.fn(),
    clearTokens: handlers.clearTokens ?? vi.fn(),
    onSessionExpired: handlers.onSessionExpired,
    onStorefrontUnavailable: handlers.onStorefrontUnavailable,
  })
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
  clearSessionTokens()
})

describe('storefront API requests', () => {
  it('sends bearer auth and parses the price board', async () => {
    primeSession()
    fetchMock.mockResolvedValue(
      jsonResponse({
        is_trading_open: true,
        generated_at: '2026-12-14T12:00:00+00:00',
        refresh_interval_seconds: 60,
        market_header_message: 'پیام سراسری',
        trading_status: {
          is_open: true,
          manual_is_open: true,
          schedule_enabled: false,
          trading_days: ['sat', 'sun'],
          trading_open_time: null,
          trading_close_time: null,
          reason_code: null,
          reason_label_fa: 'معاملات باز است.',
        },
        entry_notice: {
          message: 'اطلاعیه',
          tomorrow: { weekday: 'شنبه', jalali_date: '1405/09/28', label: 'فردا' },
          day_after: { weekday: 'یکشنبه', jalali_date: '1405/09/29', label: 'پس‌فردا' },
          cash_cutoff_time: '12:00',
          cash_visible: true,
          notice_version_hash: 'hash-1',
        },
        items: [
          {
            commodity_id: 9,
            display_name: 'طلای ۱۸ عیار',
            commodity_name: 'طلای ۱۸',
            buy_price_toman: 10_000_000,
            sell_price_toman: 9_900_000,
            buy_available: true,
            sell_available: false,
            pricing_source: 'market_offers',
            min_quantity: 1,
            max_quantity: 5,
            rows: [
              {
                settlement_type: 'cash',
                title: 'نقد',
                weekday: null,
                jalali_date: null,
                label: 'نقد',
                buy_price_toman: 10_000_000,
                sell_price_toman: 9_900_000,
                buy_available: true,
                sell_available: false,
                pricing_source: 'market_offers',
                pricing_regime: 'normal',
              },
              {
                settlement_type: 'tomorrow',
                title: 'فردا',
                weekday: 'شنبه',
                jalali_date: '1405/09/28',
                label: 'فردا — شنبه 1405/09/28',
                buy_price_toman: 10_100_000,
                sell_price_toman: 10_000_000,
                buy_available: true,
                sell_available: true,
                pricing_source: 'market_offers',
                pricing_regime: 'normal',
              },
            ],
          },
        ],
      }),
    )

    const board = await getPrices()

    expect(board.is_trading_open).toBe(true)
    expect(board.items[0].display_name).toBe('طلای ۱۸ عیار')
    expect(board.market_header_message).toBe('پیام سراسری')
    expect(board.trading_status?.reason_label_fa).toBe('معاملات باز است.')
    expect(board.entry_notice?.notice_version_hash).toBe('hash-1')
    expect(board.items[0].rows).toHaveLength(2)
    expect(board.items[0].rows?.[1].settlement_type).toBe('tomorrow')
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/storefront/prices')
    expect(new Headers(init.headers).get('Authorization')).toBe('Bearer old-token')
  })

  it('sends settlement_type when creating an order', async () => {
    primeSession()
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 5,
        order_public_id: 'ORD-5',
        storefront_id: 1,
        commodity_id: 9,
        commodity_name_snapshot: 'طلای ۱۸ عیار',
        side: 'buy',
        quantity: 1,
        quoted_price_toman: 10_200_000,
        settlement_type: 'day_after',
        settlement_label_snapshot: 'پس‌فردا — یکشنبه 1405/09/29',
        total_amount_toman: 10_200_000,
        status: 'pending',
        customer_note: null,
        rejection_reason: null,
        expires_at: null,
        decided_at: null,
        created_at: null,
        version_id: 1,
      }),
    )

    const order = await createOrder({
      commodity_id: 9,
      side: 'buy',
      settlement_type: 'day_after',
      quantity: 1,
      expected_price_toman: 10_200_000,
    })

    expect(order.settlement_type).toBe('day_after')
    expect(order.settlement_label_snapshot).toBe('پس‌فردا — یکشنبه 1405/09/29')
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/storefront/orders')
    const payload = JSON.parse(String(init.body)) as Record<string, unknown>
    expect(payload.settlement_type).toBe('day_after')
    expect(payload.expected_price_toman).toBe(10_200_000)
  })

  it('does not refresh tokens for rejected public auth endpoints', async () => {
    primeSession()
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: 'کد نامعتبر است.' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json', 'X-Error-Code': 'invalid_otp' },
      }),
    )

    await expect(requestOtp('09120000007')).rejects.toBeInstanceOf(StorefrontApiError)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('refreshes once for concurrent 401 responses and retries with the rotated token', async () => {
    const writes: Array<{ access_token: string; refresh_token: string }> = []
    let refreshCalls = 0
    primeSession({ writeTokens: (tokens) => writes.push(tokens) })

    fetchMock.mockImplementation(async (url: string, init: RequestInit) => {
      const authorization = new Headers(init.headers).get('Authorization')
      if (url === '/api/storefront/auth/refresh') {
        refreshCalls += 1
        const body = JSON.parse(String(init.body)) as { refresh_token: string }
        expect(body.refresh_token).toBe('refresh-old')
        return jsonResponse({
          access_token: 'new-token',
          refresh_token: 'refresh-new',
          token_type: 'bearer',
          expires_in: 900,
          customer: customerFixture,
        })
      }
      if (authorization === 'Bearer old-token') {
        return new Response(JSON.stringify({ detail: 'expired' }), {
          status: 401,
          headers: {
            'Content-Type': 'application/json',
            'X-Error-Code': 'invalid_storefront_token',
          },
        })
      }
      expect(authorization).toBe('Bearer new-token')
      return jsonResponse([])
    })

    const results = await Promise.all([getOrders(), getOrders()])

    expect(results).toEqual([[], []])
    expect(refreshCalls).toBe(1)
    expect(writes).toHaveLength(1)
    expect(writes[0]).toEqual({ access_token: 'new-token', refresh_token: 'refresh-new' })
  })

  it('clears the session with exact detail when refresh fails with 403 customer_inactive', async () => {
    const expiredReasons: Array<string | undefined> = []
    const clearTokens = vi.fn()
    primeSession({ clearTokens, onSessionExpired: (reason) => expiredReasons.push(reason) })

    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/storefront/auth/refresh') {
        return new Response(JSON.stringify({ detail: 'حساب شما غیرفعال است.' }), {
          status: 403,
          headers: {
            'Content-Type': 'application/json',
            'X-Error-Code': 'customer_inactive',
          },
        })
      }
      return new Response(JSON.stringify({ detail: 'expired' }), { status: 401 })
    })

    await expect(getPrices()).rejects.toMatchObject({ status: 403, code: 'customer_inactive' })
    expect(expiredReasons.length).toBeGreaterThanOrEqual(1)
    expect(expiredReasons[0]).toBe('حساب شما غیرفعال است.')
    expect(clearTokens).toHaveBeenCalled()
    expect(hasSession()).toBe(false)
  })

  it('distinguishes price_changed 409 conflicts from other 409 errors', async () => {
    primeSession()
    fetchMock
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'قیمت تغییر کرده است؛ دوباره تلاش کنید.' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json', 'X-Error-Code': 'price_changed' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'سقف معاملات روزانه پر شده است.' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json', 'X-Error-Code': 'daily_trade_limit_reached' },
        }),
      )

    let priceErr: unknown = null
    try {
      await createOrder({ commodity_id: 9, side: 'buy', quantity: 1 })
    } catch (error) {
      priceErr = error
    }
    expect(isPriceChangedError(priceErr)).toBe(true)

    let limitErr: unknown = null
    try {
      await createOrder({ commodity_id: 9, side: 'buy', quantity: 1 })
    } catch (error) {
      limitErr = error
    }
    expect(isPriceChangedError(limitErr)).toBe(false)
  })

  it('notifies onStorefrontUnavailable on 503 storefront_suspended responses', async () => {
    const unavailable = vi.fn()
    primeSession({ onStorefrontUnavailable: unavailable })
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: 'suspended' }), {
        status: 503,
        headers: { 'Content-Type': 'application/json', 'X-Error-Code': 'storefront_suspended' },
      }),
    )

    await expect(getPrices()).rejects.toMatchObject({ status: 503, code: 'storefront_suspended' })
    expect(unavailable).toHaveBeenCalledTimes(1)
  })

  it('does not resurrect tokens if logout completes while refresh is in flight', async () => {
    const writeTokens = vi.fn()
    primeSession({ writeTokens })

    let resolveRefresh!: (resp: Response) => void
    fetchMock.mockImplementation((url: string) => {
      if (url === '/api/storefront/auth/refresh') {
        return new Promise<Response>((resolve) => {
          resolveRefresh = resolve
        })
      }
      return Promise.resolve(jsonResponse({ logged_out: true }))
    })

    const refreshTask = refreshAccessToken()
    await logout()
    resolveRefresh(
      jsonResponse({
        access_token: 'resurrected',
        refresh_token: 'refresh-resurrected',
        token_type: 'bearer',
        expires_in: 900,
        customer: customerFixture,
      }),
    )

    const token = await refreshTask
    expect(token).toBeNull()
    expect(writeTokens).not.toHaveBeenCalled()
    expect(hasSession()).toBe(false)
  })
})

describe('storefront chat helpers', () => {
  it('sends multipart form data without JSON Content-Type and omits whitespace-only text', async () => {
    primeSession()
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 11,
        storefront_id: 1,
        broker_customer_id: 7,
        sender_role: 'customer',
        related_order_id: 2,
        text: null,
        receipt_file_id: 'file-1',
        receipt_mime_type: 'image/png',
        receipt_size_bytes: 42,
        is_read_by_broker: false,
        is_read_by_customer: true,
        created_at: '2026-12-14T12:00:00+00:00',
      }),
    )

    const receipt = new File([new Uint8Array([1, 2, 3])], 'receipt.png', { type: 'image/png' })
    await sendChatMessage({ text: '   ', relatedOrderId: 2, receipt })

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    const headers = new Headers(init.headers)
    expect(headers.get('Content-Type')).toBeNull()
    expect(init.body).toBeInstanceOf(FormData)
    const form = init.body as FormData
    expect(form.get('text')).toBeNull()
    expect(form.get('related_order_id')).toBe('2')
    expect(form.get('receipt')).toBeInstanceOf(File)
  })

  it('fetches authenticated receipts as object URLs', async () => {
    primeSession()
    const createObjectURL = vi.fn(() => 'blob:receipt-1')
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: createObjectURL,
    })
    fetchMock.mockResolvedValue(
      new Response(new Blob([new Uint8Array([1, 2, 3])]), {
        status: 200,
        headers: { 'Content-Type': 'image/png' },
      }),
    )

    const url = await fetchAuthenticatedReceiptBlobUrl('receipt file/1')

    expect(url).toBe('blob:receipt-1')
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    const [requestUrl, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(requestUrl).toBe('/api/storefront/chat/receipts/receipt%20file%2F1')
    expect(new Headers(init.headers).get('Authorization')).toBe('Bearer old-token')
  })
})

describe('readInjectedBootstrap', () => {
  it('parses the backend injected bootstrap payload', () => {
    const script = document.createElement('script')
    script.id = 'storefront-bootstrap'
    script.type = 'application/json'
    script.textContent = JSON.stringify({
      storefront: {
        id: 1,
        subdomain: 'example',
        brand_name: 'طلای نمونه',
        primary_color: '#8C5A00',
        welcome_note: null,
        contact_phone: null,
        contact_address: null,
        is_trading_open: true,
        order_approval_mode: 'manual_approval',
        order_timeout_seconds: 60,
        version_id: 1,
        has_logo: false,
        logo_url: null,
        icon_192_url: null,
        icon_512_url: null,
      },
      base_url: 'https://example.storefront.test',
    })
    document.head.appendChild(script)

    const payload = readInjectedBootstrap()
    expect(payload?.storefront.brand_name).toBe('طلای نمونه')
    expect(payload?.storefront.order_timeout_seconds).toBe(60)
    expect(payload?.base_url).toBe('https://example.storefront.test')

    script.textContent = 'not-json{'
    expect(readInjectedBootstrap()).toBeNull()

    script.textContent = JSON.stringify({ storefront: null })
    expect(readInjectedBootstrap()).toBeNull()

    script.remove()
    expect(readInjectedBootstrap()).toBeNull()
  })

  it('preserves trading status, settlement calendar and entry notice in injected bootstrap', () => {
    const script = document.createElement('script')
    script.id = 'storefront-bootstrap'
    script.type = 'application/json'
    script.textContent = JSON.stringify({
      storefront: {
        id: 1,
        subdomain: 'example',
        brand_name: 'طلای نمونه',
        primary_color: '#8C5A00',
        welcome_note: null,
        contact_phone: null,
        contact_address: null,
        is_trading_open: false,
        trading_status: {
          is_open: false,
          manual_is_open: true,
          schedule_enabled: true,
          trading_days: ['sat', 'sun', 'mon'],
          trading_open_time: '09:00',
          trading_close_time: '17:00',
          reason_code: 'outside_trading_hours',
          reason_label_fa: 'معاملات فقط در بازه 09:00 تا 17:00 باز است.',
        },
        settlement_calendar: {
          cash_visible: false,
          cash_cutoff_time: '12:30',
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
        },
        market_header_message: 'پیام مهم بازار',
        entry_notice: {
          message: 'اطلاعیه ورود',
          tomorrow: {
            weekday: 'شنبه',
            jalali_date: '1405/09/28',
            label: 'فردا — شنبه 1405/09/28',
          },
          day_after: {
            weekday: 'یکشنبه',
            jalali_date: '1405/09/29',
            label: 'پس‌فردا — یکشنبه 1405/09/29',
          },
          cash_cutoff_time: '12:30',
          cash_visible: false,
          notice_version_hash: 'hash-injected',
        },
        order_approval_mode: 'manual_approval',
        order_timeout_seconds: 60,
        version_id: 1,
        has_logo: false,
        logo_url: null,
        icon_192_url: null,
        icon_512_url: null,
      },
      base_url: 'https://example.storefront.test',
    })
    document.head.appendChild(script)

    const payload = readInjectedBootstrap()
    expect(payload?.storefront.trading_status?.reason_code).toBe('outside_trading_hours')
    expect(payload?.storefront.settlement_calendar?.cash_visible).toBe(false)
    expect(payload?.storefront.market_header_message).toBe('پیام مهم بازار')
    expect(payload?.storefront.entry_notice?.notice_version_hash).toBe('hash-injected')
    expect(payload?.storefront.entry_notice?.tomorrow.weekday).toBe('شنبه')
    expect(payload?.storefront.entry_notice?.day_after.jalali_date).toBe('1405/09/29')

    script.remove()
  })
})

