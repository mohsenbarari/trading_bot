import { computed, reactive, ref } from 'vue'
import { routeRequestJson } from '../utils/routeRequest'
import type { SettlementType } from '../utils/settlementType'

export type RelationStatus = 'pending' | 'active' | 'expired' | 'revoked' | 'deleted' | string
export type CustomerTier = 'tier1' | 'tier2'
export type OwnerRelationDeleteAction = 'cancel-pending' | 'delete-relation' | 'delete-account'

export interface CustomerCommodityOption {
  id: number
  name: string
}

export interface CustomerRelation {
  id: number
  owner_user_id: number
  customer_user_id: number | null
  customer_account_name: string | null
  invitation_account_name: string | null
  mobile_number: string | null
  management_name: string
  customer_tier: CustomerTier
  commission_rate: number | null
  commodity_commissions: Record<string, number> | null
  min_trade_quantity: number | null
  max_trade_quantity: number | null
  max_daily_trades: number | null
  max_daily_commodity_volume: number | null
  status: RelationStatus
  registration_link?: string | null
  bot_registration_link?: string | null
  web_registration_link?: string | null
  web_short_link?: string | null
  sms_status?: string | null
  expires_at: string | null
  activated_at: string | null
  deleted_at: string | null
  created_at: string
}

export interface CustomerSessionSummary {
  id: string
  device_name: string
  device_ip: string | null
  platform: string
  home_server: string
  is_primary: boolean
  is_active: boolean
  created_at: string | null
  last_active_at: string | null
}

export interface CustomerSessionTerminateResponse {
  detail: string
  terminated_session_id: string
  promoted_primary_session_id: string | null
}

export interface CustomerTradeSummary {
  id: number
  trade_number: number
  trade_type: string
  settlement_type: SettlementType
  commodity_name: string
  quantity: number
  price: number
  status: string
  counterparty_name?: string | null
  created_at: string
}

export interface CustomerTradeStatsCommodity {
  commodity_id: number
  commodity_name: string
  total_quantity: number
}

export interface CustomerTradeStats {
  relation_id: number
  customer_user_id: number
  period_days: number
  from_date: string
  to_date: string
  trade_count: number
  total_quantity: number
  commission_profit_toman: number
  commodities: CustomerTradeStatsCommodity[]
  profit_calculation_note: string
}

export const MAX_CUSTOMER_COMMISSION_THOUSAND_TOMAN = 500_000

export function makeEmptyCustomerCreateForm() {
  return {
    management_name: '',
    mobile_number: '',
    customer_tier: 'tier1' as CustomerTier,
    commission_rate: '',
    commodity_commissions: {} as Record<string, string>,
    min_trade_quantity: '',
    max_trade_quantity: '',
    max_daily_trades: '',
    max_daily_commodity_volume: '',
  }
}

export function makeEmptyCustomerDetailEditForm() {
  return {
    customer_tier: '',
    commission_rate: '',
    commodity_commissions: {} as Record<string, string>,
    min_trade_quantity: '',
    max_trade_quantity: '',
    max_daily_trades: '',
    max_daily_commodity_volume: '',
  }
}

export function parseOwnerRelationApiError(payload: unknown, fallback: string) {
  if (typeof payload === 'object' && payload && 'detail' in payload) {
    const detail = (payload as { detail?: unknown }).detail
    if (typeof detail === 'string' && detail.trim()) {
      return detail
    }
  }
  return fallback
}

export function normalizeLatinDigits(value: string) {
  const persian = '۰۱۲۳۴۵۶۷۸۹'
  const arabic = '٠١٢٣٤٥٦٧٨٩'
  return String(value || '')
    .replace(/[۰-۹]/g, (digit) => String(persian.indexOf(digit)))
    .replace(/[٠-٩]/g, (digit) => String(arabic.indexOf(digit)))
}

