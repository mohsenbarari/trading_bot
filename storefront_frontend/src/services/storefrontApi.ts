/**
 * Typed `/api/storefront/*` client with a single-flight refresh lock.
 *
 * Every request is same-origin and relative; the tenant is resolved by the
 * browser `Host` header, never by hardcoded domains.
 */

export type SettlementType = 'cash' | 'tomorrow' | 'day_after'

export interface SettlementDayInfo {
  weekday: string
  jalali_date: string
  label: string
}

export interface SettlementCalendarInfo {
  cash_visible: boolean
  cash_cutoff_time: string | null
  effective_tomorrow: SettlementDayInfo
  effective_day_after: SettlementDayInfo
}

export interface TradingStatusInfo {
  is_open: boolean
  manual_is_open: boolean
  schedule_enabled: boolean
  trading_days: string[]
  trading_open_time: string | null
  trading_close_time: string | null
  reason_code: string | null
  reason_label_fa: string
}

export interface EntryNoticeInfo {
  message: string | null
  tomorrow: SettlementDayInfo
  day_after: SettlementDayInfo
  cash_cutoff_time: string | null
  cash_visible: boolean
  notice_version_hash: string
}

export interface PriceBoardSettlementRow {
  settlement_type: SettlementType
  title: string
  weekday: string | null
  jalali_date: string | null
  label: string
  buy_price_toman: number | null
  sell_price_toman: number | null
  buy_available: boolean
  sell_available: boolean
  pricing_source: string
  pricing_regime?: string
}

export interface StorefrontPublicInfo {
  id: number
  subdomain: string
  full_url: string
  brand_name: string
  primary_color: string
  contact_phone: string | null
  contact_address: string | null
  welcome_note: string | null
  is_trading_open: boolean
  trading_status?: TradingStatusInfo
  settlement_calendar?: SettlementCalendarInfo
  market_header_message?: string | null
  entry_notice?: EntryNoticeInfo | null
  order_approval_mode: string
  order_timeout_seconds: number
  version_id: number
  has_logo: boolean
  logo_url: string | null
  icon_192_url: string | null
  icon_512_url: string | null
  manifest_url: string
}

export interface StorefrontBootstrapStorefront {
  id: number
  subdomain: string
  brand_name: string
  primary_color: string
  welcome_note: string | null
  contact_phone: string | null
  contact_address: string | null
  is_trading_open: boolean
  trading_status?: TradingStatusInfo
  settlement_calendar?: SettlementCalendarInfo
  market_header_message?: string | null
  entry_notice?: EntryNoticeInfo | null
  order_approval_mode: string
  order_timeout_seconds: number
  version_id: number
  has_logo: boolean
  logo_url: string | null
  icon_192_url: string | null
  icon_512_url: string | null
}

export interface StorefrontBootstrapPayload {
  storefront: StorefrontBootstrapStorefront
  base_url: string
}

export interface StorefrontCustomer {
  id: number
  storefront_id: number
  full_name: string
  mobile_number: string
  min_trade_quantity: number | null
  max_trade_quantity: number | null
  max_daily_trades: number | null
  is_active: boolean
  trading_restricted_until: string | null
  last_login_at: string | null
  market_header_message?: string | null
  entry_notice?: EntryNoticeInfo | null
}

export interface OtpRequestResult {
  sent: boolean
  expires_in_seconds: number
  cooldown_seconds: number
}

export interface AuthTokenResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  customer: StorefrontCustomer
}

export type OrderSide = 'buy' | 'sell'

export interface PriceBoardItem {
  commodity_id: number
  display_name: string
  commodity_name: string
  buy_price_toman: number | null
  sell_price_toman: number | null
  buy_available: boolean
  sell_available: boolean
  pricing_source: string
  min_quantity: number | null
  max_quantity: number | null
  rows?: PriceBoardSettlementRow[]
}

export interface PriceBoardResponse {
  is_trading_open: boolean
  generated_at: string
  items: PriceBoardItem[]
  trading_status?: TradingStatusInfo
  refresh_interval_seconds?: number
  market_header_message?: string | null
  entry_notice?: EntryNoticeInfo | null
  settlement_calendar?: SettlementCalendarInfo
}

