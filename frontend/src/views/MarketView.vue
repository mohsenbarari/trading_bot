<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, watch, nextTick } from 'vue'
import { Bell, BellOff, ChevronDown, Loader2, Send } from 'lucide-vue-next'
import { useOffers } from '../composables/useOffers'
import { useWebSocket } from '../composables/useWebSocket'
import { pushBackState, popBackState, clearBackStack } from '../composables/useBackButton'
import OffersList from '../components/OffersList.vue'
import OfferPreviewModal from '../components/OfferPreviewModal.vue'
import CommodityInferenceSelectionModal from '../components/CommodityInferenceSelectionModal.vue'
import { AppEmptyState, AppFilterChips, AppIconButton, AppLoadingState, AppStatusBadge } from '../components/ui'
import { apiFetch, apiFetchJson } from '../utils/auth'
import { cacheCurrentUserSummary, currentUserSummary } from '../utils/currentUser'
import { createHttpErrorFromResponse, getUserFacingErrorMessage } from '../utils/httpErrorPolicy'
import { buildOfferDraftText } from '../utils/offerDraftText'
import { normalizeSettlementType, offerSettlementLabel, type SettlementType } from '../utils/settlementType'
import { fetchNotificationPreferences, updateNotificationPreferences } from '../services/webPush'

interface Commodity {
  id: number
  name: string
}

interface TradingSettings {
  offer_min_quantity: number
  offer_max_quantity: number
  lot_min_size: number
  lot_max_count: number
  offer_expiry_minutes: number
}

interface ParsedOfferPreview {
  trade_type: 'buy' | 'sell'
  settlement_type: SettlementType
  commodity_id: number | null
  commodity_name: string | null
  commodity_resolution?: 'EXPLICIT' | 'INFERRED' | 'OMITTED' | 'UNRESOLVED' | 'LOW_DATE_HINT' | 'PACK_HINT' | 'UNKNOWN'
  low_date_hint?: boolean
  pack_hint?: boolean
  quantity: number
  price: number
  is_wholesale: boolean
  auto_floating_lots?: boolean
  lot_sizes: number[] | null
  notes: string | null
  is_conditional?: boolean
  condition_severity_score?: number
  commodity_inference?: CoinInferencePreview
}

interface CoinInferenceShadowCandidate {
  commodity_id: number
  commodity_code: string
  commodity_name: string
  center_project_price: number
  lower_project_price: number
  upper_project_price: number
  confidence: string
  distance_to_center_relative: number
}

interface CoinInferencePreview {
  mode: 'SHADOW_ONLY' | 'SELECTABLE'
  status: 'AUTO_SELECT' | 'CONFIRM' | 'ABSTAIN'
  decision_key: string | null
  snapshot_generated_at_utc: string | null
  snapshot_receipt: string | null
  reason: string | null
  candidates: CoinInferenceShadowCandidate[]
  edit_candidates?: Array<Pick<CoinInferenceShadowCandidate, 'commodity_id' | 'commodity_code' | 'commodity_name'>>
}

interface OfferPriceWarning {
  error_code: string
  title: string
  detail: string
  message: string
  warning_type: string
  reference_label: string
  reference_price: number
  proposed_price: number
  difference_percent: number
}

interface RecentOfferSummary {
  id: number
  offer_public_id: string
  offer_type: 'buy' | 'sell'
  settlement_type: SettlementType
  commodity_id: number
  commodity_name: string
  quantity: number
  remaining_quantity: number
  raw_price: number
  price: number
  is_wholesale: boolean
  lot_sizes: number[] | null
  original_lot_sizes: number[] | null
  notes: string | null
  status: 'active' | 'completed' | 'cancelled' | 'expired'
  created_at: string
  expired_at?: string | null
}

interface MarketRuntimeState {
  is_open: boolean
  active_web_notice_visible: boolean
  offers_since_last_open: number
  last_transition_at: string | null
  next_transition_at: string | null
}

interface AdminMarketMessage {
  id: number
  content: string
  is_active: boolean
  published_at: string
}

type CustomerTierValue = 'tier1' | 'tier2' | null
type MarketFilterType = 'all' | 'buy' | 'sell' | 'my'
type SettlementFilterType = 'all' | SettlementType

function normalizeCustomerTier(raw: unknown): CustomerTierValue {
  return raw === 'tier1' || raw === 'tier2' ? raw : null
}

const MARKET_CLOSED_DETAIL = 'بازار در حال حاضر بسته است. لطفاً در زمان فعال بودن بازار اقدام کنید.'
const initialCurrentUserSummary = currentUserSummary.value
const MARKET_HISTORY_OFFERS_PAGE_SIZE = 25

const {
  offers,
  isLoading,
  isLoadingMore: activeOffersLoading,
  error: activeOffersError,
  paginationError: activeOffersPaginationError,
  hasMore: hasMoreActiveOffers,
  fetchOffers,
  loadMoreOffers,
  setFilters: setActiveOfferFilters,
  startPolling,
  stopPolling,
} = useOffers()
const { on: wsOn, off: wsOff } = useWebSocket()
const currentUserId = ref<number | undefined>(initialCurrentUserSummary?.id)
const currentUserCustomerTier = ref<CustomerTierValue>(normalizeCustomerTier(initialCurrentUserSummary?.customer_tier))
const currentUserIsAccountant = ref(initialCurrentUserSummary?.is_accountant === true)
const currentUserLoaded = ref(Boolean(initialCurrentUserSummary))
const marketHistoryOffers = ref<any[]>([])
const marketHistoryOffersLoading = ref(false)
const marketHistoryOffersRefreshQueued = ref(false)
const marketHistoryOffersSkip = ref(0)
const hasMoreMarketHistoryOffers = ref(false)
const marketRuntime = ref<MarketRuntimeState>({
  is_open: true,
  active_web_notice_visible: false,
  offers_since_last_open: 0,
  last_transition_at: null,
  next_transition_at: null,
})

const filterType = ref<MarketFilterType>('all')
const settlementFilterType = ref<SettlementFilterType>('all')
const commodityFilterType = ref('all')

const filteredOffers = computed(() => {
  const list = offers.value || []
  return list.filter((offer) => matchesMarketFilters(offer))
})
const filteredMarketHistoryOffers = computed(() => {
  return marketHistoryOffers.value.filter((offer) => matchesMarketFilters(offer))
})
const visibleMarketOffers = computed(() => {
  const activeIds = new Set(filteredOffers.value.map((offer) => Number(offer.id)))
  return [
    ...filteredOffers.value,
    ...filteredMarketHistoryOffers.value.filter((offer) => !activeIds.has(Number(offer.id))),
  ]
})

const commodities = ref<Commodity[]>([])
const commoditiesLoading = ref(false)
const commodityFilterOptions = computed(() => [
  { key: 'all', label: 'همه کالاها' },
  ...commodities.value.map((commodity) => ({
    key: String(commodity.id),
    label: commodity.name,
  })),
])
const tradingSettings = ref<TradingSettings>({
  offer_min_quantity: 1,
  offer_max_quantity: 1000,
  lot_min_size: 5,
  lot_max_count: 5,
  offer_expiry_minutes: 60
})

// Text Offer State
const offerText = ref('')
const parseError = ref('')
const isSubmitting = ref(false)
const pendingOfferPreview = ref<ParsedOfferPreview | null>(null)
const pendingCommodityInference = ref<ParsedOfferPreview | null>(null)
const pendingPartialOfferDraft = ref<Record<string, unknown> | null>(null)
const previewError = ref('')
const previewWarning = ref<OfferPriceWarning | null>(null)
const republishedFromOfferId = ref<number | null>(null)
const republishedFromOfferPublicId = ref<string | null>(null)
const pendingOfferIdempotencyKey = ref<string | null>(null)
let offerPreviewConfirmLocked = false
const recentOffers = ref<RecentOfferSummary[]>([])
const recentOffersOpen = ref(false)
const recentOffersLoading = ref(false)
const recentOffersError = ref('')
const recentOffersRef = ref<HTMLElement | null>(null)
const recentOffersDropdownRef = ref<HTMLElement | null>(null)
const recentOffersToggleRef = ref<any>(null)
const recentOffersOpenDirection = ref<'above' | 'below'>('above')
const recentOffersDropdownStyle = ref<Record<string, string>>({})
const offerInputRef = ref<HTMLTextAreaElement | null>(null)
const marketContentRef = ref<HTMLElement | null>(null)
const savedMarketScrollTop = ref(0)
const adminMarketMessage = ref<AdminMarketMessage | null>(null)
const adminMarketMessageExpanded = ref(false)
const marketOfferPushEnabled = ref(true)
const marketOfferPushLoading = ref(false)
const marketOfferPushSaving = ref(false)
const marketOfferPushError = ref('')
const isTier2Customer = computed(() => currentUserCustomerTier.value === 'tier2')
const canViewExpiredMarketOffers = computed(() => (
  currentUserLoaded.value
  && !currentUserIsAccountant.value
))
const visibleTabs = computed<MarketFilterType[]>(() => (
  isTier2Customer.value ? ['all', 'buy', 'sell'] : ['all', 'buy', 'sell', 'my']
))
const marketFilterLabels: Record<MarketFilterType, string> = {
  all: 'همه',
  buy: 'خریدار',
  sell: 'فروشنده',
  my: 'لفظ‌های شما',
}
const visibleFilterOptions = computed(() => visibleTabs.value.map((tab) => ({
  key: tab,
  label: marketFilterLabels[tab],
})))
const settlementFilterOptions: Array<{ key: SettlementFilterType; label: string }> = [
  { key: 'all', label: 'همه تسویه‌ها' },
  { key: 'cash', label: 'نقد حاضر' },
  { key: 'tomorrow', label: 'فردا' },
  { key: 'day_after_tomorrow', label: 'پس‌فردا' },
]
const isMarketOpen = computed(() => marketRuntime.value.is_open)
const hasActiveMarketFilters = computed(() => (
  filterType.value !== 'all'
  || settlementFilterType.value !== 'all'
  || commodityFilterType.value !== 'all'
))