export function normalizeOptionalNumber(value: string | number | null | undefined) {
  if (value == null) return null
  const cleaned = normalizeLatinDigits(String(value))
    .trim()
    .replace(/\u066C/g, '')
    .replace(/[\u066B,]/g, '.')
  if (!cleaned) return null
  const normalized = Number(cleaned)
  return Number.isFinite(normalized) ? normalized : null
}

export function normalizeCommissionRate(value: string | number | null | undefined) {
  const normalized = normalizeOptionalNumber(value)
  if (normalized === null) return 0
  return Math.min(100, Math.max(0, normalized))
}

export function parseCustomerCommissionThousandToman(
  value: string | number | null | undefined,
  commodityLabel: string,
): number | null {
  const raw = String(value ?? '').trim()
  if (!raw) return null
  const cleaned = normalizeLatinDigits(raw)
    .replace(/[\s,_٬،]/g, '')
    .replace(/٫/g, '.')
    .trim()
  if (!cleaned) return null
  if (!/^\d+$/.test(cleaned)) {
    throw new Error(`کمیسیون «${commodityLabel}» باید عدد صحیح نامنفی (به هزار تومان) باشد.`)
  }
  const amount = Number(cleaned)
  if (!Number.isSafeInteger(amount) || amount < 0 || amount > MAX_CUSTOMER_COMMISSION_THOUSAND_TOMAN) {
    throw new Error(`کمیسیون «${commodityLabel}» باید بین ۰ تا ۵۰۰٬۰۰۰ هزار تومان باشد.`)
  }
  return amount
}

export function formatCustomerCommissionToman(thousandToman: number | null | undefined): string {
  const amount = thousandToman == null || !Number.isFinite(Number(thousandToman)) ? 0 : Math.trunc(Number(thousandToman))
  return `${(amount * 1_000).toLocaleString('fa-IR')} تومان`
}

export function normalizeCommodityCommissionsMap(
  map: Record<string, number> | null | undefined,
): Record<string, number> {
  if (!map || typeof map !== 'object') return {}
  const entries: Array<[number, number]> = []
  for (const [key, value] of Object.entries(map)) {
    const id = Number(key)
    if (!Number.isInteger(id) || id <= 0) continue
    if (value == null || !Number.isFinite(Number(value))) continue
    const amount = Math.trunc(Number(value))
    if (amount >= 0) entries.push([id, amount])
  }
  entries.sort((a, b) => a[0] - b[0])
  const result: Record<string, number> = {}
  for (const [id, amount] of entries) {
    result[String(id)] = amount
  }
  return result
}

function parseCommodityCommissionsForm(
  rawMap: Record<string, string | number | null | undefined> | undefined,
  commodities: CustomerCommodityOption[] = [],
): Record<string, number> {
  const labelById = new Map<string, string>()
  for (const commodity of commodities) {
    labelById.set(String(commodity.id), commodity.name)
  }
  const entries: Array<[number, number]> = []
  for (const [rawKey, rawValue] of Object.entries(rawMap ?? {})) {
    const id = Number(rawKey)
    if (!Number.isInteger(id) || id <= 0) continue
    const label = labelById.get(String(id)) || `کالای ${id.toLocaleString('fa-IR')}`
    const parsed = parseCustomerCommissionThousandToman(rawValue, label)
    if (parsed !== null) {
      entries.push([id, parsed])
    }
  }
  entries.sort((a, b) => a[0] - b[0])
  const result: Record<string, number> = {}
  for (const [id, amount] of entries) {
    result[String(id)] = amount
  }
  return result
}

function areCommodityCommissionMapsEqual(
  left: Record<string, number>,
  right: Record<string, number>,
): boolean {
  const leftKeys = Object.keys(left)
  const rightKeys = Object.keys(right)
  if (leftKeys.length !== rightKeys.length) return false
  return leftKeys.every((key) => left[key] === right[key])
}

function parseCustomerOptionalNumber(value: string | number | null | undefined, label: string) {
  const rawValue = String(value ?? '').trim()
  if (!rawValue) return null
  const normalized = normalizeOptionalNumber(rawValue)
  if (normalized === null) {
    throw new Error(`مقدار «${label}» باید یک عدد معتبر باشد.`)
  }
  return normalized
}