export interface StorefrontOrder {
  id: number
  order_public_id: string
  storefront_id: number
  commodity_id: number
  commodity_name_snapshot: string
  side: string
  quantity: number
  quoted_price_toman: number
  settlement_type?: SettlementType
  settlement_label_snapshot?: string | null
  total_amount_toman: number
  status: string
  customer_note: string | null
  rejection_reason: string | null
  expires_at: string | null
  decided_at: string | null
  created_at: string | null
  version_id: number
}

export interface OrderCreateInput {
  commodity_id: number
  side: OrderSide
  settlement_type?: SettlementType
  quantity: number
  expected_price_toman?: number
  idempotency_key?: string
  customer_note?: string
}

export interface StorefrontChatMessage {
  id: number | null
  storefront_id: number
  broker_customer_id: number
  sender_role: string
  related_order_id: number | null
  text: string | null
  receipt_file_id: string | null
  receipt_mime_type: string | null
  receipt_size_bytes: number | null
  is_read_by_broker: boolean
  is_read_by_customer: boolean
  created_at: string | null
}

export class StorefrontApiError extends Error {
  readonly status: number
  readonly detail: string
  readonly code: string | null

  constructor(status: number, detail: string, code: string | null = null) {
    super(detail)
    this.name = 'StorefrontApiError'
    this.status = status
    this.detail = detail
    this.code = code
  }
}


export interface StorefrontApiConfig {
  readTokens?: () => { access_token: string; refresh_token: string } | null
  writeTokens?: (tokens: { access_token: string; refresh_token: string }) => void
  clearTokens?: () => void
  onSessionExpired?: (reason?: string) => void
  onStorefrontUnavailable?: () => void
}

interface TokenPair {
  access_token: string
  refresh_token: string
}

let accessToken: string | null = null
let refreshToken: string | null = null
let writeTokensHandler: StorefrontApiConfig['writeTokens'] | null = null
let clearTokensHandler: StorefrontApiConfig['clearTokens'] | null = null
let sessionExpiredHandler: StorefrontApiConfig['onSessionExpired'] | null = null
let storefrontUnavailableHandler: StorefrontApiConfig['onStorefrontUnavailable'] | null = null
let refreshPromise: Promise<string | null> | null = null
let lastRefreshFailure: StorefrontApiError | null = null
let sessionGeneration = 0

const BASE_PATH = '/api/storefront'

export function configureStorefrontApi(config: StorefrontApiConfig): void {
  sessionGeneration += 1
  writeTokensHandler = config.writeTokens ?? null
  clearTokensHandler = config.clearTokens ?? null
  sessionExpiredHandler = config.onSessionExpired ?? null
  storefrontUnavailableHandler = config.onStorefrontUnavailable ?? null
  const stored = config.readTokens?.() ?? null
  accessToken = stored?.access_token ?? null
  refreshToken = stored?.refresh_token ?? null
  refreshPromise = null
  lastRefreshFailure = null
}

export function getAccessToken(): string | null {
  return accessToken
}

export function hasSession(): boolean {
  return Boolean(accessToken && refreshToken)
}

export function setSessionTokens(tokens: TokenPair | null): void {
  accessToken = tokens?.access_token ?? null
  refreshToken = tokens?.refresh_token ?? null
  if (tokens) {
    writeTokensHandler?.(tokens)
  }
}

export function clearSessionTokens(notifyExpired = false, reason?: string): void {
  sessionGeneration += 1
  accessToken = null
  refreshToken = null
  refreshPromise = null
  clearTokensHandler?.()
  if (notifyExpired) sessionExpiredHandler?.(reason)
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback
}

function asNullableString(value: unknown): string | null {
  return typeof value === 'string' ? value : null
}

