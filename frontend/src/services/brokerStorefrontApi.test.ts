import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const apiFetchMock = vi.hoisted(() => vi.fn())

vi.mock('../utils/auth', () => ({
  apiFetch: apiFetchMock,
}))

import {
  BrokerConsoleApiError,
  SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
  approveBrokerOrder,
  checkSubdomainAvailability,
  createBrokerCustomer,
  createBrokerStorefront,
  deleteBrokerCustomer,
  deleteStorefrontCommodity,
  deleteStorefrontLogo,
  fetchAuthenticatedMediaBlobUrl,
  getBrokerChatMessages,
  getBrokerChatThreads,
  getBrokerCustomers,
  getBrokerEligibility,
  getBrokerOrders,
  getBrokerReceiptUrl,
  getBrokerStorefront,
  getCommodityCatalog,
  getStorefrontCommodities,
  rejectBrokerOrder,
  sendBrokerChatMessage,
  syncEstimatorStorefrontCommodities,
  updateBrokerCustomer,
  updateBrokerStorefront,
  uploadStorefrontLogo,
  upsertStorefrontCommodity,
} from './brokerStorefrontApi'

function makeHeaders(code?: string): Headers {
  const store = new Map<string, string>()
  if (code) store.set('x-error-code', code)
  return {
    get: (name: string) => store.get(name.toLowerCase()) ?? null,
  } as unknown as Headers
}

function jsonResponse(
  payload: unknown,
  options: { status?: number; code?: string } = {},
): Response {
  const status = options.status ?? 200
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: makeHeaders(options.code),
    json: async () => payload,
  } as unknown as Response
}

function blobResponse(): Response {
  return {
    ok: true,
    status: 200,
    headers: makeHeaders(),
    blob: async () => new Blob(['receipt'], { type: 'image/png' }),
  } as unknown as Response
}

function lastCall() {
  return apiFetchMock.mock.calls.at(-1)!
}