function resetMarketFilters() {
  filterType.value = 'all'
  settlementFilterType.value = 'all'
  commodityFilterType.value = 'all'
}
const showMarketNotice = computed(() => !marketRuntime.value.is_open || marketRuntime.value.active_web_notice_visible)
const marketNoticeText = computed(() => (marketRuntime.value.is_open ? 'شروع فعالیت بازار' : 'پایان فعالیت بازار'))
const marketInputPlaceholder = computed(() => (isMarketOpen.value ? randomPlaceholder.value : 'بازار بسته است'))
const marketOfferPushButtonLabel = computed(() => (
  marketOfferPushEnabled.value
    ? 'خاموش کردن اعلان آفرهای بازار'
    : 'روشن کردن اعلان آفرهای بازار'
))
const shouldCollapseAdminMarketMessage = computed(() => (
  !!adminMarketMessage.value
  && isMarketOpen.value
  && filteredOffers.value.length > 0
  && !adminMarketMessageExpanded.value
))

function matchesMarketFilter(offer: any, filter: MarketFilterType) {
  if (filter === 'all') return true
  if (filter === 'my') return offer?.is_own_offer === true
  return offer?.offer_type === filter
}

function matchesMarketFilters(offer: any) {
  if (!matchesMarketFilter(offer, filterType.value)) return false
  if (
    settlementFilterType.value !== 'all'
    && normalizeSettlementType(offer?.settlement_type) !== settlementFilterType.value
  ) return false
  if (
    commodityFilterType.value !== 'all'
    && Number(offer?.commodity_id) !== Number(commodityFilterType.value)
  ) return false
  return true
}

function currentActiveOfferFilters() {
  return {
    offerType: filterType.value === 'buy' || filterType.value === 'sell'
      ? filterType.value
      : undefined,
    settlementType: settlementFilterType.value === 'all'
      ? undefined
      : settlementFilterType.value,
    commodityId: commodityFilterType.value === 'all'
      ? undefined
      : Number(commodityFilterType.value),
    ownOnly: filterType.value === 'my',
  }
}

async function retryActiveOfferLoad() {
  if (activeOffersPaginationError.value && offers.value.length > 0) {
    await loadMoreOffers()
    return
  }
  await fetchOffers()
}

// Computed
const randomPlaceholder = computed(() => {
  if (!commodities.value || commodities.value.length === 0) {
    return 'مثال: خ سکه 30 عدد 125000'
  }
  const comm = commodities.value[Math.floor(Math.random() * commodities.value.length)]
  return `خ ${comm?.name || 'کالا'} 50 عدد 125000`
})

// API Helpers
async function fetchCommodities() {
    commoditiesLoading.value = true
    try {
        const res = await apiFetch('/api/commodities/')
        if (res.ok) commodities.value = await res.json()
    } catch (e) {
        console.error('Failed to load commodities', e)
    } finally {
        commoditiesLoading.value = false
    }
}

async function fetchTradingSettings() {
    try {
        const res = await apiFetch('/api/trading-settings/')
        if (res.ok) tradingSettings.value = await res.json()
    } catch (e) {
        console.error('Failed to load settings', e)
    }
}

async function fetchMarketState() {
    try {
        const res = await apiFetch('/api/trading-settings/market-state')
        if (res.ok) {
            const data = await res.json()
            marketRuntime.value = {
              ...marketRuntime.value,
              ...data,
            }
        }
    } catch (e) {
        console.error('Failed to load market state', e)
    }
}

async function fetchMarketNotificationPreferences() {
  marketOfferPushLoading.value = true
  marketOfferPushError.value = ''
  try {
    const preferences = await fetchNotificationPreferences()
    marketOfferPushEnabled.value = preferences?.market_offer_push_enabled !== false
  } catch (e) {
    console.error('Failed to load notification preferences', e)
    marketOfferPushError.value = 'وضعیت اعلان بازار دریافت نشد.'
  } finally {
    marketOfferPushLoading.value = false
  }
}

async function toggleMarketOfferPush() {
  if (marketOfferPushLoading.value || marketOfferPushSaving.value) return
  marketOfferPushSaving.value = true
  marketOfferPushError.value = ''
  const nextEnabled = !marketOfferPushEnabled.value
  try {
    const preferences = await updateNotificationPreferences({
      market_offer_push_enabled: nextEnabled,
    })
    marketOfferPushEnabled.value = preferences?.market_offer_push_enabled !== false
  } catch (e) {
    console.error('Failed to update notification preferences', e)
    marketOfferPushError.value = 'تغییر وضعیت اعلان بازار ذخیره نشد.'
  } finally {
    marketOfferPushSaving.value = false
  }
}

function normalizeMarketHistoryOffer(offer: any) {
  if (!offer || typeof offer !== 'object') return offer
  return {
    ...offer,
    is_read_only: offer.is_read_only !== false,
  }
}

function clearMarketHistoryOffers() {
  marketHistoryOffers.value = []
  marketHistoryOffersSkip.value = 0
  hasMoreMarketHistoryOffers.value = false
  marketHistoryOffersLoading.value = false
}

async function fetchMarketHistoryOffers(options: { reset?: boolean; silent?: boolean } = {}) {
  if (!canViewExpiredMarketOffers.value) {
    clearMarketHistoryOffers()
    return
  }
  if (marketHistoryOffersLoading.value) {
    if (options.reset !== false) {
      marketHistoryOffersRefreshQueued.value = true
    }
    return
  }

  const reset = options.reset !== false
  const skip = reset ? 0 : marketHistoryOffersSkip.value
  marketHistoryOffersLoading.value = true
  if (reset) {
    marketHistoryOffersRefreshQueued.value = false
  }
  try {
    const response = await apiFetch(
      `/api/offers/market-history?skip=${skip}&limit=${MARKET_HISTORY_OFFERS_PAGE_SIZE}`,
      {
        cache: 'no-store',
        retryNetwork: false,
      },
    )
    if (!response.ok) {
      throw await createHttpErrorFromResponse(response, {
        surface: 'market',
        scope: 'list',
        operation: reset ? 'load-list' : 'background-refresh',
        preserveExistingData: true,
        resourceLabel: 'تاریخچه لفظ‌های بازار',
        fallbackMessage: 'دریافت تاریخچه لفظ‌های بازار ممکن نشد.',
      })
    }
    const payload = await response.json()
    const rows = Array.isArray(payload) ? payload.map(normalizeMarketHistoryOffer) : []
    if (reset) {
      marketHistoryOffers.value = rows
      marketHistoryOffersSkip.value = rows.length
    } else {
      const existingIds = new Set(marketHistoryOffers.value.map((offer) => Number(offer.id)))
      const nextRows = rows.filter((offer) => !existingIds.has(Number(offer.id)))
      marketHistoryOffers.value = [...marketHistoryOffers.value, ...nextRows]
      marketHistoryOffersSkip.value += rows.length
    }
    hasMoreMarketHistoryOffers.value = rows.length === MARKET_HISTORY_OFFERS_PAGE_SIZE
  } catch (e) {
    console.error('Failed to load market history offers', e)
  } finally {
    marketHistoryOffersLoading.value = false
    if (marketHistoryOffersRefreshQueued.value && canViewExpiredMarketOffers.value) {
      marketHistoryOffersRefreshQueued.value = false
      void fetchMarketHistoryOffers({ reset: true, silent: true })
    }
  }
}