function asNumber(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function asBoolean(value: unknown, fallback = false): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function normalizeSettlementDayInfo(raw: unknown): SettlementDayInfo {
  const record = isRecord(raw) ? raw : {}
  return {
    weekday: asString(record.weekday),
    jalali_date: asString(record.jalali_date),
    label: asString(record.label),
  }
}

function normalizeSettlementCalendar(raw: unknown): SettlementCalendarInfo | undefined {
  if (!isRecord(raw)) return undefined
  return {
    cash_visible: asBoolean(raw.cash_visible, true),
    cash_cutoff_time: asNullableString(raw.cash_cutoff_time),
    effective_tomorrow: normalizeSettlementDayInfo(raw.effective_tomorrow),
    effective_day_after: normalizeSettlementDayInfo(raw.effective_day_after),
  }
}

function normalizeTradingStatus(raw: unknown): TradingStatusInfo | undefined {
  if (!isRecord(raw)) return undefined
  const tradingDays = Array.isArray(raw.trading_days)
    ? raw.trading_days.filter((day): day is string => typeof day === 'string')
    : []
  return {
    is_open: asBoolean(raw.is_open),
    manual_is_open: asBoolean(raw.manual_is_open),
    schedule_enabled: asBoolean(raw.schedule_enabled),
    trading_days: tradingDays,
    trading_open_time: asNullableString(raw.trading_open_time),
    trading_close_time: asNullableString(raw.trading_close_time),
    reason_code: asNullableString(raw.reason_code),
    reason_label_fa: asString(raw.reason_label_fa),
  }
}

function normalizeEntryNotice(raw: unknown): EntryNoticeInfo | null {
  if (!isRecord(raw)) return null
  return {
    message: asNullableString(raw.message),
    tomorrow: normalizeSettlementDayInfo(raw.tomorrow),
    day_after: normalizeSettlementDayInfo(raw.day_after),
    cash_cutoff_time: asNullableString(raw.cash_cutoff_time),
    cash_visible: asBoolean(raw.cash_visible, true),
    notice_version_hash: asString(raw.notice_version_hash),
  }
}

function normalizeBootstrapStorefront(
  raw: Record<string, unknown>,
): StorefrontBootstrapStorefront {
  return {
    id: asNumber(raw.id),
    subdomain: asString(raw.subdomain),
    brand_name: asString(raw.brand_name),
    primary_color: asString(raw.primary_color, '#8C5A00'),
    welcome_note: asNullableString(raw.welcome_note),
    contact_phone: asNullableString(raw.contact_phone),
    contact_address: asNullableString(raw.contact_address),
    is_trading_open: asBoolean(raw.is_trading_open),
    trading_status: normalizeTradingStatus(raw.trading_status),
    settlement_calendar: normalizeSettlementCalendar(raw.settlement_calendar),
    market_header_message: asNullableString(raw.market_header_message),
    entry_notice: normalizeEntryNotice(raw.entry_notice),
    order_approval_mode: asString(raw.order_approval_mode, 'manual_approval'),
    order_timeout_seconds: asNumber(raw.order_timeout_seconds, 60),
    version_id: asNumber(raw.version_id, 1),
    has_logo: asBoolean(raw.has_logo),
    logo_url: asNullableString(raw.logo_url),
    icon_192_url: asNullableString(raw.icon_192_url),
    icon_512_url: asNullableString(raw.icon_512_url),
  }
}

/** Parse the backend-injected bootstrap payload without ever throwing. */
export function readInjectedBootstrap(): StorefrontBootstrapPayload | null {
  if (typeof document === 'undefined') return null
  const element = document.getElementById('storefront-bootstrap')
  const raw = element?.textContent
  if (!raw) return null
  try {
    const parsed: unknown = JSON.parse(raw)
    if (!isRecord(parsed) || !isRecord(parsed.storefront)) return null
    const storefront = parsed.storefront
    if (typeof storefront.id !== 'number' || typeof storefront.brand_name !== 'string') {
      return null
    }
    return {
      storefront: normalizeBootstrapStorefront(storefront),
      base_url: asString(parsed.base_url),
    }
  } catch {
    return null
  }
}

export function bootstrapToPublicInfo(
  payload: StorefrontBootstrapPayload,
): StorefrontPublicInfo {
  return {
    ...payload.storefront,
    full_url: payload.base_url,
    manifest_url: '/manifest.webmanifest',
  }
}

async function readErrorDetail(
  response: Response,
): Promise<{ detail: string; code: string | null }> {
  let detail = ''
  let code = response.headers.get('X-Error-Code')
  try {
    const data: unknown = await response.json()
    if (isRecord(data)) {
      if (typeof data.detail === 'string') {
        detail = data.detail
      } else if (Array.isArray(data.detail)) {
        detail = data.detail
          .map((entry) =>
            isRecord(entry) && typeof entry.msg === 'string' ? entry.msg : '',
          )
          .filter((entry) => entry.length > 0)
          .join(' ')
      }
      if (!code && typeof data.code === 'string') code = data.code
    }
  } catch {
    // Non-JSON error bodies fall back to a generic message.
  }
  if (!detail) detail = `خطای ارتباط با سرور (${response.status})`
  return { detail, code: code ?? null }
}

async function toApiError(response: Response): Promise<StorefrontApiError> {
  const { detail, code } = await readErrorDetail(response)
  const error = new StorefrontApiError(response.status, detail, code)
  if (response.status === 503 && code === 'storefront_suspended') {
    storefrontUnavailableHandler?.()
  } else if (response.status === 403 && code === 'customer_inactive') {
    clearSessionTokens(true, detail)
  }
  return error
}

function buildHeaders(init: RequestInit): Headers {
  const headers = new Headers(init.headers)
  const isFormData =
    typeof FormData !== 'undefined' && init.body instanceof FormData
  if (
    init.body !== undefined &&
    init.body !== null &&
    !isFormData &&
    !headers.has('Content-Type')
  ) {
    headers.set('Content-Type', 'application/json')
  }
  headers.set('Accept', 'application/json')
  return headers
}

async function publicRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_PATH}${path}`, {
    ...init,
    headers: buildHeaders(init),
  })
  if (!response.ok) throw await toApiError(response)
  return (await response.json()) as T
}

async function authorizedFetch(
  path: string,
  init: RequestInit = {},
  allowRetry = true,
): Promise<Response> {
  const headers = buildHeaders(init)
  const token = accessToken
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(`${BASE_PATH}${path}`, { ...init, headers })
  if (response.status === 401 && allowRetry) {
    const refreshedToken = await refreshAccessToken()
    if (!refreshedToken) {
      if (lastRefreshFailure) throw lastRefreshFailure
      throw new StorefrontApiError(
        401,
        'نشست شما منقضی شده است؛ لطفاً دوباره وارد شوید.',
        'invalid_storefront_token',
      )
    }
    return authorizedFetch(path, init, false)
  }
  if (response.status === 401 && !allowRetry) {
    clearSessionTokens(true)
  }
  return response
}

async function authorizedJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await authorizedFetch(path, init)
  if (!response.ok) throw await toApiError(response)
  return (await response.json()) as T
}

/**
 * Refresh the access token exactly once, even under concurrent 401 responses.
 * The backend rotates the refresh token immediately, so parallel refreshes with
 * the same token would invalidate the session.
 */
export function refreshAccessToken(): Promise<string | null> {
  if (refreshPromise) return refreshPromise
  const currentRefreshToken = refreshToken
  if (!currentRefreshToken) {
    lastRefreshFailure = null
    clearSessionTokens(true)
    return Promise.resolve(null)
  }
  const generation = sessionGeneration
  lastRefreshFailure = null
  refreshPromise = (async () => {
    try {
      const response = await fetch(`${BASE_PATH}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ refresh_token: currentRefreshToken }),
      })
      if (!response.ok) {
        const error = await toApiError(response)
        lastRefreshFailure = error
        if (response.status === 401 || response.status === 403) {
          if (generation === sessionGeneration) {
            clearSessionTokens(true, error.detail)
          }
        }
        return null
      }
      const data = (await response.json()) as AuthTokenResponse
      if (
        typeof data.access_token !== 'string' ||
        typeof data.refresh_token !== 'string' ||
        !data.access_token ||
        !data.refresh_token
      ) {
        lastRefreshFailure = new StorefrontApiError(
          401,
          'نشست شما منقضی شده است؛ لطفاً دوباره وارد شوید.',
          'invalid_storefront_token',
        )
        if (generation === sessionGeneration) {
          clearSessionTokens(true)
        }
        return null
      }
      if (generation !== sessionGeneration) {
        return null
      }
      setSessionTokens({
        access_token: data.access_token,
        refresh_token: data.refresh_token,
      })
      return data.access_token
    } catch {
      // Transient network failure: keep the session so a later retry can work.
      return null
    } finally {
      refreshPromise = null
    }
  })()
  return refreshPromise
}



