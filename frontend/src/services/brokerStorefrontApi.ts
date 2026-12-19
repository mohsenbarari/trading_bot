import { apiFetch } from '../utils/auth'

/**
 * Typed client for the broker storefront console (`/api/broker-console`).
 *
 * Every helper goes through `apiFetch` so bearer auth, 401 refresh and the
 * connection-state contract stay identical to the rest of the app. Media
 * endpoints (`storefront/logo`, `chat/receipts/{id}`) are bearer-protected and
 * must never be used directly as `<img src>`; use
 * `fetchAuthenticatedMediaBlobUrl` and revoke the returned object URL.
 */

export const SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE =
  'به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود.'

const BROKER_CONSOLE_BASE = '/api/broker-console'
const DEFAULT_ERROR_DETAIL = 'درخواست وب‌اپ اختصاصی انجام نشد. لطفا دوباره تلاش کنید.'

export class BrokerConsoleApiError extends Error {
  readonly status: number
  readonly code: string | null
  readonly detail: string

  constructor(status: number, detail: string, code: string | null = null) {
    super(detail)
    this.name = 'BrokerConsoleApiError'
    this.status = status
    this.code = code
    this.detail = detail
  }
}

export interface BrokerEligibility {
  eligible: boolean
  reason_code: string | null
  has_storefront: boolean
  base_domain: string
  subdomain_lock_message: string | null
}

export interface SubdomainCheckResult {
  normalized: string
  full_url: string | null
  valid: boolean
  available: boolean
  reason_code: string | null
  message: string | null
}

export type StorefrontOrderApprovalMode = 'manual_approval' | 'auto_approve'

export interface TradingStatusSummary {
  is_open: boolean
  manual_is_open: boolean
  schedule_enabled: boolean
  trading_days: string[]
  trading_open_time: string | null
  trading_close_time: string | null
  reason_code: string | null
  reason_label_fa: string
}

export interface SettlementDayInfo {
  weekday: string
  jalali_date: string
  label: string
}

export interface SettlementCalendarSummary {
  cash_visible: boolean
  cash_cutoff_time: string | null
  suggested_tomorrow: SettlementDayInfo
  suggested_day_after: SettlementDayInfo
  effective_tomorrow: SettlementDayInfo
  effective_day_after: SettlementDayInfo
  overrides?: {
    tomorrow_weekday: string | null
    tomorrow_date: string | null
    day_after_weekday: string | null
    day_after_date: string | null
  }
}

export interface BrokerStorefront {
  id: number
  subdomain: string
  full_url: string
  brand_name: string
  primary_color: string
  contact_phone: string | null
  contact_address: string | null
  welcome_note: string | null
  is_active: boolean
  is_trading_open: boolean
  order_approval_mode: StorefrontOrderApprovalMode
  order_timeout_seconds: number
  default_commission_rate: number
  default_commissions_toman?: Record<string, number>
  trading_schedule_enabled: boolean
  trading_days: string
  trading_open_time: string | null
  trading_close_time: string | null
  cash_cutoff_time: string | null
  tomorrow_weekday_override: string | null
  tomorrow_date_override: string | null
  day_after_weekday_override: string | null
  day_after_date_override: string | null
  market_header_message: string | null
  entry_notice_message: string | null
  effective_trading_open: boolean
  trading_status: TradingStatusSummary
  settlement_calendar: SettlementCalendarSummary
  version_id: number
  has_logo: boolean
  logo_url: string | null
  active_customer_count: number
  subdomain_locked: boolean
  subdomain_lock_message: string | null
}

export interface StorefrontCreatePayload {
  subdomain: string
  brand_name: string
  primary_color?: string | null
  contact_phone?: string | null
  contact_address?: string | null
  welcome_note?: string | null
}