async function loadMoreExpiredMarketOffers() {
  await fetchMarketHistoryOffers({ reset: false })
}

  async function fetchAdminMarketMessage() {
    try {
      const res = await apiFetch('/api/admin-messages/market/current')
      if (res.ok) {
        const data = await res.json()
        adminMarketMessage.value = data && typeof data.content === 'string' ? data : null
        adminMarketMessageExpanded.value = false
      }
    } catch (e) {
      console.error('Failed to load admin market message', e)
    }
  }

function applyMarketRuntimePatch(patch: Partial<MarketRuntimeState>) {
  marketRuntime.value = {
    ...marketRuntime.value,
    ...patch,
  }
}

function handleMarketOpened(data: Partial<MarketRuntimeState> | undefined) {
  applyMarketRuntimePatch({
    is_open: true,
    active_web_notice_visible: data?.active_web_notice_visible ?? true,
    offers_since_last_open: data?.offers_since_last_open ?? 0,
    last_transition_at: data?.last_transition_at ?? marketRuntime.value.last_transition_at,
  })
  closeRecentOffersMenu()
  recentOffers.value = []
  discardRepeatPreviewForMarketTransition()
}

function handleMarketClosed(data: Partial<MarketRuntimeState> | undefined) {
  applyMarketRuntimePatch({
    is_open: false,
    active_web_notice_visible: data?.active_web_notice_visible ?? true,
    offers_since_last_open: data?.offers_since_last_open ?? marketRuntime.value.offers_since_last_open,
    last_transition_at: data?.last_transition_at ?? marketRuntime.value.last_transition_at,
  })
  closeRecentOffersMenu()
  recentOffers.value = []
  discardRepeatPreviewForMarketTransition()
}

function handleMarketNoticeHidden(data: Partial<MarketRuntimeState> | undefined) {
  applyMarketRuntimePatch({
    active_web_notice_visible: false,
    offers_since_last_open: data?.offers_since_last_open ?? marketRuntime.value.offers_since_last_open,
    last_transition_at: data?.last_transition_at ?? marketRuntime.value.last_transition_at,
  })
}

function handleAdminMarketMessagePublished(data: AdminMarketMessage | undefined) {
  adminMarketMessage.value = data && typeof data.content === 'string' ? data : null
  adminMarketMessageExpanded.value = false
}

function refreshMarketHistorySilently() {
  if (!canViewExpiredMarketOffers.value) return
  void fetchMarketHistoryOffers({ reset: true, silent: true })
}

function isTerminalOfferUpdate(data: any) {
  const status = String(data?.status ?? '').toLowerCase()
  if (status === 'expired' || status === 'completed' || status === 'cancelled') return true

  const hasRemainingQuantity = data?.remaining_quantity !== undefined
    && data?.remaining_quantity !== null
    && data?.remaining_quantity !== ''
  const remainingQuantity = Number(data?.remaining_quantity)
  return hasRemainingQuantity && Number.isFinite(remainingQuantity) && remainingQuantity <= 0
}

function handleOfferTerminalHistoryEvent() {
  refreshMarketHistorySilently()
}

function handleOfferUpdatedForHistory(data?: any) {
  if (!isTerminalOfferUpdate(data)) return
  refreshMarketHistorySilently()
}

function offerRuntimeIdentity(offer: any) {
  const publicId = typeof offer?.offer_public_id === 'string'
    ? offer.offer_public_id.trim()
    : ''
  return publicId ? `public:${publicId}` : `local:${String(offer?.id ?? '')}`
}

function handleRealtimeReconnect() {
  void fetchOffers(true)
  refreshMarketHistorySilently()
}

function toggleAdminMarketMessage() {
  if (!adminMarketMessage.value || !shouldCollapseAdminMarketMessage.value) return
  adminMarketMessageExpanded.value = true
}

function buildOfferCreatePayload(offer: ParsedOfferPreview) {
  const inference = offer.commodity_inference
  return {
    offer_type: offer.trade_type,
    settlement_type: normalizeSettlementType(offer.settlement_type),
    commodity_id: offer.commodity_id,
    quantity: offer.quantity,
    price: offer.price,
    is_wholesale: offer.is_wholesale,
    auto_floating_lots: Boolean(offer.auto_floating_lots),
    lot_sizes: offer.lot_sizes,
    notes: offer.notes,
    ...(offer.is_conditional
      ? {
          is_conditional: true,
          condition_severity_score: Number(offer.condition_severity_score || 0),
        }
      : {}),
    ...(inference?.mode === 'SELECTABLE' && inference.decision_key && Number.isInteger(offer.commodity_id)
      ? {
          commodity_inference: {
            decision_key: inference.decision_key,
            selected_commodity_id: offer.commodity_id,
          },
        }
      : {}),
  }
}