describe('brokerStorefrontApi', () => {
  beforeEach(() => {
    apiFetchMock.mockReset()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('publishes the exact backend lock message', () => {
    expect(SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE).toBe(
      'به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود.',
    )
  })

  it('loads eligibility with an abortable GET request', async () => {
    apiFetchMock.mockResolvedValue(
      jsonResponse({
        eligible: true,
        reason_code: null,
        has_storefront: false,
        base_domain: 'talahub.net',
        subdomain_lock_message: null,
      }),
    )
    const controller = new AbortController()
    const result = await getBrokerEligibility(controller.signal)

    expect(lastCall()).toEqual([
      '/api/broker-console/eligibility',
      { method: 'GET', signal: controller.signal },
    ])
    expect(result.eligible).toBe(true)
    expect(result.base_domain).toBe('talahub.net')
  })

  it('encodes the subdomain check query', async () => {
    apiFetchMock.mockResolvedValue(
      jsonResponse({
        normalized: 'my-shop',
        full_url: 'https://my-shop.talahub.net',
        valid: true,
        available: true,
        reason_code: null,
        message: null,
      }),
    )
    await checkSubdomainAvailability('My Shop/۱')
    expect(lastCall()[0]).toBe(
      '/api/broker-console/subdomain-check?slug=My+Shop%2F%DB%B1',
    )
    expect(lastCall()[1]).toEqual({ method: 'GET', signal: undefined })
  })

  it('returns null when the storefront is missing and throws on other 404 codes', async () => {
    apiFetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: 'یافت نشد.' }, { status: 404, code: 'storefront_not_found' }),
    )
    await expect(getBrokerStorefront()).resolves.toBeNull()

    apiFetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: 'مسیر نامعتبر است.' }, { status: 404, code: 'other_error' }),
    )
    await expect(getBrokerStorefront()).rejects.toMatchObject({
      name: 'BrokerConsoleApiError',
      status: 404,
      code: 'other_error',
      detail: 'مسیر نامعتبر است.',
    })
  })

  it('parses a FastAPI validation array when detail is not a string', async () => {
    apiFetchMock.mockResolvedValueOnce(
      jsonResponse(
        { detail: [{ msg: 'مقدار ساب‌دامنه نامعتبر است.' }] },
        { status: 422, code: 'subdomain_invalid' },
      ),
    )

    const error = await createBrokerStorefront({
      subdomain: 'x',
      brand_name: 'برند',
    }).catch((caught: unknown) => caught)

    expect(error).toBeInstanceOf(BrokerConsoleApiError)
    expect((error as BrokerConsoleApiError).detail).toBe('مقدار ساب‌دامنه نامعتبر است.')
    expect((error as BrokerConsoleApiError).code).toBe('subdomain_invalid')
  })

  it('falls back to a clear Persian message when no detail is provided', async () => {
    apiFetchMock.mockResolvedValueOnce(jsonResponse({}, { status: 500 }))
    const error = await getBrokerEligibility().catch((caught: unknown) => caught)
    expect(error).toBeInstanceOf(BrokerConsoleApiError)
    expect((error as BrokerConsoleApiError).detail).toContain('وب‌اپ اختصاصی')
  })

  it('creates and updates the storefront with JSON bodies', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse({ id: 1 }))
    await createBrokerStorefront({ subdomain: 'gold-shop', brand_name: 'طلای من' })
    expect(lastCall()).toEqual([
      '/api/broker-console/storefront',
      { method: 'POST', body: JSON.stringify({ subdomain: 'gold-shop', brand_name: 'طلای من' }) },
    ])

    await updateBrokerStorefront({ is_trading_open: false, order_timeout_seconds: 60 })
    expect(lastCall()).toEqual([
      '/api/broker-console/storefront',
      {
        method: 'PATCH',
        body: JSON.stringify({ is_trading_open: false, order_timeout_seconds: 60 }),
      },
    ])

    await deleteStorefrontLogo()
    expect(lastCall()).toEqual(['/api/broker-console/storefront/logo', { method: 'DELETE' }])
  })

  it('uploads the logo as multipart FormData without a JSON content-type', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse({ id: 1 }))
    const file = new File(['logo'], 'logo.png', { type: 'image/png' })
    await uploadStorefrontLogo(file)

    const [url, init] = lastCall()
    expect(url).toBe('/api/broker-console/storefront/logo')
    expect(init.method).toBe('POST')
    expect(init.body).toBeInstanceOf(FormData)
    expect((init.body as FormData).get('file')).toBe(file)
    expect(init.headers).toBeUndefined()
  })

  it('loads authenticated media into an object URL', async () => {
    apiFetchMock.mockResolvedValue(blobResponse())
    const createObjectURL = vi.fn(() => 'blob:receipt-1')
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: createObjectURL,
    })

    const url = await fetchAuthenticatedMediaBlobUrl('/api/broker-console/chat/receipts/abc')

    expect(url).toBe('blob:receipt-1')
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(lastCall()[0]).toBe('/api/broker-console/chat/receipts/abc')
  })

  it('rejects authenticated media that is not ok', async () => {
    apiFetchMock.mockResolvedValue(
      jsonResponse(
        { detail: 'فایل یافت نشد.' },
        { status: 404, code: 'storefront_file_not_found' },
      ),
    )
    await expect(
      fetchAuthenticatedMediaBlobUrl('/api/broker-console/chat/receipts/x'),
    ).rejects.toBeInstanceOf(BrokerConsoleApiError)
  })

  it('handles commodity catalog, listing, upsert and delete', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse([]))
    await getCommodityCatalog()
    expect(lastCall()[0]).toBe('/api/broker-console/commodities/catalog')

    await getStorefrontCommodities()
    expect(lastCall()[0]).toBe('/api/broker-console/commodities')

    await upsertStorefrontCommodity(7, {
      display_order: 2,
      is_enabled: true,
      pricing_mode: 'auto_market',
      spread_type: 'percent',
      buy_spread_value: 1,
      sell_spread_value: 2,
    })
    expect(lastCall()).toEqual([
      '/api/broker-console/commodities/7',
      {
        method: 'PUT',
        body: JSON.stringify({
          display_order: 2,
          is_enabled: true,
          pricing_mode: 'auto_market',
          spread_type: 'percent',
          buy_spread_value: 1,
          sell_spread_value: 2,
        }),
      },
    ])

    await deleteStorefrontCommodity(7)
    expect(lastCall()).toEqual(['/api/broker-console/commodities/7', { method: 'DELETE' }])
  })

  it('syncs estimator storefront commodities with a POST request', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse([]))
    await syncEstimatorStorefrontCommodities()
    expect(lastCall()).toEqual([
      '/api/broker-console/commodities/sync-estimator',
      { method: 'POST' },
    ])
  })

  it('builds the customer query and payloads', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse([]))
    await getBrokerCustomers({ search: 'علی', include_inactive: false })
    expect(lastCall()[0]).toBe(
      `/api/broker-console/customers?search=${encodeURIComponent('علی')}&include_inactive=false`,
    )

    await createBrokerCustomer({ full_name: 'علی', mobile_number: '09120000000' })
    expect(lastCall()[1]).toEqual({
      method: 'POST',
      body: JSON.stringify({ full_name: 'علی', mobile_number: '09120000000' }),
    })

    await updateBrokerCustomer(9, { is_active: false })
    expect(lastCall()).toEqual([
      '/api/broker-console/customers/9',
      { method: 'PATCH', body: JSON.stringify({ is_active: false }) },
    ])

    apiFetchMock.mockResolvedValueOnce(
      jsonResponse({
        deleted: true,
        remaining_customer_count: 0,
        subdomain_locked: false,
        subdomain_lock_message: null,
      }),
    )
    const result = await deleteBrokerCustomer(9)
    expect(result.remaining_customer_count).toBe(0)
    expect(lastCall()).toEqual(['/api/broker-console/customers/9', { method: 'DELETE' }])
  })


  it('lists orders with filters and decides orders', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse([]))
    await getBrokerOrders({ status: 'pending', limit: 50, offset: 0 })
    expect(lastCall()[0]).toBe('/api/broker-console/orders?status=pending&limit=50&offset=0')

    await approveBrokerOrder(3)
    expect(lastCall()).toEqual(['/api/broker-console/orders/3/approve', { method: 'POST' }])

    await rejectBrokerOrder(3, 'قیمت نامعتبر')
    expect(lastCall()).toEqual([
      '/api/broker-console/orders/3/reject',
      { method: 'POST', body: JSON.stringify({ reason: 'قیمت نامعتبر' }) },
    ])

    await rejectBrokerOrder(4)
    expect(lastCall()[1].body).toBe(JSON.stringify({ reason: null }))
  })

  it('reads chat threads and paginates messages', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse([]))
    await getBrokerChatThreads()
    expect(lastCall()[0]).toBe('/api/broker-console/chat/threads')

    await getBrokerChatMessages(5, { before_id: 12, limit: 20 })
    expect(lastCall()[0]).toBe(
      '/api/broker-console/chat/customers/5/messages?before_id=12&limit=20',
    )
  })

  it('sends chat replies as multipart with optional text, order and receipt', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse({ id: 1 }))
    const receipt = new File(['receipt'], 'receipt.png', { type: 'image/png' })
    await sendBrokerChatMessage(5, {
      text: 'سلام',
      related_order_id: 8,
      receipt,
    })

    const [url, init] = lastCall()
    expect(url).toBe('/api/broker-console/chat/customers/5/messages')
    expect(init.method).toBe('POST')
    const body = init.body as FormData
    expect(body).toBeInstanceOf(FormData)
    expect(body.get('text')).toBe('سلام')
    expect(body.get('related_order_id')).toBe('8')
    expect(body.get('receipt')).toBe(receipt)
    expect(init.headers).toBeUndefined()
  })

  it('omits empty chat parts and builds encoded receipt URLs', async () => {
    apiFetchMock.mockResolvedValue(jsonResponse({ id: 1 }))
    await sendBrokerChatMessage(5, { text: '', related_order_id: null, receipt: null })
    const body = lastCall()[1].body as FormData
    expect(body.has('text')).toBe(false)
    expect(body.has('related_order_id')).toBe(false)
    expect(body.has('receipt')).toBe(false)

    expect(getBrokerReceiptUrl('a b/c')).toBe('/api/broker-console/chat/receipts/a%20b%2Fc')
  })
})