export interface StorefrontUpdatePayload {
  subdomain?: string
  brand_name?: string
  primary_color?: string
  contact_phone?: string | null
  contact_address?: string | null
  welcome_note?: string | null
  is_trading_open?: boolean
  order_approval_mode?: StorefrontOrderApprovalMode
  order_timeout_seconds?: number
  default_commission_rate?: number
  default_commissions_toman?: Record<string, number | null>
  trading_schedule_enabled?: boolean
  trading_days?: string
  trading_open_time?: string | null
  trading_close_time?: string | null
  cash_cutoff_time?: string | null
  tomorrow_weekday_override?: string | null
  tomorrow_date_override?: string | null
  day_after_weekday_override?: string | null
  day_after_date_override?: string | null
  market_header_message?: string | null
  entry_notice_message?: string | null
}

export type StorefrontPricingMode = 'auto_market' | 'manual'
export type StorefrontSpreadType = 'fixed_toman' | 'percent'

export type SettlementKey = 'cash' | 'tomorrow' | 'day_after'

export interface SettlementPriceOverride {
  buy_toman: number
  sell_toman: number
}

export type SettlementPricesMap = Partial<Record<SettlementKey, SettlementPriceOverride | null>>

export interface CommodityCatalogItem {
  id: number
  name: string
  has_auto_pricing?: boolean
}

export interface BrokerCommodityLiveRow {
  settlement_type: string
  title: string
  label: string | null
  buy_price_toman: number | null
  sell_price_toman: number | null
  buy_available: boolean
  sell_available: boolean
  pricing_source: string
  pricing_regime: string
  auto_buy_price_toman?: number | null
  auto_sell_price_toman?: number | null
  manual_buy_price_toman?: number | null
  manual_sell_price_toman?: number | null
  is_manual_override?: boolean
  is_visible_to_customers?: boolean
}

export interface BrokerStorefrontCommodity {
  id: number
  storefront_id: number
  commodity_id: number
  commodity_name: string | null
  display_name: string | null
  display_order: number
  is_enabled: boolean
  pricing_mode: StorefrontPricingMode
  spread_type: StorefrontSpreadType
  buy_spread_value: number
  sell_spread_value: number
  manual_buy_price_toman: number | null
  manual_sell_price_toman: number | null
  min_quantity: number | null
  max_quantity: number | null
  default_commission_toman?: number
  has_auto_pricing?: boolean
  settlement_prices_toman?: SettlementPricesMap
  live_rows?: BrokerCommodityLiveRow[]
}

export interface CommodityUpsertPayload {
  display_name?: string | null
  display_order: number
  is_enabled: boolean
  pricing_mode: StorefrontPricingMode
  spread_type: StorefrontSpreadType
  buy_spread_value: number
  sell_spread_value: number
  manual_buy_price_toman?: number | null
  manual_sell_price_toman?: number | null
  min_quantity?: number | null
  max_quantity?: number | null
  default_commission_toman?: number | null
  settlement_prices_toman?: SettlementPricesMap
}

export interface BrokerCustomer {
  id: number
  storefront_id: number
  full_name: string
  mobile_number: string
  normalized_mobile_number: string
  commission_rate: number | null
  commodity_commissions_toman?: Record<string, number>
  min_trade_quantity: number | null
  max_trade_quantity: number | null
  max_daily_trades: number | null
  is_active: boolean
  trading_restricted_until: string | null
  notes: string | null
  custom_market_header_message?: string | null
  custom_entry_notice_message?: string | null
  created_at: string | null
}

export interface CustomerCreatePayload {
  full_name: string
  mobile_number: string
  commission_rate?: number | null
  commodity_commissions_toman?: Record<string, number | null>
  min_trade_quantity?: number | null
  max_trade_quantity?: number | null
  max_daily_trades?: number | null
  notes?: string | null
  custom_market_header_message?: string | null
  custom_entry_notice_message?: string | null
}

export interface CustomerUpdatePayload {
  full_name?: string
  commission_rate?: number | null
  commodity_commissions_toman?: Record<string, number | null>
  min_trade_quantity?: number | null
  max_trade_quantity?: number | null
  max_daily_trades?: number | null
  is_active?: boolean
  trading_restricted_until?: string | null
  notes?: string | null
  custom_market_header_message?: string | null
  custom_entry_notice_message?: string | null
}