export function buildCustomerPayload(
  form: {
    customer_tier: CustomerTier
    commission_rate?: string | number
    commodity_commissions?: Record<string, string | number | null | undefined>
    min_trade_quantity: string | number
    max_trade_quantity: string | number
    max_daily_trades: string | number
    max_daily_commodity_volume: string | number
  },
  commodities: CustomerCommodityOption[] = [],
) {
  const isTier2 = form.customer_tier === 'tier2'
  return {
    customer_tier: form.customer_tier,
    commission_rate: null,
    commodity_commissions: isTier2
      ? parseCommodityCommissionsForm(form.commodity_commissions, commodities)
      : null,
    min_trade_quantity: parseCustomerOptionalNumber(form.min_trade_quantity, 'حداقل مقدار معامله'),
    max_trade_quantity: parseCustomerOptionalNumber(form.max_trade_quantity, 'حداکثر مقدار معامله'),
    max_daily_trades: parseCustomerOptionalNumber(form.max_daily_trades, 'حداکثر تعداد روزانه'),
    max_daily_commodity_volume: parseCustomerOptionalNumber(
      form.max_daily_commodity_volume,
      'حداکثر حجم روزانه',
    ),
  }
}

export function buildCustomerDetailUpdatePayload(
  relation: CustomerRelation,
  detailEditForm: ReturnType<typeof makeEmptyCustomerDetailEditForm>,
  commodities: CustomerCommodityOption[] = [],
) {
  const payload: Record<string, string | number | null | Record<string, number>> = {}
  const requestedTier = detailEditForm.customer_tier as CustomerTier | ''
  const nextTier = requestedTier || relation.customer_tier
  if (requestedTier && requestedTier !== relation.customer_tier) {
    payload.customer_tier = requestedTier
  }

  if (nextTier === 'tier2') {
    const nextMap = parseCommodityCommissionsForm(detailEditForm.commodity_commissions, commodities)
    const currentMap = normalizeCommodityCommissionsMap(relation.commodity_commissions)
    const hasLegacyPercent =
      relation.commodity_commissions == null &&
      relation.commission_rate != null &&
      Number(relation.commission_rate) > 0
    const upgradedFromTier1 = relation.customer_tier !== 'tier2'
    const mapChanged = !areCommodityCommissionMapsEqual(nextMap, currentMap)
    const hasEnteredAnyTomanCommission = Object.keys(nextMap).length > 0
    if (
      upgradedFromTier1 ||
      (hasLegacyPercent && hasEnteredAnyTomanCommission) ||
      (!hasLegacyPercent && relation.commodity_commissions != null && mapChanged) ||
      (!hasLegacyPercent && relation.commodity_commissions == null && hasEnteredAnyTomanCommission)
    ) {
      payload.commodity_commissions = nextMap
      payload.commission_rate = null
    }
  } else if (requestedTier === 'tier1') {
    if (relation.commodity_commissions != null) {
      payload.commodity_commissions = null
    }
    if (relation.commission_rate !== null) {
      payload.commission_rate = null
    }
  }

  const numericFields = [
    'min_trade_quantity',
    'max_trade_quantity',
    'max_daily_trades',
    'max_daily_commodity_volume',
  ] as const
  const numericFieldLabels: Record<(typeof numericFields)[number], string> = {
    min_trade_quantity: 'حداقل مقدار معامله',
    max_trade_quantity: 'حداکثر مقدار معامله',
    max_daily_trades: 'حداکثر تعداد روزانه',
    max_daily_commodity_volume: 'حداکثر حجم روزانه',
  }
  for (const field of numericFields) {
    const rawValue = String(detailEditForm[field] ?? '').trim()
    if (!rawValue) {
      if (relation[field] !== null) {
        payload[field] = null
      }
      continue
    }

    const nextValue = normalizeOptionalNumber(rawValue)
    if (nextValue === null) {
      throw new Error(`مقدار «${numericFieldLabels[field]}» باید یک عدد معتبر باشد.`)
    }
    if (nextValue !== relation[field]) {
      payload[field] = nextValue
    }
  }

  return payload
}