export function getPublicBootstrap(signal?: AbortSignal): Promise<StorefrontPublicInfo> {
  return publicRequest<StorefrontPublicInfo>('/public/bootstrap', { signal })
}

export function requestOtp(
  mobileNumber: string,
  signal?: AbortSignal,
): Promise<OtpRequestResult> {
  return publicRequest<OtpRequestResult>('/auth/request-otp', {
    method: 'POST',
    body: JSON.stringify({ mobile_number: mobileNumber }),
    signal,
  })
}

export async function verifyOtp(
  mobileNumber: string,
  code: string,
  signal?: AbortSignal,
): Promise<AuthTokenResponse> {
  const tokens = await publicRequest<AuthTokenResponse>('/auth/verify-otp', {
    method: 'POST',
    body: JSON.stringify({ mobile_number: mobileNumber, code }),
    signal,
  })
  setSessionTokens({
    access_token: tokens.access_token,
    refresh_token: tokens.refresh_token,
  })
  return tokens
}

export async function logout(): Promise<void> {
  const body = refreshToken
    ? JSON.stringify({ refresh_token: refreshToken })
    : undefined
  try {
    await authorizedFetch('/auth/logout', { method: 'POST', body }, false)
  } catch {
    // Logout is best-effort; local session cleanup always happens below.
  } finally {
    clearSessionTokens(false)
  }
}