export interface CustomerDeleteResult {
  deleted: boolean
  remaining_customer_count: number
  subdomain_locked: boolean
  subdomain_lock_message: string | null
}

export type BrokerOrderSide = 'buy' | 'sell'
export type BrokerOrderStatus = 'pending' | 'approved' | 'rejected' | 'expired'

export interface BrokerOrder {
  id: number
  order_public_id: string
  storefront_id: number
  broker_customer_id: number
  customer_name: string | null
  customer_mobile: string | null
  commodity_id: number
  commodity_name_snapshot: string
  side: BrokerOrderSide
  quantity: number
  base_reference_price_toman: number
  quoted_price_toman: number
  commission_rate_snapshot: number
  commission_amount_toman_snapshot?: number
  settlement_type?: 'cash' | 'tomorrow' | 'day_after'
  settlement_label_snapshot?: string | null
  total_amount_toman: number
  status: BrokerOrderStatus
  customer_note: string | null
  rejection_reason: string | null
  expires_at: string | null
  decided_at: string | null
  decided_by_user_id: number | null
  version_id: number
  created_at: string | null
}

export interface BrokerChatThread {
  customer_id: number
  customer_name: string
  mobile_number: string | null
  last_message_text: string | null
  has_receipt: boolean
  last_message_at: string | null
  unread_count: number
}

export interface BrokerChatMessage {
  id: number
  storefront_id: number
  broker_customer_id: number
  sender_role: 'broker' | 'customer'
  sender_user_id: number | null
  related_order_id: number | null
  text: string | null
  receipt_file_id: string | null
  receipt_mime_type: string | null
  receipt_size_bytes: number | null
  is_read_by_broker: boolean
  is_read_by_customer: boolean
  created_at: string | null
}

function readDetailMessage(payload: unknown): string | null {
  if (!payload || typeof payload !== 'object') return null
  const detail = (payload as { detail?: unknown }).detail
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  if (Array.isArray(detail)) {
    for (const entry of detail) {
      if (entry && typeof entry === 'object') {
        const message = (entry as { msg?: unknown }).msg
        if (typeof message === 'string' && message.trim()) return message.trim()
      }
    }
  }
  return null
}

async function readBrokerConsoleError(response: Response): Promise<BrokerConsoleApiError> {
  let payload: unknown = null
  try {
    payload = await response.json()
  } catch {
    payload = null
  }
  const detail = readDetailMessage(payload) || DEFAULT_ERROR_DETAIL
  const headerCode = response.headers?.get('x-error-code')
  const bodyCode =
    payload && typeof payload === 'object'
      ? (payload as { code?: unknown; error_code?: unknown }).code ??
        (payload as { error_code?: unknown }).error_code
      : null
  const code =
    typeof headerCode === 'string' && headerCode.trim()
      ? headerCode.trim()
      : typeof bodyCode === 'string' && bodyCode.trim()
        ? bodyCode.trim()
        : null
  return new BrokerConsoleApiError(response.status, detail, code)
}

async function requestJson<T>(url: string, init: RequestInit = {}): Promise<T> {
  const response = await apiFetch(url, init)
  if (!response.ok) {
    throw await readBrokerConsoleError(response)
  }
  if (response.status === 204) return null as T
  return (await response.json()) as T
}

function withQuery(
  path: string,
  params: Record<string, string | number | boolean | null | undefined>,
): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const query = search.toString()
  return query ? `${path}?${query}` : path
}

export function getBrokerEligibility(signal?: AbortSignal): Promise<BrokerEligibility> {
  return requestJson<BrokerEligibility>(`${BROKER_CONSOLE_BASE}/eligibility`, {
    method: 'GET',
    signal,
  })
}