interface OwnerCustomerRequestOptions {
  signal?: AbortSignal | null
  retryNetwork?: boolean
}

function requireArrayPayload<T>(payload: unknown, fallback: string): T[] {
  if (!Array.isArray(payload)) throw new Error(fallback)
  return payload as T[]
}

function requireObjectPayload<T>(payload: unknown, fallback: string): T {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error(fallback)
  return payload as T
}

export async function fetchSystemCommodities(options: OwnerCustomerRequestOptions = {}) {
  const payload = await routeRequestJson<unknown>('/api/commodities/', {
    ...(options.signal ? { signal: options.signal } : {}),
    errorContext: {
      scope: 'list',
      operation: 'load-list',
      fallbackMessage: 'دریافت فهرست کالاها ناموفق بود.',
    },
  })
  const rows = requireArrayPayload<Record<string, unknown>>(payload, 'پاسخ فهرست کالاها معتبر نبود.')
  return rows
    .filter((item) => item && Number.isInteger(Number(item.id)) && Number(item.id) > 0 && typeof item.name === 'string')
    .map((item) => ({ id: Number(item.id), name: String(item.name) }))
}

export async function fetchOwnerCustomerRelations(options: OwnerCustomerRequestOptions = {}) {
  const payload = await routeRequestJson<unknown>('/api/customers/owner-relations', {
    ...(options.signal ? { signal: options.signal } : {}),
    errorContext: {
      scope: 'list',
      operation: 'load-list',
      fallbackMessage: 'دریافت لیست مشتریان ناموفق بود.',
    },
  })
  return requireArrayPayload<CustomerRelation>(payload, 'پاسخ لیست مشتریان معتبر نبود.')
}

export async function fetchOwnerCustomerRelation(
  relationId: number,
  options: OwnerCustomerRequestOptions = {},
) {
  const payload = await routeRequestJson<unknown>(`/api/customers/owner-relations/${relationId}`, {
    ...(options.signal ? { signal: options.signal } : {}),
    errorContext: {
      scope: 'panel',
      operation: 'load-detail',
      fallbackMessage: 'دریافت پرونده مشتری ناموفق بود.',
    },
  })
  return requireObjectPayload<CustomerRelation>(payload, 'پاسخ پرونده مشتری معتبر نبود.')
}

export async function createOwnerCustomerRelation(
  payload: Record<string, unknown>,
  options: OwnerCustomerRequestOptions = {},
) {
  return routeRequestJson<CustomerRelation>('/api/customers/owner-relations', {
    method: 'POST',
    body: JSON.stringify(payload),
    ...(options.signal ? { signal: options.signal } : {}),
    errorContext: {
      scope: 'form',
      operation: 'submit',
      userInitiated: true,
      fallbackMessage: 'ایجاد مشتری ناموفق بود.',
    },
  })
}