export function getMe(signal?: AbortSignal): Promise<StorefrontCustomer> {
  return authorizedJson<StorefrontCustomer>('/me', { signal })
}

export function getPrices(signal?: AbortSignal): Promise<PriceBoardResponse> {
  return authorizedJson<PriceBoardResponse>('/prices', { signal })
}

export function createOrder(input: OrderCreateInput): Promise<StorefrontOrder> {
  return authorizedJson<StorefrontOrder>('/orders', {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export interface OrderListQuery {
  status?: string
  limit?: number
  offset?: number
}

export function getOrders(
  query: OrderListQuery = {},
  signal?: AbortSignal,
): Promise<StorefrontOrder[]> {
  const params = new URLSearchParams()
  if (query.status) params.set('status', query.status)
  if (typeof query.limit === 'number') params.set('limit', String(query.limit))
  if (typeof query.offset === 'number') params.set('offset', String(query.offset))
  const suffix = params.toString() ? `?${params.toString()}` : ''
  return authorizedJson<StorefrontOrder[]>(`/orders${suffix}`, { signal })
}

export interface ChatMessageQuery {
  beforeId?: number | null
  limit?: number
}

export function getChatMessages(
  query: ChatMessageQuery = {},
  signal?: AbortSignal,
): Promise<StorefrontChatMessage[]> {
  const params = new URLSearchParams()
  if (typeof query.beforeId === 'number') {
    params.set('before_id', String(query.beforeId))
  }
  if (typeof query.limit === 'number') params.set('limit', String(query.limit))
  const suffix = params.toString() ? `?${params.toString()}` : ''
  return authorizedJson<StorefrontChatMessage[]>(`/chat/messages${suffix}`, {
    signal,
  })
}

export interface SendChatMessageInput {
  text?: string
  relatedOrderId?: number | null
  receipt?: File | null
}

export function sendChatMessage(
  input: SendChatMessageInput,
): Promise<StorefrontChatMessage> {
  const form = new FormData()
  if (typeof input.text === 'string' && input.text.trim().length > 0) {
    form.set('text', input.text.trim())
  }
  if (typeof input.relatedOrderId === 'number') {
    form.set('related_order_id', String(input.relatedOrderId))
  }
  if (input.receipt) form.set('receipt', input.receipt)
  // Never set Content-Type manually for multipart bodies.
  return authorizedJson<StorefrontChatMessage>('/chat/messages', {
    method: 'POST',
    body: form,
  })
}

export async function fetchAuthenticatedReceiptBlobUrl(
  receiptFileId: string,
  signal?: AbortSignal,
): Promise<string> {
  const response = await authorizedFetch(
    `/chat/receipts/${encodeURIComponent(receiptFileId)}`,
    { signal },
  )
  if (!response.ok) throw await toApiError(response)
  const blob = await response.blob()
  return URL.createObjectURL(blob)
}

export function isPriceChangedError(error: unknown): error is StorefrontApiError {
  return error instanceof StorefrontApiError && error.code === 'price_changed'
}