function createMutationIdempotencyKey(prefix: string) {
  const randomPart = globalThis.crypto?.randomUUID?.()
    || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`
  return `${prefix}:${randomPart}`.slice(0, 64)
}

function getPendingOfferIdempotencyKey() {
  if (!pendingOfferIdempotencyKey.value) {
    pendingOfferIdempotencyKey.value = createMutationIdempotencyKey('offer')
  }
  return pendingOfferIdempotencyKey.value
}

function getRecentOfferRepublishQuantity(offer: RecentOfferSummary) {
  return offer.remaining_quantity
}

function getRecentOfferRepublishLots(offer: RecentOfferSummary) {
  if (offer.is_wholesale) {
    return null
  }
  return offer.lot_sizes ? [...offer.lot_sizes] : null
}

function formatRecentOfferPrice(offer: RecentOfferSummary) {
  return (offer.raw_price || offer.price).toLocaleString('fa-IR')
}

function formatRecentOfferQuantity(offer: RecentOfferSummary) {
  return getRecentOfferRepublishQuantity(offer).toLocaleString('fa-IR')
}

function formatRecentOfferDetails(offer: RecentOfferSummary) {
  const parts: string[] = [offerSettlementLabel(offer.settlement_type)]

  if (!offer.is_wholesale) {
    const lots = getRecentOfferRepublishLots(offer)
    if (lots?.length) {
      parts.push(`خرد · پله‌ها: ${lots.map((lot) => lot.toLocaleString('fa-IR')).join(' + ')}`)
    } else {
      parts.push('خرد')
    }
  }

  const notes = offer.notes?.trim()
  if (notes) {
    parts.push(`توضیح: ${notes}`)
  }

  return parts.join(' • ')
}

function syncOfferInputHeight() {
  void nextTick(() => {
    const input = offerInputRef.value
    if (!input) return
    input.style.height = '0px'
    const nextHeight = Math.min(input.scrollHeight, 160)
    input.style.height = `${Math.max(nextHeight, 52)}px`
    input.style.overflowY = input.scrollHeight > 160 ? 'auto' : 'hidden'
  })
}

async function fetchRecentOffers(silent = false) {
  if (isTier2Customer.value) {
    recentOffers.value = []
    recentOffersError.value = ''
    return
  }

  if (!silent) {
    recentOffersLoading.value = true
  }
  recentOffersError.value = ''

  try {
    const response = await apiFetch('/api/offers/my/repeatable?limit=3')
    if (!response.ok) {
      throw await createHttpErrorFromResponse(response, {
        surface: 'market',
        scope: 'field',
        operation: 'load-list',
        preserveExistingData: true,
        fallbackMessage: 'بارگذاری لفظ‌های اخیر ممکن نشد.',
      })
    }
    const payload = await response.json()
    recentOffers.value = Array.isArray(payload) ? payload as RecentOfferSummary[] : []
  } catch (e) {
    recentOffersError.value = getUserFacingErrorMessage(e, {
      surface: 'market',
      scope: 'field',
      operation: 'load-list',
      preserveExistingData: true,
      fallbackMessage: 'بارگذاری لفظ‌های اخیر ممکن نشد.',
    })
  } finally {
    recentOffersLoading.value = false
  }
}

function closeRecentOffersMenu() {
  recentOffersOpen.value = false
}

function updateRecentOffersMenuPosition() {
  if (!recentOffersOpen.value) return

  const visualViewport = window.visualViewport
  const viewportLeft = visualViewport?.offsetLeft ?? 0
  const viewportTop = visualViewport?.offsetTop ?? 0
  const viewportWidth = visualViewport?.width ?? window.innerWidth ?? document.documentElement.clientWidth ?? 360
  const viewportHeight = visualViewport?.height ?? window.innerHeight ?? document.documentElement.clientHeight ?? 640
  const wrapperRect = recentOffersRef.value?.getBoundingClientRect()
  const wrapperWidth = wrapperRect?.width ?? viewportWidth - 32
  const dropdownWidth = Math.min(304, Math.max(220, wrapperWidth - 8), viewportWidth - 16)
  const viewportPadding = 8
  const anchorTop = wrapperRect?.top ?? viewportTop + viewportHeight - 96
  const anchorLeft = wrapperRect?.left ?? viewportLeft + 16
  const availableAbove = Math.max(132, anchorTop - viewportTop - 12)
  const maxHeight = Math.max(132, Math.min(320, availableAbove, viewportHeight - 24))
  const measuredHeight = recentOffersDropdownRef.value?.offsetHeight || 0
  const estimatedHeight = recentOffersLoading.value
    ? 58
    : recentOffersError.value
      ? 86
      : !recentOffers.value.length
        ? 44
        : Math.min(maxHeight, 16 + recentOffers.value.length * 58)
  const dropdownHeight = Math.min(maxHeight, measuredHeight || estimatedHeight)
  const minLeft = viewportLeft + viewportPadding
  const maxLeft = viewportLeft + viewportWidth - dropdownWidth - viewportPadding
  const left = Math.min(Math.max(anchorLeft + 4, minLeft), Math.max(minLeft, maxLeft))
  const top = Math.min(
    Math.max(anchorTop - dropdownHeight - 12, viewportTop + viewportPadding),
    viewportTop + viewportHeight - dropdownHeight - viewportPadding,
  )

  recentOffersOpenDirection.value = 'above'
  recentOffersDropdownStyle.value = {
    position: 'fixed',
    left: `${left}px`,
    right: 'auto',
    top: `${top}px`,
    bottom: 'auto',
    width: `${dropdownWidth}px`,
    maxHeight: `${maxHeight}px`,
    transformOrigin: 'bottom left',
    '--recent-offers-enter-offset': '0.35rem',
  }
}

function handleRecentOffersPointerDown(event: PointerEvent) {
  if (!recentOffersOpen.value) {
    return
  }
  const target = event.target as Node | null
  if (
    !target
    || recentOffersRef.value?.contains(target)
    || recentOffersDropdownRef.value?.contains(target)
  ) {
    return
  }
  closeRecentOffersMenu()
}

function toggleRecentOffersMenu() {
  if (recentOffersOpen.value) {
    closeRecentOffersMenu()
    return
  }
  recentOffersOpen.value = true
  void fetchRecentOffers()
  void nextTick(() => updateRecentOffersMenuPosition())
}

function openRecentOfferPreview(offer: RecentOfferSummary) {
  republishedFromOfferId.value = offer.id
  republishedFromOfferPublicId.value = offer.offer_public_id
  pendingOfferIdempotencyKey.value = null
  pendingPartialOfferDraft.value = null
  pendingOfferPreview.value = {
    trade_type: offer.offer_type,
    settlement_type: normalizeSettlementType(offer.settlement_type),
    commodity_id: offer.commodity_id,
    commodity_name: offer.commodity_name,
    quantity: getRecentOfferRepublishQuantity(offer),
    price: offer.raw_price || offer.price,
    is_wholesale: offer.is_wholesale,
    lot_sizes: getRecentOfferRepublishLots(offer),
    notes: offer.notes,
  }
  previewError.value = ''
  previewWarning.value = null
  parseError.value = ''
  closeRecentOffersMenu()
}

function discardRepeatPreviewForMarketTransition() {
  if (republishedFromOfferId.value === null && republishedFromOfferPublicId.value === null) {
    return
  }
  cancelOfferPreview()
}

function cancelOfferPreview() {
  pendingOfferPreview.value = null
  pendingCommodityInference.value = null
  previewError.value = ''
  previewWarning.value = null
  republishedFromOfferId.value = null
  republishedFromOfferPublicId.value = null
  pendingOfferIdempotencyKey.value = null
}

function focusOfferInput() {
  void nextTick(() => {
    const input = offerInputRef.value
    if (!input) return
    input.focus()
    const end = input.value.length
    input.setSelectionRange(end, end)
  })
}

function handleRecentOffersViewportChange() {
  updateRecentOffersMenuPosition()
}

function editPendingOfferPreview() {
  if (!pendingOfferPreview.value) return
  const inference = pendingOfferPreview.value.commodity_inference
  if (
    inference?.mode === 'SELECTABLE'
    && inference.status === 'CONFIRM'
    && inference.candidates.length === 1
    && (inference.edit_candidates?.length ?? 0) > 0
  ) {
    pendingCommodityInference.value = pendingOfferPreview.value
    pendingOfferPreview.value = null
    return
  }
  offerText.value = buildOfferDraftText(pendingOfferPreview.value)
  parseError.value = ''
  cancelOfferPreview()
  focusOfferInput()
}

function selectInferredCommodity(
  candidate: Pick<CoinInferenceShadowCandidate, 'commodity_id' | 'commodity_name'>,
  explicitCorrection = false,
) {
  const parsed = pendingCommodityInference.value
  if (!parsed) return
  pendingCommodityInference.value = null
  pendingOfferPreview.value = {
    ...parsed,
    commodity_id: candidate.commodity_id,
    commodity_name: candidate.commodity_name,
    commodity_resolution: explicitCorrection ? 'EXPLICIT' : 'INFERRED',
    commodity_inference: explicitCorrection ? undefined : parsed.commodity_inference,
  }
}

async function confirmOfferPreview() {
  if (!pendingOfferPreview.value) return
  if (offerPreviewConfirmLocked || isSubmitting.value) return
  offerPreviewConfirmLocked = true
  isSubmitting.value = true
  previewError.value = ''

  try {
    if (!isMarketOpen.value) {
      previewError.value = MARKET_CLOSED_DETAIL
      return
    }
    if (isTier2Customer.value) {
      previewError.value = 'مشتری سطح 2 مجاز به ثبت لفظ نیست و فقط می‌تواند روی لفظ‌های دیگر درخواست بزند.'
      return
    }

    const response = await apiFetch('/api/offers/', {
      method: 'POST',
      body: JSON.stringify({
        ...buildOfferCreatePayload(pendingOfferPreview.value),
        republished_from_id: republishedFromOfferId.value,
        republished_from_public_id: republishedFromOfferPublicId.value,
        warning_acknowledged: !!previewWarning.value,
        idempotency_key: getPendingOfferIdempotencyKey(),
      }),
      retryNetwork: false,
    })
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}))
      if (response.status === 409 && payload?.error_code === 'OFFER_PRICE_WARNING' && payload?.warning) {
        previewWarning.value = payload.warning as OfferPriceWarning
        return
      }
      throw await createHttpErrorFromResponse(response, {
        surface: 'market',
        scope: 'form',
        operation: 'submit',
        userInitiated: true,
        fallbackMessage: 'ثبت لفظ انجام نشد.',
      }, payload)
    }

    offerText.value = ''
    pendingOfferPreview.value = null
    previewWarning.value = null
    republishedFromOfferId.value = null
    republishedFromOfferPublicId.value = null
    pendingOfferIdempotencyKey.value = null
    refreshMarketOffers()
    void fetchRecentOffers(true)
  } catch (e: any) {
    previewError.value = getUserFacingErrorMessage(e, {
      surface: 'market',
      scope: 'form',
      operation: 'submit',
      userInitiated: true,
      fallbackMessage: 'خطا در ثبت لفظ',
    })
  } finally {
    isSubmitting.value = false
    offerPreviewConfirmLocked = false
  }
}

function parseAndSubmitTextOffer() {
  if (isSubmitting.value) return
  if (isTier2Customer.value) {
    parseError.value = 'مشتری سطح 2 مجاز به ثبت لفظ نیست و فقط می‌تواند روی لفظ‌های دیگر درخواست بزند.'
    return
  }
  if (!isMarketOpen.value) {
    parseError.value = MARKET_CLOSED_DETAIL
    return
  }
  if (!offerText.value.trim()) return
  const trimmedOfferText = offerText.value.trim()
  if (trimmedOfferText === 'نشد') {
    pendingPartialOfferDraft.value = null
    cancelAllOffers()
    return
  }
  if (
    pendingPartialOfferDraft.value
    && (trimmedOfferText === 'لغو' || trimmedOfferText === 'انصراف')
  ) {
    pendingPartialOfferDraft.value = null
    offerText.value = ''
    parseError.value = ''
    return
  }
  republishedFromOfferId.value = null
  republishedFromOfferPublicId.value = null
  pendingOfferIdempotencyKey.value = null
  isSubmitting.value = true
  parseError.value = ''
  previewError.value = ''
  previewWarning.value = null
  
  const requestBody: Record<string, unknown> = { text: offerText.value }
  if (pendingPartialOfferDraft.value) {
    requestBody.partial_draft = pendingPartialOfferDraft.value
  }
  apiFetchJson('/api/offers/parse', {
      method: 'POST',
      body: JSON.stringify(requestBody),
      retryNetwork: false,
    }, {
      surface: 'market',
      scope: 'field',
      operation: 'submit',
      userInitiated: true,
      fallbackMessage: 'خطا در پردازش متن',
    })
  .then(res => {
      if (res.incomplete && res.partial_draft) {
          pendingPartialOfferDraft.value = res.partial_draft as Record<string, unknown>
          parseError.value = res.prompt || res.error || 'لطفاً بخش جاافتاده لفظ را وارد کنید.'
          offerText.value = ''
          focusOfferInput()
          return null
      }
      if (res.success && res.data) {
          pendingPartialOfferDraft.value = null
          const parsed = res.data as ParsedOfferPreview
          const inference = parsed.commodity_inference
          if (
            (!Number.isInteger(parsed.commodity_id) || Number(parsed.commodity_id) <= 0)
            && inference?.mode === 'SELECTABLE'
            && inference.status === 'CONFIRM'
            && inference.decision_key
            && inference.candidates.length > 0
          ) {
            if (inference.candidates.length === 1) {
              const suggested = inference.candidates[0]!
              pendingOfferPreview.value = {
                ...parsed,
                commodity_id: suggested.commodity_id,
                commodity_name: suggested.commodity_name,
                commodity_resolution: 'INFERRED',
              }
              return null
            }
            pendingCommodityInference.value = parsed
            return null
          }
          if (!Number.isInteger(parsed.commodity_id) || Number(parsed.commodity_id) <= 0) {
            parseError.value = parsed.pack_hint
              ? 'نوع پک از روی قیمت به نتیجهٔ قابل اتکا نرسید؛ قیمت را بررسی کنید.'
              : parsed.low_date_hint
              ? 'کالای تاریخ پایین هنوز از روی قیمت به انتخاب قطعی نرسیده است؛ فعلاً نام کالا را نیز وارد کنید.'
              : 'نام کالا از روی قیمت هنوز به انتخاب قطعی نرسیده است؛ فعلاً نام کالا را وارد کنید.'
            return null
          }
          pendingOfferPreview.value = parsed
          return null
      } else {
          throw new Error(res.error || 'خطا در پردازش متن')
      }
  })
  .catch(e => parseError.value = getUserFacingErrorMessage(e, {
      surface: 'market',
      scope: 'field',
      operation: 'submit',
      userInitiated: true,
      fallbackMessage: 'خطا در پردازش متن',
  }))
  .finally(() => isSubmitting.value = false)
}

async function cancelAllOffers() {
  if (isSubmitting.value) return
  pendingPartialOfferDraft.value = null
  isSubmitting.value = true
  parseError.value = ''
  try {
    const response = await apiFetch('/api/offers/cancel-all', { method: 'POST', retryNetwork: false })
    if (!response.ok) {
      throw await createHttpErrorFromResponse(response, {
        surface: 'market',
        scope: 'field',
        operation: 'submit',
        userInitiated: true,
        fallbackMessage: 'خطا در لغو لفظ‌ها',
      })
    }
    offerText.value = ''
    refreshMarketOffers()
    void fetchRecentOffers(true)
  } catch (e: any) {
    parseError.value = getUserFacingErrorMessage(e, {
      surface: 'market',
      scope: 'field',
      operation: 'submit',
      userInitiated: true,
      fallbackMessage: 'خطا در لغو لفظ‌ها',
    })
  } finally {
    isSubmitting.value = false
  }
}

function refreshMarketOffers() {
  fetchOffers()
  if (canViewExpiredMarketOffers.value) {
    void fetchMarketHistoryOffers({ reset: true, silent: true })
  }
}

async function fetchCurrentUser() {
    try {
        const res = await apiFetch('/api/auth/me')
        if (res.ok) {
      const data = await res.json()
      const cachedSummary = cacheCurrentUserSummary(data)
      currentUserId.value = cachedSummary?.id
        ?? (typeof data.id === 'number' ? data.id : Number.isFinite(Number(data.id)) ? Number(data.id) : undefined)
      currentUserCustomerTier.value = cachedSummary?.customer_tier ?? normalizeCustomerTier(data.customer_tier)
      currentUserIsAccountant.value = cachedSummary?.is_accountant ?? data.is_accountant === true
        }
    } catch (e) {
        console.error('Failed to load current user', e)
    } finally {
        currentUserLoaded.value = true
    }
}

watch(isTier2Customer, (blocked) => {
  if (!blocked) return
  if (filterType.value === 'my') {
    filterType.value = 'all'
  }
  offerText.value = ''
  pendingOfferPreview.value = null
  previewWarning.value = null
  previewError.value = ''
  republishedFromOfferId.value = null
  republishedFromOfferPublicId.value = null
  pendingOfferIdempotencyKey.value = null
  closeRecentOffersMenu()
  recentOffers.value = []
})

watch([pendingOfferPreview, pendingCommodityInference], async ([nextPreview, nextInference], [prevPreview, prevInference]) => {
  const opening = (!prevPreview && nextPreview) || (!prevInference && nextInference)
  const closing = (prevPreview && !nextPreview) || (prevInference && !nextInference)
  if (opening && marketContentRef.value) {
    savedMarketScrollTop.value = marketContentRef.value.scrollTop
  }
  if (closing) {
    await nextTick()
    if (marketContentRef.value) {
      marketContentRef.value.scrollTop = savedMarketScrollTop.value
    }
  }
})

watch(canViewExpiredMarketOffers, (allowed) => {
  if (!allowed) {
    clearMarketHistoryOffers()
    return
  }
  void fetchMarketHistoryOffers({ reset: true, silent: true })
}, { immediate: true })

// The active list already polls every second. If a terminal realtime event is
// missed during a mobile connection gap, use the authoritative disappearance
// from that list to converge history without waiting for a page refresh.
watch(offers, (nextOffers, previousOffers) => {
  if (!canViewExpiredMarketOffers.value || previousOffers.length === 0) return
  const nextIdentities = new Set(nextOffers.map(offerRuntimeIdentity))
  if (previousOffers.some((offer) => !nextIdentities.has(offerRuntimeIdentity(offer)))) {
    refreshMarketHistorySilently()
  }
})

watch(
  [filterType, settlementFilterType, commodityFilterType],
  () => {
    void setActiveOfferFilters(currentActiveOfferFilters())
  },
  { immediate: true },
)

watch(offerText, () => {
  syncOfferInputHeight()
})

watch(
  () => [recentOffersOpen.value, recentOffersLoading.value, recentOffersError.value, recentOffers.value.length],
  () => {
    if (!recentOffersOpen.value) return
    void nextTick(() => updateRecentOffersMenuPosition())
  },
)

onMounted(() => {
    fetchOffers()
    startPolling()
    fetchCommodities()
    fetchTradingSettings()
  fetchMarketState()
    fetchMarketNotificationPreferences()
    fetchAdminMarketMessage()
    void fetchCurrentUser()
  document.addEventListener('pointerdown', handleRecentOffersPointerDown)
  window.addEventListener('resize', handleRecentOffersViewportChange)
  document.addEventListener('scroll', handleRecentOffersViewportChange, true)
  wsOn('market:opened', handleMarketOpened)
  wsOn('market:closed', handleMarketClosed)
  wsOn('market:notice_hidden', handleMarketNoticeHidden)
  wsOn('market:admin_message_published', handleAdminMarketMessagePublished)
  wsOn('offer:expired', handleOfferTerminalHistoryEvent)
  wsOn('offer:cancelled', handleOfferTerminalHistoryEvent)
  wsOn('offer:completed', handleOfferTerminalHistoryEvent)
  wsOn('offer:updated', handleOfferUpdatedForHistory)
  wsOn('ws:reconnect', handleRealtimeReconnect)
  syncOfferInputHeight()
})

onUnmounted(() => {
    stopPolling()
    clearBackStack()
  document.removeEventListener('pointerdown', handleRecentOffersPointerDown)
  window.removeEventListener('resize', handleRecentOffersViewportChange)
  document.removeEventListener('scroll', handleRecentOffersViewportChange, true)
  wsOff('market:opened', handleMarketOpened)
  wsOff('market:closed', handleMarketClosed)
  wsOff('market:notice_hidden', handleMarketNoticeHidden)
  wsOff('market:admin_message_published', handleAdminMarketMessagePublished)
  wsOff('offer:expired', handleOfferTerminalHistoryEvent)
  wsOff('offer:cancelled', handleOfferTerminalHistoryEvent)
  wsOff('offer:completed', handleOfferTerminalHistoryEvent)
  wsOff('offer:updated', handleOfferUpdatedForHistory)
  wsOff('ws:reconnect', handleRealtimeReconnect)
})
</script>

<template>
  <div class="market-page ds-page">

    <div class="market-header">
      <div class="market-title-row">
        <h1 class="market-page-title">بازار</h1>
        <span
          class="market-status-chip"
          :class="isMarketOpen ? 'is-open' : 'is-closed'"
          data-test="market-status-chip"
        >
          {{ isMarketOpen ? 'باز' : 'بسته' }}
        </span>
      </div>
      <div class="header-controls">
        <AppIconButton
          class="market-notification-toggle"
          :class="{ 'market-notification-toggle--muted': !marketOfferPushEnabled }"
          :label="marketOfferPushButtonLabel"
          :title="marketOfferPushButtonLabel"
          :aria-pressed="marketOfferPushEnabled"
          :disabled="marketOfferPushLoading || marketOfferPushSaving"
          @click="toggleMarketOfferPush"
        >
          <Loader2 v-if="marketOfferPushLoading || marketOfferPushSaving" class="animate-spin" :size="18" />
          <Bell v-else-if="marketOfferPushEnabled" :size="18" />
          <BellOff v-else :size="18" />
        </AppIconButton>
        <div class="market-filter-shell">
          <div class="market-filter-strip">
            <AppFilterChips v-model="filterType" class="tabs-container market-filter-chips" label="فیلتر لفظ‌های بازار" :options="visibleFilterOptions" />
            <span class="market-filter-divider" aria-hidden="true"></span>
            <AppFilterChips v-model="settlementFilterType" class="tabs-container market-settlement-filter-chips" label="فیلتر نوع تسویه" :options="settlementFilterOptions" />
            <span class="market-filter-divider" aria-hidden="true"></span>
            <AppFilterChips v-model="commodityFilterType" class="tabs-container market-commodity-filter-chips" label="فیلتر کالا" :options="commodityFilterOptions" />
          </div>
          <button
            v-if="hasActiveMarketFilters"
            type="button"
            class="market-reset-filters-btn"
            data-test="market-reset-filters"
            aria-label="پاک کردن فیلترهای فعال"
            @click="resetMarketFilters"
          >
            پاک کردن فیلترها
          </button>
        </div>
      </div>
      <div v-if="marketOfferPushError" class="market-notification-error" role="status">
        {{ marketOfferPushError }}
      </div>
    </div>

    <transition name="fade">
      <div
        v-if="showMarketNotice"
        class="market-runtime-notice"
        :class="marketRuntime.is_open ? 'market-runtime-notice--open' : 'market-runtime-notice--closed'"
      >
        {{ marketNoticeText }}
      </div>
    </transition>

    <section
      v-if="adminMarketMessage"
      class="admin-market-message"
      :class="{ 'admin-market-message--collapsed': shouldCollapseAdminMarketMessage }"
      role="status"
      @click="toggleAdminMarketMessage"
    >
      <div class="admin-market-message-title">پیام مدیریت</div>
      <div class="admin-market-message-body">{{ adminMarketMessage.content }}</div>
      <button
        v-if="shouldCollapseAdminMarketMessage"
        type="button"
        class="admin-market-message-expand"
        @click.stop="adminMarketMessageExpanded = true"
      >
        مشاهده کامل
      </button>
    </section>

    <!-- Offers List -->
    <div ref="marketContentRef" class="market-content">
      <div class="content-inner">
        <OffersList
          :offers="visibleMarketOffers"
          :loading="isLoading" 
          :expiry-minutes="tradingSettings.offer_expiry_minutes" 
          :current-user-id="currentUserId" 
          :current-user-ready="currentUserLoaded"
          :active-loading="activeOffersLoading"
          :has-more-active="hasMoreActiveOffers"
          :active-load-error="activeOffersPaginationError || activeOffersError"
          :expired-loading="marketHistoryOffersLoading"
          :has-more-expired="hasMoreMarketHistoryOffers"
          :can-load-expired="canViewExpiredMarketOffers"
          @trade-completed="refreshMarketOffers()"
          @load-more-active="loadMoreOffers"
          @retry-active="retryActiveOfferLoad"
          @load-more-expired="loadMoreExpiredMarketOffers"
        />
      </div>
    </div>

    <OfferPreviewModal
      v-if="pendingOfferPreview"
      :offer="pendingOfferPreview"
      :submitting="isSubmitting"
      :error="previewError"
      :warning="previewWarning"
      @confirm="confirmOfferPreview"
      @edit="editPendingOfferPreview"
      @cancel="cancelOfferPreview"
    />
    <CommodityInferenceSelectionModal
      v-if="pendingCommodityInference?.commodity_inference?.mode === 'SELECTABLE'"
      :candidates="pendingCommodityInference.commodity_inference.candidates"
      :edit-candidates="pendingCommodityInference.commodity_inference.edit_candidates"
      :low-date-hint="pendingCommodityInference.low_date_hint"
      :pack-hint="pendingCommodityInference.pack_hint"
      :start-editing="Number.isInteger(pendingCommodityInference.commodity_id) && Number(pendingCommodityInference.commodity_id) > 0"
      @select="selectInferredCommodity"
      @cancel="cancelOfferPreview"
    />

    <!-- Bottom Action Bar -->
    <div v-if="!isTier2Customer" class="market-action-bar">
      <div class="action-bar-inner">
        <!-- Text Input Row -->
        <div ref="recentOffersRef" class="input-wrapper">
          <AppIconButton
            v-if="isMarketOpen"
            ref="recentOffersToggleRef"
            class="recent-offers-toggle"
            data-test="recent-offers-toggle"
            :class="{ 'recent-offers-toggle--open': recentOffersOpen }"
            :disabled="isSubmitting"
            label="نمایش لفظ‌های اخیر"
            :aria-expanded="recentOffersOpen"
            aria-controls="recent-offers-dropdown"
            @click="toggleRecentOffersMenu"
          >
            <Loader2 v-if="recentOffersLoading" class="animate-spin" :size="17" />
            <ChevronDown v-else :size="17" />
          </AppIconButton>
          <textarea
            ref="offerInputRef"
            v-model="offerText"
            :placeholder="marketInputPlaceholder"
            class="text-offer-input"
            data-test="market-text-offer-input"
            rows="1"
            :disabled="!isMarketOpen || isSubmitting"
            aria-label="متن لفظ بازار"
            @input="syncOfferInputHeight"
            @keydown.enter.prevent="parseAndSubmitTextOffer"
          ></textarea>
          <AppIconButton
            @click="parseAndSubmitTextOffer"
            :disabled="!isMarketOpen || !offerText.trim() || isSubmitting"
            class="send-btn"
            data-test="market-send-button"
            variant="neutral"
            label="ارسال لفظ برای پیش‌نمایش"
          >
            <Loader2 v-if="isSubmitting" class="animate-spin" :size="20" />
            <Send v-else :size="20" />
          </AppIconButton>
        </div>
        <div v-if="parseError" class="parse-error">{{ parseError }}</div>
      </div>
    </div>

    <Teleport to="body">
      <transition name="recent-offers-dropdown">
        <div
          v-if="recentOffersOpen"
          id="recent-offers-dropdown"
          ref="recentOffersDropdownRef"
          class="recent-offers-dropdown"
          data-test="recent-offers-dropdown"
          :class="recentOffersOpenDirection === 'above' ? 'recent-offers-dropdown--above' : 'recent-offers-dropdown--below'"
          :style="recentOffersDropdownStyle"
        >
          <AppLoadingState
            v-if="recentOffersLoading"
            class="recent-offers-state"
            label="در حال دریافت لفظ‌های اخیر"
          />
          <AppEmptyState
            v-else-if="recentOffersError"
            class="recent-offers-state recent-offers-state--error"
            title="لفظ‌های اخیر دریافت نشد"
            :message="recentOffersError"
            tone="danger"
          />
          <div
            v-else-if="!recentOffers.length"
            class="recent-offers-empty"
            role="status"
          >
            بدون فعالیت
          </div>
          <button
            v-for="offer in recentOffers"
            :key="offer.id"
            type="button"
            class="recent-offer-item"
            data-test="recent-offer-item"
            @click="openRecentOfferPreview(offer)"
          >
            <div class="recent-offer-item-main">
              <AppStatusBadge
                class="recent-offer-item-badge"
                :tone="offer.offer_type === 'buy' ? 'success' : 'danger'"
              >
                {{ offer.offer_type === 'buy' ? 'خرید' : 'فروش' }}
              </AppStatusBadge>
              <span class="recent-offer-item-copy">
                <span class="recent-offer-item-summary">
                  {{ offer.commodity_name }} · {{ formatRecentOfferQuantity(offer) }} · {{ formatRecentOfferPrice(offer) }}
                </span>
                <span v-if="formatRecentOfferDetails(offer)" class="recent-offer-item-details">
                  {{ formatRecentOfferDetails(offer) }}
                </span>
              </span>
            </div>
          </button>
        </div>
      </transition>
    </Teleport>
  </div>
</template>

<style scoped>
.market-page {
  --market-rail-max: var(--ds-page-max-width);
  --market-focus-ring: var(--ds-primary-800);
  display: flex;
  flex-direction: column;
  height: 100dvh;
  width: 100%;
  max-width: 100%;
  background: var(--md-sys-color-surface);
  color: var(--md-sys-color-on-surface);
  overflow: hidden;
}

/* Header & Filters */
.market-header {
  position: sticky;
  top: 0;
  z-index: 20;
  display: grid;
  gap: 0.5rem;
  padding: calc(0.65rem + var(--ds-safe-area-top, 0px)) 1rem 0.55rem;
  background: color-mix(in srgb, var(--md-sys-color-surface-container-low) 92%, transparent);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-bottom: 1px solid var(--md-sys-color-outline-variant);
}

.market-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  max-width: var(--market-rail-max);
  width: 100%;
  margin: 0 auto;
}

.market-page-title {
  margin: 0;
  font-size: 1.15rem;
  font-weight: 800;
  line-height: 1.4;
  color: var(--md-sys-color-on-surface);
}

.market-status-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.35rem;
  min-height: 30px;
  padding: 0 0.7rem;
  border-radius: 999px;
  border: 1px solid var(--md-sys-color-outline-variant);
  font-size: 0.72rem;
  font-weight: 800;
  color: var(--md-sys-color-on-surface-variant);
  background: var(--md-sys-color-surface-container-high);
}

.market-status-chip.is-open {
  position: relative;
  color: var(--md-ext-market-open-text);
  background: var(--md-ext-market-open-bg);
  border-color: var(--md-ext-market-open-border);
}

.market-status-chip.is-open::before {
  content: '';
  width: 0.42rem;
  height: 0.42rem;
  flex: 0 0 auto;
  border-radius: 999px;
  background: var(--md-ext-market-open-text);
  animation: market-live-pulse 1.8s ease-out infinite;
}

@keyframes market-live-pulse {
  0% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-ext-market-open-text) 46%, transparent);
  }
  70% {
    box-shadow: 0 0 0 0.34rem color-mix(in srgb, var(--md-ext-market-open-text) 0%, transparent);
  }
  100% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-ext-market-open-text) 0%, transparent);
  }
}

.market-status-chip.is-closed {
  color: var(--md-ext-market-closed-text);
  background: var(--md-ext-market-closed-bg);
  border-color: var(--md-ext-market-closed-border);
}

.header-controls {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: center;
  gap: 0.5rem;
  max-width: var(--market-rail-max);
  width: 100%;
  margin: 0 auto;
}

.market-notification-toggle {
  flex: 0 0 auto;
  width: var(--ds-touch-target, 48px);
  height: var(--ds-touch-target, 48px);
  color: var(--md-sys-color-on-secondary-container);
  border-color: var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-secondary-container);
}

.market-notification-toggle:hover:not(:disabled) {
  color: var(--md-sys-color-on-primary-container);
  border-color: color-mix(in srgb, var(--md-sys-color-primary) 34%, transparent);
  background: var(--md-sys-color-primary-container);
}

.market-notification-toggle--muted {
  color: var(--md-sys-color-on-surface-variant);
  border-color: var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-high);
}

.market-notification-error {
  max-width: var(--market-rail-max);
  width: 100%;
  margin: -0.15rem auto 0;
  padding: 0 0.1rem;
  color: var(--md-sys-color-error);
  font-size: 0.72rem;
  font-weight: 700;
  line-height: 1.5;
}

.tabs-container {
  flex: 0 0 auto;
  min-width: max-content;
}

.market-filter-shell {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  min-width: 0;
}

.market-filter-strip {
  flex: 1 1 auto;
  min-width: 0;
  min-height: var(--ds-touch-target, 48px);
  display: flex;
  align-items: center;
  gap: 0.25rem;
  padding: 0.25rem;
  overflow-x: auto;
  overflow-y: hidden;
  overscroll-behavior-x: contain;
  scrollbar-width: none;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container);
  /* Fade the trailing edge so horizontal overflow reads as scrollable. */
  -webkit-mask-image: linear-gradient(
    to right,
    transparent 0,
    var(--md-sys-color-shadow) 1.1rem,
    var(--md-sys-color-shadow) 100%
  );
  mask-image: linear-gradient(
    to right,
    transparent 0,
    var(--md-sys-color-shadow) 1.1rem,
    var(--md-sys-color-shadow) 100%
  );
}

.market-filter-strip::-webkit-scrollbar {
  display: none;
}

.market-reset-filters-btn {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 44px;
  padding: 0 0.75rem;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--md-sys-color-primary) 32%, transparent);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: 0.72rem;
  font-weight: 800;
  line-height: 1.2;
  white-space: nowrap;
  cursor: pointer;
  transition: filter 0.18s ease, transform 0.18s ease;
}

.market-reset-filters-btn:hover {
  filter: brightness(1.03);
}

.market-reset-filters-btn:active {
  transform: scale(0.97);
}

.market-filter-divider {
  width: 1px;
  height: 1.8rem;
  flex: 0 0 1px;
  margin-inline: 0.15rem;
  background: var(--md-sys-color-outline-variant);
}

.market-filter-chips,
.market-settlement-filter-chips,
.market-commodity-filter-chips {
  width: max-content;
  min-height: 44px;
  padding: 0;
  overflow: visible;
  border: 0;
  border-radius: 0;
  background: transparent;
}

.market-filter-chips :deep(.ui-filter-chip),
.market-settlement-filter-chips :deep(.ui-filter-chip),
.market-commodity-filter-chips :deep(.ui-filter-chip) {
  min-height: 44px;
}

.market-settlement-filter-chips :deep(.ui-filter-chip.is-active) {
  color: var(--md-ext-settlement-tomorrow-text);
  background: var(--md-ext-settlement-tomorrow-bg);
  border-color: color-mix(in srgb, var(--md-ext-color-info) 42%, transparent);
}

.market-filter-chips :deep(.ui-filter-chip:focus-visible),
.market-settlement-filter-chips :deep(.ui-filter-chip:focus-visible),
.market-commodity-filter-chips :deep(.ui-filter-chip:focus-visible),
.market-notification-toggle:focus-visible,
.market-reset-filters-btn:focus-visible,
.recent-offers-toggle:focus-visible,
.text-offer-input:focus-visible,
.send-btn:focus-visible,
.recent-offer-item:focus-visible,
.admin-market-message-expand:focus-visible {
  outline: 2px solid var(--market-focus-ring);
  outline-offset: 2px;
}

@media (max-width: 430px) {
  .market-filter-chips :deep(.ui-filter-chip),
  .market-settlement-filter-chips :deep(.ui-filter-chip),
  .market-commodity-filter-chips :deep(.ui-filter-chip) {
    min-height: 44px;
    padding-inline: 0.6rem;
  }

  .market-filter-chips :deep(.ui-filter-chip) {
    padding-inline: 0.5rem;
  }
}

/* Main Content */
.market-content {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 0.9rem 0 calc(7rem + var(--ds-safe-area-bottom, 0px));
  -webkit-overflow-scrolling: touch;
}

.market-runtime-notice {
  max-width: var(--market-rail-max);
  width: calc(100% - 2rem);
  margin: 0.75rem auto 0;
  padding: 0.8rem 1rem;
  border-radius: var(--ds-radius-lg);
  font-size: 0.84rem;
  font-weight: 800;
  text-align: center;
  border: 1px solid transparent;
}

.market-runtime-notice--open {
  background: var(--md-ext-market-open-bg);
  color: var(--md-ext-market-open-text);
  border-color: var(--md-ext-market-open-border);
}

.market-runtime-notice--closed {
  background: var(--md-ext-market-closed-bg);
  color: var(--md-ext-market-closed-text);
  border-color: var(--md-ext-market-closed-border);
}

.admin-market-message {
  max-width: var(--market-rail-max);
  width: calc(100% - 2rem);
  margin: 0.75rem auto 0;
  padding: 0.72rem 0.95rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-ext-color-warning-container);
  border: 1px solid color-mix(in srgb, var(--md-ext-color-warning) 34%, transparent);
  box-shadow: var(--md-sys-elevation-level2);
  color: var(--md-ext-color-on-warning-container);
}

.admin-market-message-title {
  font-size: 0.78rem;
  font-weight: 950;
  color: var(--md-ext-color-on-warning-container);
  margin-bottom: 0.3rem;
}

.admin-market-message-body {
  white-space: pre-wrap;
  line-height: 1.65;
  font-size: 0.86rem;
  font-weight: 700;
}

.admin-market-message--collapsed {
  cursor: pointer;
}

.admin-market-message--collapsed .admin-market-message-body {
  display: -webkit-box;
  line-clamp: 1;
  -webkit-line-clamp: 1;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.admin-market-message-expand {
  margin-top: 0.45rem;
  color: var(--md-sys-color-primary);
  font-size: 0.78rem;
  font-weight: 900;
}

.content-inner {
  max-width: var(--market-rail-max);
  margin: 0 auto;
  padding: 0 1rem;
  width: 100%;
}

/* Bottom Action Bar */
.market-action-bar {
  position: fixed;
  bottom: 0;
  left: 0;
  right: 0;
  z-index: 30;
  padding: 0.75rem 1rem calc(1rem + var(--ds-safe-area-bottom, 0px));
  background: color-mix(in srgb, var(--md-sys-color-surface-container-low) 94%, transparent);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-top: 1px solid var(--md-sys-color-outline-variant);
  box-shadow: var(--md-sys-elevation-level2);
}

.action-bar-inner {
  max-width: var(--market-rail-max);
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.input-wrapper {
  position: relative;
  min-height: 3.25rem;
  --market-chatbox-button-size: 3rem;
  --market-chatbox-edge-gap: 0.125rem;
  --market-chatbox-history-left: 0.94rem;
  --market-chatbox-left-inset: calc(var(--market-chatbox-history-left) - var(--market-chatbox-edge-gap));
  --market-chatbox-side-padding: calc(var(--market-chatbox-button-size) + 0.65rem);
}

.recent-offers-toggle {
  position: absolute;
  left: var(--market-chatbox-history-left);
  bottom: var(--market-chatbox-edge-gap);
  width: var(--market-chatbox-button-size);
  height: var(--market-chatbox-button-size);
  min-width: var(--ds-touch-target, 48px);
  min-height: var(--ds-touch-target, 48px);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 999px;
  color: var(--md-sys-color-on-surface-variant);
  box-shadow: var(--md-sys-elevation-level1);
  transition: transform 0.2s ease, background 0.2s ease, color 0.2s ease, border-color 0.2s ease, box-shadow 0.2s ease;
}

.recent-offers-toggle:hover:not(:disabled),
.recent-offers-toggle--open {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  border-color: color-mix(in srgb, var(--md-sys-color-primary) 32%, transparent);
  box-shadow: var(--md-sys-elevation-level2);
}

.recent-offers-toggle--open {
  transform: rotate(180deg);
}

.recent-offers-toggle:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.recent-offers-dropdown {
  z-index: 1200;
  padding: 0.35rem;
  display: grid;
  gap: 0.25rem;
  max-height: calc(100dvh - 2rem - var(--ds-safe-area-bottom, 0px));
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-high);
  border: 1px solid var(--md-sys-color-outline-variant);
  box-shadow: var(--md-sys-elevation-level3);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  overflow-y: auto;
}

.recent-offers-state {
  margin: 0;
}

.recent-offers-empty {
  min-height: 2.1rem;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0.3rem 0.55rem;
  border-radius: 0.7rem;
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.68rem;
  font-weight: 800;
  line-height: 1.2;
}

.recent-offers-state--error {
  color: var(--md-sys-color-error);
}

.recent-offer-item {
  display: grid;
  gap: 0.25rem;
  padding: 0.7rem 0.75rem;
  text-align: right;
  border-radius: var(--md-sys-shape-corner-medium);
  background: transparent;
  color: var(--md-sys-color-on-surface);
  transition: background 0.18s ease, transform 0.18s ease;
}

.recent-offer-item:hover {
  background: var(--md-sys-color-surface-container-highest);
}

.recent-offer-item:active {
  transform: scale(0.985);
}

.recent-offer-item-main {
  display: flex;
  align-items: flex-start;
  gap: 0.5rem;
  min-width: 0;
}

.recent-offer-item-copy {
  min-width: 0;
  display: grid;
  gap: 0.16rem;
}

.recent-offer-item-badge {
  flex: 0 0 auto;
  align-self: flex-start;
}

.recent-offer-item-summary {
  min-width: 0;
  font-size: 0.8rem;
  font-weight: 700;
  line-height: 1.55;
  color: var(--md-sys-color-on-surface);
}

.recent-offer-item-details {
  min-width: 0;
  font-size: 0.7rem;
  line-height: 1.6;
  color: var(--md-sys-color-on-surface-variant);
  word-break: break-word;
}

.recent-offer-item-time {
  font-size: 0.68rem;
  color: var(--md-sys-color-on-surface-variant);
}

.text-offer-input {
  display: block;
  width: calc(100% - var(--market-chatbox-left-inset));
  min-height: 3.25rem;
  max-height: 10rem;
  margin-left: var(--market-chatbox-left-inset);
  padding: 0.82rem var(--market-chatbox-side-padding) 0.82rem var(--market-chatbox-side-padding);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: 1.625rem;
  /* 16px keeps iOS from auto-zooming the composer on focus. */
  font-size: 16px;
  line-height: 1.75;
  outline: none;
  resize: none;
  white-space: pre-wrap;
  word-break: break-word;
  transition: border-color 0.2s ease, box-shadow 0.2s ease, background 0.2s ease;
}

.text-offer-input::placeholder {
  color: var(--md-sys-color-on-surface-variant);
  opacity: 0.9;
}

.text-offer-input::selection {
  background: color-mix(in srgb, var(--md-sys-color-primary) 28%, transparent);
  color: var(--md-sys-color-on-surface);
}

.text-offer-input::-moz-selection {
  background: color-mix(in srgb, var(--md-sys-color-primary) 28%, transparent);
  color: var(--md-sys-color-on-surface);
}

.text-offer-input:focus {
  border-color: var(--md-sys-color-primary);
  background: var(--md-sys-color-surface-container-high);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--md-sys-color-primary) 20%, transparent);
}

.text-offer-input:disabled {
  background: var(--md-sys-color-surface-container-highest);
  color: var(--md-sys-color-on-surface-variant);
  cursor: not-allowed;
}

.send-btn {
  position: absolute;
  right: var(--market-chatbox-edge-gap);
  bottom: var(--market-chatbox-edge-gap);
  width: var(--market-chatbox-button-size);
  height: var(--market-chatbox-button-size);
  min-width: var(--ds-touch-target, 48px);
  min-height: var(--ds-touch-target, 48px);
  padding: 0;
  border-radius: 1.45rem;
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  border-color: transparent;
  box-shadow: var(--md-sys-elevation-level1);
  transition: filter 0.2s ease, box-shadow 0.2s ease, transform 0.2s ease;
}

.send-btn:hover:not(:disabled) {
  filter: brightness(1.06);
}

.send-btn:disabled {
  background: var(--md-sys-color-surface-container-highest);
  color: var(--md-sys-color-on-surface-variant);
  border-color: transparent;
  box-shadow: none;
}

.parse-error {
  font-size: 0.7rem;
  color: var(--md-sys-color-error);
  font-weight: 600;
  padding: 0 0.5rem;
}

.recent-offers-dropdown-enter-active,
.recent-offers-dropdown-leave-active {
  transition: opacity 0.18s ease, transform 0.18s ease;
}

.recent-offers-dropdown-enter-from,
.recent-offers-dropdown-leave-to {
  opacity: 0;
  transform: translateY(var(--recent-offers-enter-offset, 0.35rem));
}

.fade-enter-active, .fade-leave-active { transition: opacity 0.3s ease; }
.fade-enter-from, .fade-leave-to { opacity: 0; }

@media (prefers-reduced-motion: reduce) {
  .market-status-chip,
  .market-status-chip.is-open::before,
  .recent-offers-toggle,
  .recent-offers-dropdown,
  .recent-offer-item,
  .market-reset-filters-btn,
  .send-btn,
  .text-offer-input,
  .fade-enter-active,
  .fade-leave-active,
  .recent-offers-dropdown-enter-active,
  .recent-offers-dropdown-leave-active {
    transition: none;
    animation: none;
  }

  .fade-enter-from,
  .fade-leave-to,
  .recent-offers-dropdown-enter-from,
  .recent-offers-dropdown-leave-to {
    transform: none;
  }

  .recent-offers-toggle--open {
    transform: none;
  }

  .recent-offer-item:active,
  .market-reset-filters-btn:active {
    transform: none;
  }
}

.ltr { direction: ltr; }

@media (min-width: 1024px) {
  .market-page {
    --market-rail-max: 60rem;
  }

  /* Keep the composer clear of the desktop RTL Navigation Rail. */
  .market-action-bar {
    inset-inline-start: var(--m3-rail-width, 80px);
  }
}
</style>