export function checkSubdomainAvailability(
  slug: string,
  signal?: AbortSignal,
): Promise<SubdomainCheckResult> {
  return requestJson<SubdomainCheckResult>(
    withQuery(`${BROKER_CONSOLE_BASE}/subdomain-check`, { slug }),
    { method: 'GET', signal },
  )
}

export async function getBrokerStorefront(signal?: AbortSignal): Promise<BrokerStorefront | null> {
  const response = await apiFetch(`${BROKER_CONSOLE_BASE}/storefront`, {
    method: 'GET',
    signal,
  })
  if (response.status === 404) {
    const error = await readBrokerConsoleError(response)
    if (error.code === 'storefront_not_found') return null
    throw error
  }
  if (!response.ok) {
    throw await readBrokerConsoleError(response)
  }
  return (await response.json()) as BrokerStorefront
}

export function createBrokerStorefront(payload: StorefrontCreatePayload): Promise<BrokerStorefront> {
  return requestJson<BrokerStorefront>(`${BROKER_CONSOLE_BASE}/storefront`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateBrokerStorefront(payload: StorefrontUpdatePayload): Promise<BrokerStorefront> {
  return requestJson<BrokerStorefront>(`${BROKER_CONSOLE_BASE}/storefront`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export function uploadStorefrontLogo(file: File): Promise<BrokerStorefront> {
  const formData = new FormData()
  formData.append('file', file)
  return requestJson<BrokerStorefront>(`${BROKER_CONSOLE_BASE}/storefront/logo`, {
    method: 'POST',
    body: formData,
  })
}

export function deleteStorefrontLogo(): Promise<BrokerStorefront> {
  return requestJson<BrokerStorefront>(`${BROKER_CONSOLE_BASE}/storefront/logo`, {
    method: 'DELETE',
  })
}

/**
 * Resolves a bearer-protected media route into a temporary object URL. Callers
 * own the URL and must revoke it when the media changes or the component
 * unmounts.
 */
export async function fetchAuthenticatedMediaBlobUrl(
  url: string,
  signal?: AbortSignal,
): Promise<string> {
  const response = await apiFetch(url, { method: 'GET', signal })
  if (!response.ok) {
    throw await readBrokerConsoleError(response)
  }
  const blob = await response.blob()
  return URL.createObjectURL(blob)
}

export function getCommodityCatalog(signal?: AbortSignal): Promise<CommodityCatalogItem[]> {
  return requestJson<CommodityCatalogItem[]>(`${BROKER_CONSOLE_BASE}/commodities/catalog`, {
    method: 'GET',
    signal,
  })
}

export function getStorefrontCommodities(signal?: AbortSignal): Promise<BrokerStorefrontCommodity[]> {
  return requestJson<BrokerStorefrontCommodity[]>(`${BROKER_CONSOLE_BASE}/commodities`, {
    method: 'GET',
    signal,
  })
}

export function upsertStorefrontCommodity(
  commodityId: number,
  payload: CommodityUpsertPayload,
): Promise<BrokerStorefrontCommodity> {
  return requestJson<BrokerStorefrontCommodity>(
    `${BROKER_CONSOLE_BASE}/commodities/${encodeURIComponent(String(commodityId))}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )
}

export function syncEstimatorStorefrontCommodities(): Promise<BrokerStorefrontCommodity[]> {
  return requestJson<BrokerStorefrontCommodity[]>(
    `${BROKER_CONSOLE_BASE}/commodities/sync-estimator`,
    { method: 'POST' },
  )
}

export function deleteStorefrontCommodity(commodityId: number): Promise<{ deleted: boolean }> {
  return requestJson<{ deleted: boolean }>(
    `${BROKER_CONSOLE_BASE}/commodities/${encodeURIComponent(String(commodityId))}`,
    { method: 'DELETE' },
  )
}


export function getBrokerCustomers(
  params: { search?: string; include_inactive?: boolean } = {},
  signal?: AbortSignal,
): Promise<BrokerCustomer[]> {
  return requestJson<BrokerCustomer[]>(
    withQuery(`${BROKER_CONSOLE_BASE}/customers`, {
      search: params.search,
      include_inactive: params.include_inactive,
    }),
    { method: 'GET', signal },
  )
}

export function createBrokerCustomer(payload: CustomerCreatePayload): Promise<BrokerCustomer> {
  return requestJson<BrokerCustomer>(`${BROKER_CONSOLE_BASE}/customers`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateBrokerCustomer(
  customerId: number,
  payload: CustomerUpdatePayload,
): Promise<BrokerCustomer> {
  return requestJson<BrokerCustomer>(
    `${BROKER_CONSOLE_BASE}/customers/${encodeURIComponent(String(customerId))}`,
    {
      method: 'PATCH',
      body: JSON.stringify(payload),
    },
  )
}

export function deleteBrokerCustomer(customerId: number): Promise<CustomerDeleteResult> {
  return requestJson<CustomerDeleteResult>(
    `${BROKER_CONSOLE_BASE}/customers/${encodeURIComponent(String(customerId))}`,
    { method: 'DELETE' },
  )
}

export function getBrokerOrders(
  params: { status?: string; customer_id?: number; limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<BrokerOrder[]> {
  return requestJson<BrokerOrder[]>(
    withQuery(`${BROKER_CONSOLE_BASE}/orders`, {
      status: params.status,
      customer_id: params.customer_id,
      limit: params.limit,
      offset: params.offset,
    }),
    { method: 'GET', signal },
  )
}

export function approveBrokerOrder(orderId: number): Promise<BrokerOrder> {
  return requestJson<BrokerOrder>(
    `${BROKER_CONSOLE_BASE}/orders/${encodeURIComponent(String(orderId))}/approve`,
    { method: 'POST' },
  )
}

export function rejectBrokerOrder(
  orderId: number,
  reason?: string | null,
): Promise<BrokerOrder> {
  return requestJson<BrokerOrder>(
    `${BROKER_CONSOLE_BASE}/orders/${encodeURIComponent(String(orderId))}/reject`,
    {
      method: 'POST',
      body: JSON.stringify({ reason: reason ?? null }),
    },
  )
}

export function getBrokerChatThreads(signal?: AbortSignal): Promise<BrokerChatThread[]> {
  return requestJson<BrokerChatThread[]>(`${BROKER_CONSOLE_BASE}/chat/threads`, {
    method: 'GET',
    signal,
  })
}

export function getBrokerChatMessages(
  customerId: number,
  params: { before_id?: number; limit?: number } = {},
  signal?: AbortSignal,
): Promise<BrokerChatMessage[]> {
  return requestJson<BrokerChatMessage[]>(
    withQuery(
      `${BROKER_CONSOLE_BASE}/chat/customers/${encodeURIComponent(String(customerId))}/messages`,
      { before_id: params.before_id, limit: params.limit },
    ),
    { method: 'GET', signal },
  )
}

export function sendBrokerChatMessage(
  customerId: number,
  payload: { text?: string | null; related_order_id?: number | null; receipt?: File | null },
): Promise<BrokerChatMessage> {
  const formData = new FormData()
  if (typeof payload.text === 'string' && payload.text.length > 0) {
    formData.append('text', payload.text)
  }
  if (payload.related_order_id !== null && payload.related_order_id !== undefined) {
    formData.append('related_order_id', String(payload.related_order_id))
  }
  if (payload.receipt instanceof File) {
    formData.append('receipt', payload.receipt)
  }
  return requestJson<BrokerChatMessage>(
    `${BROKER_CONSOLE_BASE}/chat/customers/${encodeURIComponent(String(customerId))}/messages`,
    { method: 'POST', body: formData },
  )
}

export function getBrokerReceiptUrl(receiptFileId: string): string {
  return `${BROKER_CONSOLE_BASE}/chat/receipts/${encodeURIComponent(receiptFileId)}`
}