export async function updateOwnerCustomerRelation(
  relationId: number,
  payload: Record<string, unknown>,
  options: OwnerCustomerRequestOptions = {},
) {
  return routeRequestJson<CustomerRelation>(`/api/customers/owner-relations/${relationId}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
    ...(options.signal ? { signal: options.signal } : {}),
    errorContext: {
      scope: 'form',
      operation: 'update',
      userInitiated: true,
      fallbackMessage: 'ویرایش مشتری ناموفق بود.',
    },
  })
}

export async function deleteOwnerCustomerRelation(
  relationId: number,
  expectedAction: OwnerRelationDeleteAction,
  fallback: string,
  options: OwnerCustomerRequestOptions = {},
) {
  return routeRequestJson<CustomerRelation>(
    `/api/customers/owner-relations/${relationId}?expected_action=${encodeURIComponent(expectedAction)}`,
    {
      method: 'DELETE',
      ...(options.signal ? { signal: options.signal } : {}),
      errorContext: {
        scope: 'action',
        operation: 'delete',
        userInitiated: true,
        fallbackMessage: fallback,
      },
    },
  )
}

export async function fetchOwnerCustomerSessions(
  relationId: number,
  options: OwnerCustomerRequestOptions = {},
) {
  const payload = await routeRequestJson<unknown>(
    `/api/customers/owner-relations/${relationId}/sessions`,
    {
      method: 'GET',
      ...(options.signal ? { signal: options.signal } : {}),
      errorContext: {
        scope: 'list',
        operation: 'load-detail',
        fallbackMessage: 'دریافت نشست‌های مشتری ناموفق بود.',
      },
    },
  )
  return requireArrayPayload<CustomerSessionSummary>(payload, 'پاسخ نشست‌های مشتری معتبر نبود.')
}

export async function terminateOwnerCustomerSession(
  relationId: number,
  sessionId: string,
  options: OwnerCustomerRequestOptions = {},
) {
  return routeRequestJson<CustomerSessionTerminateResponse>(
    `/api/customers/owner-relations/${relationId}/sessions/${sessionId}`,
    {
      method: 'DELETE',
      ...(options.signal ? { signal: options.signal } : {}),
      errorContext: {
        scope: 'action',
        operation: 'delete',
        userInitiated: true,
        fallbackMessage: 'پایان دادن نشست مشتری ناموفق بود.',
      },
    },
  )
}

export async function fetchOwnerCustomerTrades(
  customerUserId: number,
  options: OwnerCustomerRequestOptions & { limit?: number } = {},
) {
  const payload = await routeRequestJson<unknown>(
    `/api/trades/with/${customerUserId}?limit=${options.limit ?? 20}`,
    {
      ...(options.signal ? { signal: options.signal } : {}),
      errorContext: {
        scope: 'list',
        operation: 'load-detail',
        fallbackMessage: 'دریافت معاملات مشتری ناموفق بود.',
      },
    },
  )
  return requireArrayPayload<CustomerTradeSummary>(payload, 'پاسخ معاملات مشتری معتبر نبود.')
}

export async function fetchOwnerCustomerTradeStats(
  relationId: number,
  days: number,
  options: OwnerCustomerRequestOptions = {},
) {
  const payload = await routeRequestJson<unknown>(
    `/api/customers/owner-relations/${relationId}/trade-stats?days=${days}`,
    {
      ...(options.signal ? { signal: options.signal } : {}),
      errorContext: {
        scope: 'panel',
        operation: 'load-detail',
        fallbackMessage: 'دریافت آمار مشتری ناموفق بود.',
      },
    },
  )
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('پاسخ آمار مشتری معتبر نبود.')
  }
  return payload as CustomerTradeStats
}

export function useOwnerCustomers() {
  const relations = ref<CustomerRelation[]>([])
  const createForm = reactive(makeEmptyCustomerCreateForm())
  const detailEditForm = reactive(makeEmptyCustomerDetailEditForm())
  const selectedRelationId = ref<number | null>(null)

  const orderedRelations = computed(() => {
    const weight = (status: RelationStatus) => {
      if (status === 'pending') return 0
      if (status === 'active') return 1
      return 2
    }
    return [...relations.value].sort((left, right) => {
      const statusDiff = weight(left.status) - weight(right.status)
      if (statusDiff !== 0) return statusDiff
      return String(right.created_at).localeCompare(String(left.created_at))
    })
  })

  const pendingInvitationRelations = computed(() =>
    orderedRelations.value.filter((relation) => relation.status === 'pending'),
  )
  const manageableRelations = computed(() =>
    orderedRelations.value.filter((relation) => relation.status !== 'pending'),
  )
  const selectedRelation = computed(() => {
    if (selectedRelationId.value == null) return null
    return relations.value.find((relation) => relation.id === selectedRelationId.value) ?? null
  })

  return {
    relations,
    createForm,
    detailEditForm,
    selectedRelationId,
    orderedRelations,
    pendingInvitationRelations,
    manageableRelations,
    selectedRelation,
  }
}
