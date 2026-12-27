<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ReceiptText, ShieldAlert, UserPlus, Users } from 'lucide-vue-next'
import CustomerNameWithBadge from '../components/CustomerNameWithBadge.vue'
import {
  RelationPendingCard,
  RelationSessionsTab,
  WorkspaceAccountDeletionDialog,
  WorkspaceDetailHeader,
  WorkspaceFormActions,
  WorkspaceNotice,
  WorkspaceSection,
} from '../components/workspace'
import {
  AppActionOverflow,
  AppBackButton,
  AppBottomSheet,
  AppButton,
  AppConfirmDialog,
  AppDangerZone,
  AppEmptyState,
  AppFab,
  AppFilterChips,
  AppFormField,
  AppInput,
  AppInsetGroup,
  AppListItem,
  AppLoadingState,
  AppPage,
  AppResponsiveDialog,
  AppSearchField,
  AppSelect,
  AppStatusBadge,
  AppTabs,
  AppTopBar,
} from '../components/ui'
import {
  buildCustomerDetailUpdatePayload,
  buildCustomerPayload,
  createOwnerCustomerRelation,
  deleteOwnerCustomerRelation,
  fetchOwnerCustomerRelation,
  fetchOwnerCustomerRelations,
  fetchOwnerCustomerSessions,
  fetchOwnerCustomerTradeStats,
  fetchOwnerCustomerTrades,
  fetchSystemCommodities,
  formatCustomerCommissionToman,
  normalizeCommodityCommissionsMap,
  normalizeLatinDigits,
  parseCustomerCommissionThousandToman,
  terminateOwnerCustomerSession,
  updateOwnerCustomerRelation,
  useOwnerCustomers,
  type CustomerCommodityOption,
  type CustomerRelation,
  type CustomerSessionSummary,
  type CustomerTradeStats,
  type CustomerTradeSummary,
} from '../composables/useOwnerCustomers'
import { useSafeBack } from '../composables/useSafeBack'
import {
  readRouteScrollTop,
  useWorkspaceRouteSync,
  writeRouteScrollTop,
} from '../composables/useWorkspaceRouteSync'
import { invitationRelationLink, invitationSmsStatusMessage } from '../utils/invitationContract'
import { tradeSettlementLabel } from '../utils/settlementType'

const route = useRoute()
const router = useRouter()
const customerState = useOwnerCustomers()
const isLoading = ref(false)
const isRefreshingRelations = ref(false)
const hasLoadedRelations = ref(false)
const isMobile = ref(typeof window !== 'undefined' && window.innerWidth < 900)
const error = ref('')
const isCreatePanelOpen = ref(false)
const isCreateSubmitting = ref(false)
const createError = ref('')
const createNotice = ref('')
const isSavingLimits = ref(false)
const isLimitsReviewOpen = ref(false)
const pendingLimitsPayload = ref<ReturnType<typeof buildCustomerDetailUpdatePayload> | null>(null)
const limitsError = ref('')
const limitsNotice = ref('')
const sessionNotice = ref('')
const listActionNotice = ref('')
const copiedRelationId = ref<number | null>(null)
const copiedInvitationSurface = ref<'bot' | 'web' | null>(null)
const invitationFeedback = ref<Record<number, { tone: 'success' | 'danger'; message: string }>>({})
const isConfirmDialogOpen = ref(false)
const isAccountDeletionDialogOpen = ref(false)
const confirmTitle = ref('')
const confirmMessage = ref('')
const confirmAction = ref<
  'terminate-session' | 'cancel-invitation' | 'close-relation' | 'delete-account' | null
>(null)
const confirmRelation = ref<CustomerRelation | null>(null)
const confirmSession = ref<CustomerSessionSummary | null>(null)
const isConfirmBusy = ref(false)
const confirmError = ref('')
const detailTrades = ref<CustomerTradeSummary[]>([])
const detailStats = ref<CustomerTradeStats | null>(null)
const detailSessions = ref<CustomerSessionSummary[]>([])
const detailTradesLoading = ref(false)
const detailStatsLoading = ref(false)
const detailSessionsLoading = ref(false)
const detailTradesError = ref('')
const detailStatsError = ref('')
const detailSessionsError = ref('')
const statsPeriodDays = ref(7)
const relationListRef = ref<HTMLElement | null>(null)
const detailTradesLoadedKey = ref<string | null>(null)
const detailStatsLoadedKey = ref<string | null>(null)
const detailSessionsLoadedKey = ref<string | null>(null)
const systemCommodities = ref<CustomerCommodityOption[]>([])
const commoditiesLoading = ref(false)
const commoditiesError = ref('')

let tradesRequestGeneration = 0
let statsRequestGeneration = 0
let sessionsRequestGeneration = 0
let relationsRequestGeneration = 0
let relationsMutationVersion = 0
let createOperationGeneration = 0
let limitsOperationGeneration = 0
let confirmOperationGeneration = 0
let confirmRouteGeneration = 0
let relationsRequestController: AbortController | null = null
let createRequestController: AbortController | null = null
let tradesRequestController: AbortController | null = null
let statsRequestController: AbortController | null = null
let sessionsRequestController: AbortController | null = null
let isDeleteNavigationPending = false

const relationFilterOptions = [
  { key: 'all', label: 'همه' },
  { key: 'active', label: 'فعال' },
  { key: 'pending', label: 'دعوت‌ها' },
  { key: 'tier2', label: 'سطح ۲' },
  { key: 'inactive', label: 'غیرفعال' },
]

const detailTabOptions = [
  { key: 'profile', label: 'مشخصات' },
  { key: 'limits', label: 'محدودیت‌ها' },
  { key: 'trades', label: 'معاملات' },
  { key: 'stats', label: 'آمار' },
  { key: 'sessions', label: 'نشست‌ها' },
  { key: 'danger', label: 'حساس' },
]

const relationId = computed(() => {
  const value = route.params.relationId
  return Array.isArray(value) ? (value[0] ?? null) : (value ?? null)
})

const hasDetailRoute = computed(() => relationId.value != null && relationId.value !== '')

const relationIdNumber = computed(() => {
  if (relationId.value == null || relationId.value === '') return null
  const normalized = Number(relationId.value)
  return Number.isInteger(normalized) && normalized > 0 ? normalized : null
})

const activeRelation = computed(() => {
  const id = relationIdNumber.value
  if (id == null) return null
  return customerState.relations.value.find((relation) => relation.id === id) ?? null
})
const activeRelationId = computed(() => activeRelation.value?.id ?? null)
const activeRelationRequestKey = computed(() => {
  const relation = activeRelation.value
  return relation
    ? `${relation.id}:${relation.customer_user_id ?? 'none'}:${relation.status}`
    : null
})
const isPendingRelation = computed(() => activeRelation.value?.status === 'pending')
const isActiveRelation = computed(() => activeRelation.value?.status === 'active')
const isTerminalRelation = computed(
  () => Boolean(activeRelation.value) && !isPendingRelation.value && !isActiveRelation.value,
)
const hasLiveCustomerAccount = computed(
  () => isActiveRelation.value && Boolean(activeRelation.value?.customer_user_id),
)
const canEditLimits = computed(() => hasLiveCustomerAccount.value)
const canViewHistory = computed(
  () => Boolean(activeRelation.value?.customer_user_id) && !isPendingRelation.value,
)
const canManageSessions = computed(() => hasLiveCustomerAccount.value)
const canDeleteAccount = computed(() => hasLiveCustomerAccount.value)
const canCloseRelationOnly = computed(
  () => isActiveRelation.value && !activeRelation.value?.customer_user_id,
)

const availableDetailTabOptions = computed(() => {
  if (!hasLoadedRelations.value) return detailTabOptions
  if (!activeRelation.value) return []
  if (isPendingRelation.value) return []
  if (isTerminalRelation.value) {
    return detailTabOptions.filter(
      (option) =>
        option.key === 'profile' ||
        (canViewHistory.value && ['trades', 'stats'].includes(option.key)),
    )
  }
  return detailTabOptions.filter((option) => {
    if (option.key === 'limits') return canEditLimits.value
    if (['trades', 'stats'].includes(option.key)) return canViewHistory.value
    if (option.key === 'sessions') return canManageSessions.value
    if (option.key === 'danger') return canDeleteAccount.value || canCloseRelationOnly.value
    return true
  })
})

const actionablePendingCount = computed(() => customerState.pendingInvitationRelations.value.length)

const routeSync = useWorkspaceRouteSync({
  route,
  router,
  filterOptions: relationFilterOptions.map((option) => option.key),
  tabOptions: () =>
    (hasLoadedRelations.value ? availableDetailTabOptions.value : detailTabOptions).map(
      (option) => option.key,
    ),
  hasDetail: () => hasDetailRoute.value,
  canonicalTab: (value) => canonicalDetailTab(value),
  isNavigationLocked: () => isDeleteNavigationPending,
  resolveLocation: (query) => ({ query }),
  shouldCaptureScroll: () => !hasDetailRoute.value || !isMobile.value,
  readScrollTop: () =>
    hasDetailRoute.value && !isMobile.value
      ? (relationListRef.value?.scrollTop ?? 0)
      : readRouteScrollTop(),
  writeScrollTop: (value) => {
    if (hasDetailRoute.value && !isMobile.value) {
      if (relationListRef.value) relationListRef.value.scrollTop = value
      return
    }
    if (!hasDetailRoute.value) writeRouteScrollTop(value)
  },
  onLegacyValues: ({ panel }) => {
    if (panel === 'create' && !isCreatePanelOpen.value) openCreatePanel()
  },
})

const {
  searchQuery,
  relationFilter,
  savedScroll: savedListScroll,
  buildCanonicalQuery,
  syncCanonicalQuery,
  syncFromRoute: syncWorkspaceRouteContext,
  captureScroll: captureListScroll,
  restoreScroll: restoreListScroll,
  scheduleCanonicalSync: scheduleListScrollSync,
  clearFilters: clearWorkspaceFilters,
} = routeSync

const financialReviewRows = computed(() => {
  const relation = activeRelation.value
  const payload = pendingLimitsPayload.value
  if (!relation || !payload) return []

  const definitions = [
    { key: 'customer_tier', label: 'سطح مشتری' },
    { key: 'commodity_commissions', label: 'کمیسیون کالاها' },
    { key: 'commission_rate', label: 'کمیسیون درصدی (قدیمی)' },
    { key: 'min_trade_quantity', label: 'حداقل هر معامله' },
    { key: 'max_trade_quantity', label: 'حداکثر هر معامله' },
    { key: 'max_daily_trades', label: 'تعداد روزانه' },
    { key: 'max_daily_commodity_volume', label: 'سقف روزانه' },
  ] as const

  const hasCommodityCommissionChange = Object.prototype.hasOwnProperty.call(
    payload,
    'commodity_commissions',
  )
  return definitions
    .filter(({ key }) => {
      if (key === 'commission_rate' && hasCommodityCommissionChange) return false
      return Object.prototype.hasOwnProperty.call(payload, key)
    })
    .map(({ key, label }) => {
      if (key === 'commodity_commissions') {
        const before =
          relation.commodity_commissions == null &&
          relation.commission_rate != null &&
          Number(relation.commission_rate) > 0
            ? `قدیمی: ${formatPercent(relation.commission_rate)}`
            : formatCommodityCommissionsSummary(relation.commodity_commissions)
        return {
          key,
          label,
          before,
          after: formatCommodityCommissionsSummary(
            payload.commodity_commissions as Record<string, number> | null | undefined,
          ),
        }
      }
      return {
        key,
        label,
        before: formatFinancialValue(key, relation[key]),
        after: formatFinancialValue(key, payload[key]),
      }
    })
})

function requestedDetailTabFromRoute() {
  return routeSync.requestedTabFromRoute()
}

const detailTab = computed({
  get() {
    const normalized = requestedDetailTabFromRoute()
    const options = hasLoadedRelations.value ? availableDetailTabOptions.value : detailTabOptions
    return options.some((option) => option.key === normalized) ? (normalized as string) : 'profile'
  },
  set(tab: string) {
    if (!availableDetailTabOptions.value.some((option) => option.key === tab)) return
    router.push({
      name: relationIdNumber.value ? 'operations-customers-detail' : 'operations-customers',
      params: relationIdNumber.value ? { relationId: String(relationIdNumber.value) } : {},
      query: buildCanonicalQuery({ tab }),
    })
  },
})

const filteredRelations = computed(() => {
  const query = searchQuery.value.trim().toLocaleLowerCase('fa-IR')
  return customerState.orderedRelations.value.filter((relation) => {
    const filter = relationFilter.value
    if (filter === 'active' && relation.status !== 'active') return false
    if (filter === 'pending' && relation.status !== 'pending') return false
    if (filter === 'tier2' && relation.customer_tier !== 'tier2') return false
    if (filter === 'inactive' && (relation.status === 'active' || relation.status === 'pending'))
      return false
    if (!query) return true
    const haystack = [
      relation.management_name,
      relation.customer_account_name,
      relation.invitation_account_name,
      relation.mobile_number,
      relation.customer_tier,
      relation.status,
    ]
      .filter(Boolean)
      .join(' ')
      .toLocaleLowerCase('fa-IR')
    return haystack.includes(query)
  })
})

const visiblePendingRelations = computed(() =>
  filteredRelations.value.filter((relation) => relation.status === 'pending'),
)
const visibleManageableRelations = computed(() =>
  filteredRelations.value.filter((relation) => relation.status !== 'pending'),
)

const activeRelationLimits = computed(() => {
  const relation = activeRelation.value
  if (!relation) return []
  return [
    {
      label: 'حداقل مقدار معامله',
      value: formatMaybeNumber(relation.min_trade_quantity),
    },
    {
      label: 'حداکثر مقدار معامله',
      value: formatMaybeNumber(relation.max_trade_quantity),
    },
    {
      label: 'حداکثر تعداد روزانه',
      value: formatMaybeNumber(relation.max_daily_trades),
    },
    {
      label: 'حداکثر حجم روزانه',
      value: formatMaybeNumber(relation.max_daily_commodity_volume),
    },
  ]
})

const statsPeriodOptions = [
  { key: '1', label: '۱ روز' },
  { key: '3', label: '۳ روز' },
  { key: '7', label: '۷ روز' },
  { key: '30', label: '۳۰ روز' },
  { key: '90', label: '۹۰ روز' },
  { key: '180', label: '۱۸۰ روز' },
]

const statsPeriodKey = computed({
  get: () => String(statsPeriodDays.value),
  set: (value: string) => {
    const days = Number(value)
    if (Number.isInteger(days) && days > 0) setStatsPeriod(days)
  },
})

function commissionPreviewText(raw: string | undefined, label: string): string {
  const trimmed = String(raw ?? '').trim()
  if (!trimmed) return '۰ تومان'
  try {
    const parsed = parseCustomerCommissionThousandToman(trimmed, label)
    return formatCustomerCommissionToman(parsed ?? 0)
  } catch (err: any) {
    return err?.message || 'مقدار نامعتبر است'
  }
}

function isLegacyPercentTier2(relation: CustomerRelation | null | undefined): boolean {
  return Boolean(
    relation &&
      relation.customer_tier === 'tier2' &&
      relation.commodity_commissions == null &&
      relation.commission_rate != null &&
      Number(relation.commission_rate) > 0,
  )
}

function formatCommodityCommissionsSummary(
  map: Record<string, number> | null | undefined,
): string {
  const normalized = normalizeCommodityCommissionsMap(map)
  const keys = Object.keys(normalized).filter((key) => normalized[key] > 0)
  if (!keys.length) return '۰ تومان'
  const labelById = new Map(systemCommodities.value.map((item) => [String(item.id), item.name]))
  return keys
    .map((key) => {
      const name = labelById.get(key) || `کالای ${Number(key).toLocaleString('fa-IR')}`
      return `${name}: ${formatCustomerCommissionToman(normalized[key])}`
    })
    .join(' · ')
}

function profileCommissionSummary(relation: CustomerRelation | null | undefined): string {
  if (!relation || relation.customer_tier !== 'tier2') return 'ندارد'
  if (isLegacyPercentTier2(relation)) {
    return `نرخ قدیمی درصدی (${formatPercent(relation.commission_rate)}) — از تب محدودیت‌ها به تومان تبدیل کنید`
  }
  const normalized = normalizeCommodityCommissionsMap(relation.commodity_commissions)
  const hasAny = Object.values(normalized).some((amount) => amount > 0)
  if (!hasAny) return '۰ تومان (تنظیم نشده)'
  return formatCommodityCommissionsSummary(normalized)
}

async function loadSystemCommodities() {
  if (commoditiesLoading.value) return
  commoditiesLoading.value = true
  commoditiesError.value = ''
  try {
    systemCommodities.value = await fetchSystemCommodities()
  } catch (err: any) {
    commoditiesError.value = err?.message || 'دریافت فهرست کالاها ناموفق بود.'
  } finally {
    commoditiesLoading.value = false
  }
}

function buildCommodityCommissionDraft(
  source: Record<string, number> | null | undefined,
): Record<string, string> {
  const draft: Record<string, string> = {}
  const normalized = normalizeCommodityCommissionsMap(source)
  for (const [key, value] of Object.entries(normalized)) {
    draft[key] = value > 0 ? String(value) : ''
  }
  return draft
}

const generatedCreateAccountName = computed(() => {
  const mobileDigits = normalizeLatinDigits(customerState.createForm.mobile_number).replace(
    /\D/g,
    '',
  )
  return mobileDigits ? `customer_${mobileDigits}` : ''
})

const { goBack } = useSafeBack({ name: 'operations' })

function canonicalDetailTab(value: string) {
  if (!relationIdNumber.value) return ''
  const options = hasLoadedRelations.value
    ? activeRelation.value
      ? availableDetailTabOptions.value
      : []
    : detailTabOptions
  return options.some((option) => option.key === value) ? value : ''
}

function applyRouteContext() {
  const { scrollChanged } = syncWorkspaceRouteContext()
  if (scrollChanged && hasLoadedRelations.value && (!hasDetailRoute.value || !isMobile.value)) {
    void restoreListScroll()
  }
}

function handleListScroll() {
  captureListScroll()
  scheduleListScrollSync()
}

function clearCustomerSearch() {
  clearWorkspaceFilters()
}

function abortRelationsRequest() {
  relationsRequestGeneration += 1
  relationsRequestController?.abort()
  relationsRequestController = null
  isLoading.value = false
  isRefreshingRelations.value = false
}

function isNotFoundError(error: unknown) {
  return Boolean(error && typeof error === 'object' && 'status' in error && error.status === 404)
}

function invalidateRelationsForMutation() {
  relationsMutationVersion += 1
  abortRelationsRequest()
  error.value = ''
}

function reconcileRelationUpsert(relation: CustomerRelation) {
  invalidateRelationsForMutation()
  customerState.relations.value = [
    relation,
    ...customerState.relations.value.filter((item) => item.id !== relation.id),
  ]
  hasLoadedRelations.value = true
}

function reconcileRelationDelete(relationId: number) {
  invalidateRelationsForMutation()
  customerState.relations.value = customerState.relations.value.filter(
    (item) => item.id !== relationId,
  )
  hasLoadedRelations.value = true
}

async function loadRelations(force = false) {
  if ((isLoading.value || isRefreshingRelations.value) && !force) return
  abortRelationsRequest()
  const isInitialLoad = !hasLoadedRelations.value
  const requestGeneration = ++relationsRequestGeneration
  const capturedMutationVersion = relationsMutationVersion
  const capturedDetailId = relationIdNumber.value
  const controller = new AbortController()
  relationsRequestController = controller
  const isCurrentRequest = () =>
    requestGeneration === relationsRequestGeneration &&
    capturedMutationVersion === relationsMutationVersion &&
    capturedDetailId === relationIdNumber.value
  if (isInitialLoad) isLoading.value = true
  else isRefreshingRelations.value = true
  error.value = ''
  try {
    const relations = await fetchOwnerCustomerRelations({ signal: controller.signal })
    if (!isCurrentRequest()) return
    if (capturedDetailId && !relations.some((relation) => relation.id === capturedDetailId)) {
      try {
        const detailRelation = await fetchOwnerCustomerRelation(capturedDetailId, {
          signal: controller.signal,
        })
        if (!isCurrentRequest()) return
        if (detailRelation.id !== capturedDetailId) {
          throw new Error('پاسخ پرونده مشتری معتبر نبود.')
        }
        relations.unshift(detailRelation)
      } catch (err: unknown) {
        if (!isCurrentRequest() || isAbortError(err)) return
        if (!isNotFoundError(err)) throw err
      }
    }
    customerState.relations.value = relations
    hasLoadedRelations.value = true
  } catch (err: any) {
    if (!isCurrentRequest() || isAbortError(err)) return
    error.value = err?.message || 'دریافت لیست مشتریان ناموفق بود.'
  } finally {
    if (isCurrentRequest()) {
      isLoading.value = false
      isRefreshingRelations.value = false
      if (relationsRequestController === controller) relationsRequestController = null
    }
  }
}

function goToOperations() {
  if (typeof window !== 'undefined' && window.history?.state?.back) {
    goBack()
    return
  }
  void router.push({ name: 'operations' })
}

function openRelation(relationId: number) {
  if (!hasDetailRoute.value) captureListScroll()
  router.push({
    name: 'operations-customers-detail',
    params: { relationId: String(relationId) },
    query: buildCanonicalQuery({ tab: 'profile' }),
  })
}

async function backToList() {
  await router.push({
    name: 'operations-customers',
    query: buildCanonicalQuery({ tab: 'profile', includeTab: false }),
  })
  await nextTick()
  writeRouteScrollTop(savedListScroll.value)
}

function handleBack() {
  if (isCreatePanelOpen.value) {
    closeCreatePanel()
    return
  }
  if (hasDetailRoute.value) {
    void backToList()
    return
  }
  goToOperations()
}

function updateIsMobile() {
  if (typeof window === 'undefined') return
  isMobile.value = window.innerWidth < 900
}

function openCreatePanel() {
  isCreatePanelOpen.value = true
  createError.value = ''
  createNotice.value = ''
}

function closeCreatePanel() {
  if (isCreateSubmitting.value) return
  isCreatePanelOpen.value = false
}

function handleCreateTierChange() {
  if (customerState.createForm.customer_tier === 'tier2') {
    if (!systemCommodities.value.length && !commoditiesLoading.value) {
      void loadSystemCommodities()
    }
  } else {
    customerState.createForm.commodity_commissions = {}
  }
}

function resetCreateForm() {
  Object.assign(customerState.createForm, {
    management_name: '',
    mobile_number: '',
    customer_tier: 'tier1',
    commission_rate: '',
    commodity_commissions: {},
    min_trade_quantity: '',
    max_trade_quantity: '',
    max_daily_trades: '',
    max_daily_commodity_volume: '',
  })
}

function snapshotCreateForm() {
  return {
    management_name: customerState.createForm.management_name,
    mobile_number: customerState.createForm.mobile_number,
    customer_tier: customerState.createForm.customer_tier,
    commission_rate: customerState.createForm.commission_rate,
    commodity_commissions: { ...customerState.createForm.commodity_commissions },
    min_trade_quantity: customerState.createForm.min_trade_quantity,
    max_trade_quantity: customerState.createForm.max_trade_quantity,
    max_daily_trades: customerState.createForm.max_daily_trades,
    max_daily_commodity_volume: customerState.createForm.max_daily_commodity_volume,
  }
}

function createDraftSignature(draft = snapshotCreateForm()) {
  return JSON.stringify(draft)
}

function isValidCreateReceipt(
  created: CustomerRelation,
  capturedDraft: ReturnType<typeof snapshotCreateForm>,
) {
  const capturedMobile = normalizeLatinDigits(capturedDraft.mobile_number).replace(/\D/g, '')
  const receiptMobile = normalizeLatinDigits(created.mobile_number || '').replace(/\D/g, '')
  return (
    Number.isInteger(created.id) &&
    created.id > 0 &&
    created.status === 'pending' &&
    created.customer_user_id == null &&
    capturedMobile.length > 0 &&
    receiptMobile === capturedMobile &&
    Boolean(
      created.invitation_account_name ||
        invitationRelationLink(created, 'web') ||
        invitationRelationLink(created, 'bot'),
    )
  )
}

function seedDetailEditForm(
  relation: CustomerRelation | null,
  options: { resetFeedback?: boolean } = {},
) {
  const { resetFeedback = true } = options
  if (!relation) {
    Object.assign(customerState.detailEditForm, {
      customer_tier: '',
      commission_rate: '',
      commodity_commissions: {},
      min_trade_quantity: '',
      max_trade_quantity: '',
      max_daily_trades: '',
      max_daily_commodity_volume: '',
    })
    if (resetFeedback) {
      limitsError.value = ''
      limitsNotice.value = ''
    }
    return
  }

  Object.assign(customerState.detailEditForm, {
    customer_tier: relation.customer_tier,
    commission_rate: relation.commission_rate == null ? '' : String(relation.commission_rate),
    commodity_commissions: buildCommodityCommissionDraft(relation.commodity_commissions),
    min_trade_quantity:
      relation.min_trade_quantity == null ? '' : String(relation.min_trade_quantity),
    max_trade_quantity:
      relation.max_trade_quantity == null ? '' : String(relation.max_trade_quantity),
    max_daily_trades: relation.max_daily_trades == null ? '' : String(relation.max_daily_trades),
    max_daily_commodity_volume:
      relation.max_daily_commodity_volume == null
        ? ''
        : String(relation.max_daily_commodity_volume),
  })
  if (resetFeedback) {
    limitsError.value = ''
    limitsNotice.value = ''
  }
}

function isAbortError(err: unknown) {
  return Boolean(err && typeof err === 'object' && 'name' in err && err.name === 'AbortError')
}

function abortTradesRequest() {
  tradesRequestGeneration += 1
  tradesRequestController?.abort()
  tradesRequestController = null
  detailTradesLoading.value = false
}

function abortStatsRequest() {
  statsRequestGeneration += 1
  statsRequestController?.abort()
  statsRequestController = null
  detailStatsLoading.value = false
}

function abortSessionsRequest() {
  sessionsRequestGeneration += 1
  sessionsRequestController?.abort()
  sessionsRequestController = null
  detailSessionsLoading.value = false
}

function abortAllDetailRequests() {
  abortTradesRequest()
  abortStatsRequest()
  abortSessionsRequest()
}

function resetDetailRequestState() {
  abortAllDetailRequests()
  detailTrades.value = []
  detailStats.value = null
  detailSessions.value = []
  detailTradesLoadedKey.value = null
  detailStatsLoadedKey.value = null
  detailSessionsLoadedKey.value = null
  detailTradesError.value = ''
  detailStatsError.value = ''
  detailSessionsError.value = ''
}

async function loadDetailTrades(force = false) {
  const relation = activeRelation.value
  if (!relation?.customer_user_id || relation.status === 'pending') {
    abortTradesRequest()
    detailTrades.value = []
    detailTradesLoadedKey.value = null
    return
  }

  const capturedRelationId = relation.id
  const capturedCustomerUserId = relation.customer_user_id
  const loadedKey = `${capturedRelationId}:${capturedCustomerUserId}`
  if (!force && detailTradesLoadedKey.value === loadedKey) return

  abortTradesRequest()
  if (detailTradesLoadedKey.value !== loadedKey) detailTrades.value = []
  const requestGeneration = ++tradesRequestGeneration
  const controller = new AbortController()
  tradesRequestController = controller
  detailTradesLoading.value = true
  detailTradesError.value = ''

  const isCurrentRequest = () =>
    requestGeneration === tradesRequestGeneration &&
    activeRelation.value?.id === capturedRelationId &&
    activeRelation.value?.customer_user_id === capturedCustomerUserId &&
    detailTab.value === 'trades'

  try {
    const trades = await fetchOwnerCustomerTrades(capturedCustomerUserId, {
      limit: 20,
      signal: controller.signal,
    })
    if (!isCurrentRequest()) return
    detailTrades.value = trades
    detailTradesLoadedKey.value = loadedKey
  } catch (err: any) {
    if (!isCurrentRequest() || isAbortError(err)) return
    detailTradesError.value = err?.message || 'دریافت معاملات مشتری ناموفق بود.'
  } finally {
    if (isCurrentRequest()) {
      detailTradesLoading.value = false
      if (tradesRequestController === controller) tradesRequestController = null
    }
  }
}

async function loadDetailStats(force = false) {
  const relation = activeRelation.value
  if (!relation || relation.status === 'pending') {
    abortStatsRequest()
    detailStats.value = null
    detailStatsLoadedKey.value = null
    return
  }

  const capturedRelationId = relation.id
  const capturedPeriodDays = statsPeriodDays.value
  const loadedKey = `${capturedRelationId}:${capturedPeriodDays}`
  if (!force && detailStatsLoadedKey.value === loadedKey) return

  abortStatsRequest()
  if (detailStatsLoadedKey.value !== loadedKey) detailStats.value = null
  const requestGeneration = ++statsRequestGeneration
  const controller = new AbortController()
  statsRequestController = controller
  detailStatsLoading.value = true
  detailStatsError.value = ''

  const isCurrentRequest = () =>
    requestGeneration === statsRequestGeneration &&
    activeRelation.value?.id === capturedRelationId &&
    statsPeriodDays.value === capturedPeriodDays &&
    detailTab.value === 'stats'

  try {
    const stats = await fetchOwnerCustomerTradeStats(capturedRelationId, capturedPeriodDays, {
      signal: controller.signal,
    })
    if (!isCurrentRequest()) return
    detailStats.value = stats
    detailStatsLoadedKey.value = loadedKey
  } catch (err: any) {
    if (!isCurrentRequest() || isAbortError(err)) return
    detailStatsError.value = err?.message || 'دریافت آمار مشتری ناموفق بود.'
  } finally {
    if (isCurrentRequest()) {
      detailStatsLoading.value = false
      if (statsRequestController === controller) statsRequestController = null
    }
  }
}

async function loadDetailSessions(force = false) {
  const relation = activeRelation.value
  if (!relation || relation.status !== 'active' || !relation.customer_user_id) {
    abortSessionsRequest()
    detailSessions.value = []
    detailSessionsLoadedKey.value = null
    return
  }

  const capturedRelationId = relation.id
  const capturedCustomerUserId = relation.customer_user_id
  const loadedKey = `${capturedRelationId}:${capturedCustomerUserId}`
  if (!force && detailSessionsLoadedKey.value === loadedKey) return

  abortSessionsRequest()
  if (detailSessionsLoadedKey.value !== loadedKey) detailSessions.value = []
  const requestGeneration = ++sessionsRequestGeneration
  const controller = new AbortController()
  sessionsRequestController = controller
  detailSessionsLoading.value = true
  detailSessionsError.value = ''

  const isCurrentRequest = () =>
    requestGeneration === sessionsRequestGeneration &&
    activeRelation.value?.id === capturedRelationId &&
    activeRelation.value?.customer_user_id === capturedCustomerUserId &&
    activeRelation.value?.status === 'active' &&
    detailTab.value === 'sessions'

  try {
    const sessions = await fetchOwnerCustomerSessions(capturedRelationId, {
      signal: controller.signal,
    })
    if (!isCurrentRequest()) return
    detailSessions.value = sessions
    detailSessionsLoadedKey.value = loadedKey
  } catch (err: any) {
    if (!isCurrentRequest() || isAbortError(err)) return
    detailSessionsError.value = err?.message || 'دریافت نشست‌های مشتری ناموفق بود.'
  } finally {
    if (isCurrentRequest()) {
      detailSessionsLoading.value = false
      if (sessionsRequestController === controller) sessionsRequestController = null
    }
  }
}

function refreshCurrentDetailTab() {
  if (detailTab.value === 'trades') void loadDetailTrades(false)
  if (detailTab.value === 'stats') void loadDetailStats(false)
  if (detailTab.value === 'sessions') void loadDetailSessions(false)
}

function setStatsPeriod(days: number) {
  statsPeriodDays.value = days
}

async function createRelation() {
  if (isCreateSubmitting.value) return
  const capturedDraft = snapshotCreateForm()
  const capturedDraftSignature = createDraftSignature(capturedDraft)
  const requestGeneration = ++createOperationGeneration
  createRequestController?.abort()
  const controller = new AbortController()
  createRequestController = controller
  const isCurrentOperation = () => requestGeneration === createOperationGeneration
  isCreateSubmitting.value = true
  createError.value = ''
  createNotice.value = ''
  try {
    const created = await createOwnerCustomerRelation(
      {
        account_name: `customer_${normalizeLatinDigits(capturedDraft.mobile_number).replace(/\D/g, '')}`,
        management_name: capturedDraft.management_name,
        mobile_number: capturedDraft.mobile_number,
        ...buildCustomerPayload(capturedDraft, systemCommodities.value),
      },
      { signal: controller.signal },
    )
    if (!isCurrentOperation()) return
    if (!created || !isValidCreateReceipt(created, capturedDraft)) {
      throw new Error('پاسخ ایجاد مشتری معتبر نبود.')
    }
    reconcileRelationUpsert(created)
    createNotice.value =
      invitationSmsStatusMessage(created.sms_status) || 'دعوت مشتری با موفقیت ثبت شد.'
    if (createDraftSignature() === capturedDraftSignature) {
      resetCreateForm()
      isCreateSubmitting.value = false
      isCreatePanelOpen.value = false
    }
  } catch (err: any) {
    if (!isCurrentOperation() || isAbortError(err)) return
    createError.value = err?.message || 'ایجاد مشتری ناموفق بود.'
  } finally {
    if (isCurrentOperation()) {
      isCreateSubmitting.value = false
      if (createRequestController === controller) createRequestController = null
    }
  }
}

async function saveDetailLimits() {
  const relation = activeRelation.value
  if (
    !relation ||
    relation.status !== 'active' ||
    !relation.customer_user_id ||
    isSavingLimits.value
  )
    return
  limitsError.value = ''
  limitsNotice.value = ''
  let payload: ReturnType<typeof buildCustomerDetailUpdatePayload>
  try {
    payload = buildCustomerDetailUpdatePayload(
      relation,
      customerState.detailEditForm,
      systemCommodities.value,
    )
  } catch (err: any) {
    limitsError.value = err?.message || 'مقادیر تنظیمات مشتری معتبر نیستند.'
    return
  }
  if (!Object.keys(payload).length) {
    limitsNotice.value = 'تغییری برای ذخیره انتخاب نشده است.'
    return
  }
  pendingLimitsPayload.value = payload
  isLimitsReviewOpen.value = true
}

function returnToLimitsEdit() {
  isLimitsReviewOpen.value = false
  pendingLimitsPayload.value = null
}

async function confirmDetailLimits() {
  const relation = activeRelation.value
  const payload = pendingLimitsPayload.value
  if (
    !relation ||
    relation.status !== 'active' ||
    !relation.customer_user_id ||
    !payload ||
    isSavingLimits.value
  )
    return
  const capturedRelationId = relation.id
  const operationGeneration = ++limitsOperationGeneration
  const isCurrentOperation = () =>
    operationGeneration === limitsOperationGeneration &&
    activeRelation.value?.id === capturedRelationId &&
    activeRelation.value?.status === 'active' &&
    Boolean(activeRelation.value?.customer_user_id)
  isSavingLimits.value = true
  limitsError.value = ''
  limitsNotice.value = ''
  try {
    const updated = await updateOwnerCustomerRelation(relation.id, payload)
    if (!updated || updated.id !== relation.id) {
      throw new Error('پاسخ ویرایش مشتری معتبر نبود.')
    }
    reconcileRelationUpsert(updated)
    if (!isCurrentOperation()) return
    seedDetailEditForm(updated)
    pendingLimitsPayload.value = null
    isLimitsReviewOpen.value = false
    limitsNotice.value = 'تنظیمات مشتری ذخیره شد و فقط بر معاملات آینده اثر می‌گذارد.'
  } catch (err: any) {
    if (!isCurrentOperation()) return
    limitsError.value = err?.message || 'ذخیره تنظیمات مشتری ناموفق بود.'
  } finally {
    if (operationGeneration === limitsOperationGeneration) isSavingLimits.value = false
  }
}

async function copyRegistrationLink(relation: CustomerRelation, surface: 'bot' | 'web' = 'web') {
  const link = invitationRelationLink(relation, surface)
  if (!link) return
  try {
    await navigator.clipboard.writeText(link)
    invitationFeedback.value = {
      ...invitationFeedback.value,
      [relation.id]: {
        tone: 'success',
        message: surface === 'bot' ? 'لینک تلگرام کپی شد.' : 'لینک وب‌اپ کپی شد.',
      },
    }
    copiedRelationId.value = relation.id
    copiedInvitationSurface.value = surface
    if (typeof window !== 'undefined') {
      window.setTimeout(() => {
        if (copiedRelationId.value === relation.id && copiedInvitationSurface.value === surface) {
          copiedRelationId.value = null
          copiedInvitationSurface.value = null
          const nextFeedback = { ...invitationFeedback.value }
          delete nextFeedback[relation.id]
          invitationFeedback.value = nextFeedback
        }
      }, 1800)
    }
  } catch {
    invitationFeedback.value = {
      ...invitationFeedback.value,
      [relation.id]: { tone: 'danger', message: 'کپی لینک ثبت‌نام ممکن نشد؛ دوباره تلاش کنید.' },
    }
  }
}

function openConfirmDialog(
  kind: 'terminate-session' | 'cancel-invitation' | 'close-relation',
  relation: CustomerRelation | null,
  session: CustomerSessionSummary | null = null,
) {
  if (!relation || isConfirmBusy.value) return
  if (
    kind === 'terminate-session' &&
    (relation.status !== 'active' ||
      !relation.customer_user_id ||
      activeRelation.value?.id !== relation.id)
  )
    return
  if (kind === 'cancel-invitation' && relation.status !== 'pending') return
  if (
    kind === 'close-relation' &&
    (relation.status !== 'active' ||
      relation.customer_user_id ||
      activeRelation.value?.id !== relation.id)
  )
    return
  confirmAction.value = kind
  confirmRelation.value = relation
  confirmSession.value = session
  confirmError.value = ''
  confirmTitle.value =
    kind === 'terminate-session'
      ? 'پایان نشست'
      : kind === 'close-relation'
        ? 'بستن رابطه مشتری'
        : 'لغو رابطه در انتظار و دعوت مشتری'
  confirmMessage.value =
    kind === 'terminate-session'
      ? `فقط نشست «${session?.device_name || 'دستگاه مشتری'}» برای «${getRelationTitle(relation)}» پایان یابد؟ نشست‌های دیگر فعال می‌مانند و در صورت نیاز قدیمی‌ترین نشست، اصلی می‌شود.`
      : kind === 'close-relation'
        ? `فقط رابطه «${getRelationTitle(relation)}» بسته شود؟ رزرو هویت مرتبط با این رابطه آزاد می‌شود؛ حساب فعالی وجود ندارد و هیچ آبشار حذف حساب، نشست، پیشنهاد یا تاریخچه‌ای اجرا نمی‌شود.`
        : `رابطه در انتظار و دعوت «${getRelationTitle(relation)}» لغو شوند؟ لینک دعوت و رزرو هویت این دعوت لغو می‌شوند؛ چون حسابی فعال نشده است، هیچ آبشار حذف حساب فعالی اجرا نمی‌شود.`
  isConfirmDialogOpen.value = true
}

function openAccountDeletionDialog(relation: CustomerRelation | null) {
  if (
    !relation ||
    isConfirmBusy.value ||
    relation.status !== 'active' ||
    !relation.customer_user_id ||
    activeRelation.value?.id !== relation.id
  )
    return
  confirmAction.value = 'delete-account'
  confirmRelation.value = relation
  confirmSession.value = null
  confirmError.value = ''
  isAccountDeletionDialogOpen.value = true
}

function closeAccountDeletionDialog() {
  if (isConfirmBusy.value) return
  resetConfirmDialog()
}

function closeConfirmDialog() {
  if (isConfirmBusy.value) return
  resetConfirmDialog()
}

function getSafeAccountDeletionError() {
  return 'حذف حساب تأیید نشد. اطلاعات رابطه بدون تغییر باقی ماند؛ وضعیت را دوباره بررسی کنید.'
}

function getSafeSessionTerminationError() {
  return 'پایان نشست تأیید نشد. اطلاعات نمایش‌داده‌شدهٔ نشست در این صفحه بدون تغییر باقی ماند؛ وضعیت را دوباره بررسی کنید.'
}

function getSafeRelationConfirmationError(action: 'cancel-invitation' | 'close-relation') {
  return action === 'cancel-invitation'
    ? 'لغو رابطه و دعوت تأیید نشد. اطلاعات نمایش‌داده‌شدهٔ رابطه در این صفحه بدون تغییر باقی ماند؛ وضعیت را دوباره بررسی کنید.'
    : 'بستن رابطه تأیید نشد. اطلاعات نمایش‌داده‌شدهٔ رابطه در این صفحه بدون تغییر باقی ماند؛ وضعیت را دوباره بررسی کنید.'
}

function resetConfirmDialog() {
  confirmOperationGeneration += 1
  isConfirmDialogOpen.value = false
  isAccountDeletionDialogOpen.value = false
  confirmAction.value = null
  confirmRelation.value = null
  confirmSession.value = null
  confirmError.value = ''
  isConfirmBusy.value = false
}

async function handleConfirmAction() {
  const relation = confirmRelation.value
  if (!relation || !confirmAction.value || isConfirmBusy.value) return
  const action = confirmAction.value
  const session = confirmSession.value
  const capturedConfirmRouteGeneration = confirmRouteGeneration
  const capturedRouteRelationId = relationIdNumber.value
  const shouldReturnToList = capturedRouteRelationId === relation.id
  const currentRelation = customerState.relations.value.find((item) => item.id === relation.id)
  if (
    !currentRelation ||
    (action === 'terminate-session' &&
      (currentRelation.status !== 'active' || !currentRelation.customer_user_id)) ||
    (action === 'cancel-invitation' && currentRelation.status !== 'pending') ||
    (action === 'close-relation' &&
      (currentRelation.status !== 'active' || Boolean(currentRelation.customer_user_id))) ||
    (action === 'delete-account' &&
      (currentRelation.status !== 'active' || !currentRelation.customer_user_id))
  ) {
    confirmError.value =
      action === 'terminate-session'
        ? getSafeSessionTerminationError()
        : action === 'delete-account'
          ? getSafeAccountDeletionError()
          : 'این اقدام دیگر برای وضعیت فعلی رابطه در دسترس نیست.'
    return
  }
  const operationGeneration = ++confirmOperationGeneration
  const shouldHoldCanonicalSync = action !== 'terminate-session' && shouldReturnToList
  if (shouldHoldCanonicalSync) isDeleteNavigationPending = true
  const isCurrentOperation = () => {
    const latestRelation = customerState.relations.value.find((item) => item.id === relation.id)
    const hasCurrentCapability =
      action === 'cancel-invitation'
        ? latestRelation?.status === 'pending'
        : action === 'close-relation'
          ? latestRelation?.status === 'active' && !latestRelation.customer_user_id
          : latestRelation?.status === 'active' && Boolean(latestRelation.customer_user_id)
    return (
      operationGeneration === confirmOperationGeneration &&
      activeRelationId.value === capturedRouteRelationId &&
      confirmAction.value === action &&
      confirmRelation.value?.id === relation.id &&
      (action !== 'terminate-session' || confirmSession.value?.id === session?.id) &&
      hasCurrentCapability
    )
  }
  isConfirmBusy.value = true
  confirmError.value = ''

  try {
    if (action === 'terminate-session') {
      if (!session) throw new Error(getSafeSessionTerminationError())
      const receipt = await terminateOwnerCustomerSession(relation.id, session.id)
      if (!receipt || receipt.terminated_session_id !== session.id) {
        throw new Error(getSafeSessionTerminationError())
      }
      if (!isCurrentOperation() || activeRelationId.value !== relation.id) return
      detailSessions.value = detailSessions.value
        .filter((item) => item.id !== receipt.terminated_session_id)
        .map((item) => ({
          ...item,
          is_primary: receipt.promoted_primary_session_id === item.id ? true : item.is_primary,
        }))
      sessionNotice.value = `نشست «${session.device_name || 'دستگاه مشتری'}» پایان یافت.`
      resetConfirmDialog()
      return
    }

    const expectedAction =
      action === 'cancel-invitation'
        ? 'cancel-pending'
        : action === 'close-relation'
          ? 'delete-relation'
          : 'delete-account'
    const receipt = await deleteOwnerCustomerRelation(
      relation.id,
      expectedAction,
      action === 'cancel-invitation'
        ? 'لغو رابطه در انتظار و دعوت مشتری ناموفق بود.'
        : action === 'close-relation'
          ? 'بستن رابطه مشتری ناموفق بود.'
          : 'حذف حساب مشتری ناموفق بود.',
    )
    const expectedStatus = action === 'cancel-invitation' ? 'revoked' : 'deleted'
    if (!receipt || receipt.id !== relation.id || receipt.status !== expectedStatus) {
      throw new Error(
        action === 'cancel-invitation'
          ? 'پاسخ لغو رابطه در انتظار و دعوت مشتری معتبر نبود.'
          : action === 'close-relation'
            ? 'پاسخ بستن رابطه مشتری معتبر نبود.'
            : 'پاسخ حذف حساب مشتری معتبر نبود.',
      )
    }
    const shouldApplyContext =
      capturedConfirmRouteGeneration === confirmRouteGeneration &&
      relationIdNumber.value === capturedRouteRelationId
    reconcileRelationDelete(relation.id)
    if (!shouldApplyContext) return
    listActionNotice.value =
      action === 'cancel-invitation'
        ? `رابطه در انتظار، دعوت و رزرو هویت «${getRelationTitle(relation)}» لغو شدند؛ هیچ حساب فعالی حذف نشد.`
        : action === 'close-relation'
          ? `رابطه «${getRelationTitle(relation)}» بدون آبشار حذف حساب بسته شد.`
          : `حساب «${getRelationTitle(relation)}» حذف شد.`
    resetConfirmDialog()
    if (shouldReturnToList) {
      await backToList()
    }
  } catch {
    if (!isCurrentOperation()) return
    if (action === 'terminate-session') {
      confirmError.value = getSafeSessionTerminationError()
    } else if (action === 'delete-account') {
      confirmError.value = getSafeAccountDeletionError()
    } else {
      confirmError.value = getSafeRelationConfirmationError(action)
    }
  } finally {
    if (shouldHoldCanonicalSync) isDeleteNavigationPending = false
    if (operationGeneration === confirmOperationGeneration) isConfirmBusy.value = false
  }
}

function getRelationTitle(relation: CustomerRelation | null): string {
  if (!relation) return ''
  return (
    relation.management_name ||
    relation.customer_account_name ||
    relation.invitation_account_name ||
    'مشتری'
  )
}

function getRelationDescription(relation: CustomerRelation | null): string {
  if (!relation) return ''
  return maskMobile(relation.mobile_number) || 'شماره ثبت نشده'
}

function maskMobile(value: string | null | undefined) {
  const digits = normalizeLatinDigits(String(value || '')).replace(/\D/g, '')
  if (digits.length < 7) return value || ''
  return `${digits.slice(0, 4)} *** ${digits.slice(-4)}`
}

function formatInvitationDeadline(value: string | null | undefined) {
  if (!value) return 'مهلت ثبت‌نام اعلام نشده است.'
  return `مهلت ثبت‌نام: ${formatDate(value)}`
}

function getSessionDescription(session: {
  platform?: string | null
  last_active_at?: string | null
}) {
  const platform = session.platform ? `بستر ${session.platform}` : 'دستگاه ثبت‌شده'
  return `${platform} · آخرین فعالیت ${formatDate(session.last_active_at)}`
}

function handleTerminateSessionRequest(session: unknown) {
  openConfirmDialog('terminate-session', activeRelation.value, session as CustomerSessionSummary)
}

function detailInviteCopyActions(relation: CustomerRelation | null) {
  if (!relation) return []
  const actions: { id: string; label: string }[] = []
  if (invitationRelationLink(relation, 'web')) {
    actions.push({
      id: 'web',
      label:
        copiedRelationId.value === relation.id && copiedInvitationSurface.value === 'web'
          ? 'کپی شد'
          : 'کپی لینک وب‌اپ',
    })
  }
  if (invitationRelationLink(relation, 'bot')) {
    actions.push({
      id: 'bot',
      label:
        copiedRelationId.value === relation.id && copiedInvitationSurface.value === 'bot'
          ? 'کپی شد'
          : 'کپی لینک تلگرام',
    })
  }
  return actions
}

function handleDetailInviteCopy(relation: CustomerRelation | null, id: string) {
  if (!relation) return
  if (id === 'bot') {
    void copyRegistrationLink(relation, 'bot')
    return
  }
  if (id === 'web') {
    void copyRegistrationLink(relation, 'web')
  }
}

function getStatusTone(status: string) {
  if (status === 'active') return 'success'
  if (status === 'pending') return 'warning'
  if (status === 'deleted' || status === 'revoked') return 'danger'
  return 'neutral'
}

function getStatusLabel(status: string) {
  if (status === 'active') return 'فعال'
  if (status === 'pending') return 'دعوت'
  if (status === 'expired') return 'منقضی'
  if (status === 'revoked') return 'لغوشده'
  if (status === 'deleted') return 'حذف‌شده'
  return status || 'نامشخص'
}

function getTierLabel(tier: string) {
  return tier === 'tier2' ? 'سطح ۲' : 'سطح ۱'
}

function formatMaybeNumber(value: number | null | undefined) {
  if (value == null) return 'بدون محدودیت'
  return Number(value).toLocaleString('fa-IR')
}

function formatPercent(value: number | null | undefined) {
  if (value == null) return 'ثبت نشده'
  return `${Number(value).toLocaleString('fa-IR', { maximumFractionDigits: 2 })}٪`
}

function formatFinancialValue(
  key:
    | 'customer_tier'
    | 'commission_rate'
    | 'min_trade_quantity'
    | 'max_trade_quantity'
    | 'max_daily_trades'
    | 'max_daily_commodity_volume',
  value: string | number | null | undefined,
) {
  if (key === 'customer_tier') return getTierLabel(String(value || 'tier1'))
  if (key === 'commission_rate') return value == null ? 'ندارد' : formatPercent(Number(value))
  return formatMaybeNumber(value == null ? null : Number(value))
}

function formatToman(value: number | null | undefined) {
  if (!value) return '۰ تومان'
  if (Math.abs(value) >= 1_000_000) {
    return `${(value / 1_000_000).toLocaleString('fa-IR', { maximumFractionDigits: 2 })} میلیون تومان`
  }
  if (Math.abs(value) >= 1_000) {
    return `${(value / 1_000).toLocaleString('fa-IR', { maximumFractionDigits: 2 })} هزار تومان`
  }
  return `${Number(value).toLocaleString('fa-IR')} تومان`
}

function formatDate(value: string | null | undefined) {
  if (!value) return 'ثبت نشده'
  try {
    return new Intl.DateTimeFormat('fa-IR', {
      dateStyle: 'medium',
      timeStyle: 'short',
    }).format(new Date(value))
  } catch {
    return value
  }
}

watch(
  [activeRelationRequestKey, detailTab],
  ([nextRelationKey, nextTab], [previousRelationKey, previousTab]) => {
    if (nextRelationKey !== previousRelationKey) {
      resetDetailRequestState()
      limitsOperationGeneration += 1
      isSavingLimits.value = false
      isLimitsReviewOpen.value = false
      pendingLimitsPayload.value = null
      limitsError.value = ''
      limitsNotice.value = ''
      sessionNotice.value = ''
      if (confirmRelation.value) resetConfirmDialog()
    } else if (nextTab !== previousTab) {
      if (previousTab === 'trades') abortTradesRequest()
      if (previousTab === 'stats') abortStatsRequest()
      if (previousTab === 'sessions') abortSessionsRequest()
    }
    refreshCurrentDetailTab()
  },
  { flush: 'post' },
)

watch(relationIdNumber, (nextRelationId, previousRelationId) => {
  if (nextRelationId === previousRelationId) return
  abortRelationsRequest()
  if (!nextRelationId) return
  if (customerState.relations.value.some((relation) => relation.id === nextRelationId)) return
  void loadRelations(true)
})

watch(relationId, (nextRelationId, previousRelationId) => {
  if (nextRelationId !== previousRelationId) confirmRouteGeneration += 1
})

watch(
  activeRelation,
  (relation, previousRelation) => {
    if (relation?.id === previousRelation?.id) return
    isLimitsReviewOpen.value = false
    pendingLimitsPayload.value = null
    sessionNotice.value = ''
    seedDetailEditForm(relation, {
      resetFeedback: relation?.id !== previousRelation?.id,
    })
  },
  { immediate: true },
)

watch(() => route.query, applyRouteContext, { deep: true, immediate: true })

watch([searchQuery, relationFilter], () => syncCanonicalQuery())

watch(
  () => [
    hasLoadedRelations.value,
    activeRelation.value?.status,
    activeRelation.value?.customer_user_id,
    route.query.tab,
  ],
  () => syncCanonicalQuery(),
)

watch(
  [hasLoadedRelations, hasDetailRoute, isMobile, () => filteredRelations.value.length],
  ([loaded, detailRoute, mobile, visibleRelationCount]) => {
    if (loaded && visibleRelationCount > 0 && (!detailRoute || !mobile)) void restoreListScroll()
  },
  { flush: 'post' },
)

watch(statsPeriodDays, () => {
  abortStatsRequest()
  if (detailTab.value === 'stats') {
    void loadDetailStats(false)
  }
})

onMounted(() => {
  updateIsMobile()
  if (typeof window !== 'undefined') {
    window.addEventListener('resize', updateIsMobile)
  }
  void loadRelations()
  void loadSystemCommodities()
})

onBeforeUnmount(() => {
  abortRelationsRequest()
  abortAllDetailRequests()
  createOperationGeneration += 1
  createRequestController?.abort()
  createRequestController = null
  limitsOperationGeneration += 1
  confirmOperationGeneration += 1
  confirmRouteGeneration += 1
  isDeleteNavigationPending = false
  if (typeof window !== 'undefined') {
    window.removeEventListener('resize', updateIsMobile)
  }
})
</script>

<template>
  <AppPage wide class="customer-workspace-view">
    <AppTopBar class="customer-workspace-topbar" title="مشتریان" subtitle="عملیات">
      <template #leading>
        <AppBackButton class="ds-workspace-back" label="بازگشت" @click="handleBack" />
      </template>
      <template #actions>
        <AppStatusBadge
          v-if="hasLoadedRelations && actionablePendingCount"
          class="customer-pending-summary"
          tone="warning"
        >
          {{ actionablePendingCount.toLocaleString('fa-IR') }} دعوت در انتظار اقدام
        </AppStatusBadge>
      </template>
    </AppTopBar>

    <WorkspaceNotice
      v-if="createNotice"
      class="customer-workspace-global-notice ui-v2-workspace-customer-global-notice"
      v2-scope
      tone="success"
      title="دعوت مشتری ثبت شد"
      :message="createNotice"
    />

    <div
      class="customer-workspace-content workspace-master-detail ui-v2-workspace-customer-layout"
      :class="{
        'has-detail': hasDetailRoute,
        'workspace-master-detail--detail': hasDetailRoute,
      }"
    >
      <WorkspaceSection
        v-if="hasDetailRoute"
        class="customer-detail-section ui-v2-workspace-customer-detail-section"
        title="پرونده مشتری"
        v2-scope
      >
        <WorkspaceNotice
          v-if="!hasLoadedRelations && error"
          v2-scope
          tone="danger"
          role="alert"
          title="دریافت پرونده مشتری ممکن نشد"
          :message="error"
        >
          <AppButton
            class="customer-detail-retry"
            size="sm"
            variant="secondary"
            :loading="isLoading"
            @click="loadRelations(true)"
          >
            تلاش دوباره
          </AppButton>
        </WorkspaceNotice>
        <AppLoadingState
          v-else-if="!hasLoadedRelations && isLoading"
          label="در حال دریافت پرونده مشتری"
        />
        <AppEmptyState
          v-else-if="!activeRelation && hasLoadedRelations"
          tone="warning"
          title="مشتری پیدا نشد"
          message="این رابطه در لیست فعلی وجود ندارد یا هنوز همگام‌سازی نشده است."
          role="status"
        >
          <template #actions>
            <AppButton variant="secondary" @click="backToList">بازگشت به فهرست مشتریان</AppButton>
          </template>
        </AppEmptyState>
        <div
          v-else-if="activeRelation"
          class="customer-detail-shell ui-v2-workspace-customer-detail-shell"
        >
          <WorkspaceNotice
            v-if="error && hasLoadedRelations"
            v2-scope
            tone="danger"
            role="alert"
            title="نوسازی پرونده مشتری ناموفق بود"
            :message="error"
          >
            <AppButton
              class="customer-detail-refresh-retry"
              size="sm"
              variant="secondary"
              :loading="isRefreshingRelations"
              @click="loadRelations(true)"
            >
              تلاش دوباره
            </AppButton>
          </WorkspaceNotice>
          <WorkspaceDetailHeader
            header-class="customer-detail-header ui-v2-workspace-customer-detail-header"
            badges-class="customer-detail-badges ui-v2-workspace-customer-detail-badges"
          >
            <template #title>
              <CustomerNameWithBadge :name="getRelationTitle(activeRelation)" />
            </template>
            <AppStatusBadge :tone="getStatusTone(activeRelation.status)">
              {{ getStatusLabel(activeRelation.status) }}
            </AppStatusBadge>
            <AppStatusBadge
              :tone="activeRelation.customer_tier === 'tier2' ? 'primary' : 'neutral'"
            >
              {{ getTierLabel(activeRelation.customer_tier) }}
            </AppStatusBadge>
          </WorkspaceDetailHeader>

          <div
            v-if="activeRelation.status === 'pending'"
            class="customer-pending-detail ui-v2-workspace-customer-pending-detail"
          >
            <AppInsetGroup class="customer-pending-card ui-v2-workspace-customer-pending-card">
              <div class="customer-pending-card__header ui-v2-workspace-customer-pending-header">
                <div>
                  <strong>دعوت در انتظار ثبت‌نام</strong>
                  <p>{{ getRelationDescription(activeRelation) }}</p>
                </div>
                <AppStatusBadge tone="warning">دعوت</AppStatusBadge>
              </div>
              <p class="customer-pending-deadline ui-v2-workspace-customer-pending-deadline">
                {{ formatInvitationDeadline(activeRelation.expires_at) }}
              </p>
            </AppInsetGroup>
            <WorkspaceNotice
              v-if="invitationSmsStatusMessage(activeRelation.sms_status)"
              v2-scope
              tone="warning"
              title="وضعیت پیامک دعوت"
              :message="invitationSmsStatusMessage(activeRelation.sms_status)"
            />
            <WorkspaceNotice
              v-if="invitationFeedback[activeRelation.id]"
              v2-scope
              :tone="invitationFeedback[activeRelation.id]?.tone"
              title="بازخورد دعوت"
              :message="invitationFeedback[activeRelation.id]?.message"
            />
            <AppActionOverflow
              class="customer-pending-detail__actions ui-v2-workspace-customer-pending-actions"
              :actions="detailInviteCopyActions(activeRelation)"
              more-label="کپی لینک دعوت"
              @select="(id) => handleDetailInviteCopy(activeRelation, id)"
            />
            <div class="customer-pending-detail__danger ui-v2-workspace-customer-pending-danger">
              <AppButton
                variant="danger"
                block
                @click="openConfirmDialog('cancel-invitation', activeRelation)"
              >
                لغو دعوت
              </AppButton>
            </div>
          </div>

          <AppTabs
            class="ui-v2-workspace-customer-detail-tabs"
            v-else
            v-model="detailTab"
            label="بخش‌های پرونده مشتری"
            :options="availableDetailTabOptions"
            reveal-selection-on-keyboard
          />

          <WorkspaceNotice
            v-if="isTerminalRelation"
            v2-scope
            tone="info"
            title="رابطه فقط خواندنی است"
            message="این رابطه پایان یافته است؛ مشخصات و تاریخچه قابل مشاهده‌اند، اما ویرایش محدودیت‌ها، مدیریت نشست و حذف حساب در دسترس نیست."
          />

          <AppInsetGroup
            v-if="activeRelation.status !== 'pending' && detailTab === 'profile'"
            class="customer-detail-grid ui-v2-workspace-customer-detail-grid"
          >
            <AppListItem title="نام مدیریتی">
              <template #trailing>
                <CustomerNameWithBadge
                  v-if="activeRelation.management_name"
                  :name="activeRelation.management_name"
                  compact
                />
                <span v-else>ثبت نشده</span>
              </template>
            </AppListItem>
            <AppListItem
              title="شماره موبایل"
              :meta="activeRelation.mobile_number || 'ثبت نشده'"
            />
            <AppListItem
              title="وضعیت ثبت‌نام"
              :meta="activeRelation.customer_user_id ? 'تکمیل شده' : 'در انتظار ثبت‌نام'"
            />
            <AppListItem
              title="نرخ کمیسیون"
              :meta="profileCommissionSummary(activeRelation)"
            />
            <AppListItem title="فعال‌سازی" :meta="formatDate(activeRelation.activated_at)" />
            <AppListItem title="ایجاد رابطه" :meta="formatDate(activeRelation.created_at)" />
          </AppInsetGroup>

          <div
            v-else-if="canEditLimits && detailTab === 'limits'"
            class="customer-detail-list ui-v2-workspace-customer-detail-list"
          >
            <AppInsetGroup class="customer-detail-grid ui-v2-workspace-customer-detail-grid">
              <AppListItem
                v-for="item in activeRelationLimits"
                :key="item.label"
                :title="item.label"
                :meta="item.value"
              />
            </AppInsetGroup>
            <p class="customer-meta-label ui-v2-workspace-customer-meta-label">
              خالی یعنی بدون سقف
            </p>

            <div
              v-if="!isLimitsReviewOpen"
              class="customer-edit-form-card ui-v2-workspace-customer-edit-card"
            >
              <div class="customer-edit-form-grid ui-v2-workspace-customer-form-grid">
                <AppFormField label="سطح مشتری">
                  <template #default="{ id }">
                    <AppSelect
                      :id="id"
                      v-model="customerState.detailEditForm.customer_tier"
                      :options="[
                        { value: 'tier1', label: 'سطح ۱' },
                        { value: 'tier2', label: 'سطح ۲' },
                      ]"
                    />
                  </template>
                </AppFormField>

                <div
                  v-if="customerState.detailEditForm.customer_tier === 'tier2'"
                  class="customer-commission-section"
                >
                  <div class="customer-commission-section__header">
                    <strong>کمیسیون هر کالا (به هزار تومان)</strong>
                    <p class="customer-meta-label">
                      مثلاً برای ۳۰۰٬۰۰۰ تومان عدد ۳۰۰ وارد کنید. خالی = ۰ تومان.
                    </p>
                  </div>
                  <WorkspaceNotice
                    v-if="isLegacyPercentTier2(activeRelation)"
                    v2-scope
                    tone="info"
                    title="نرخ قدیمی درصدی فعال است"
                    :message="`این مشتری فعلاً نرخ درصدی ${formatPercent(activeRelation?.commission_rate)} دارد؛ با وارد کردن مبلغ تومانی زیر و ذخیره، کمیسیون به حالت تومانی هر کالا منتقل می‌شود.`"
                  />
                  <AppLoadingState
                    v-if="commoditiesLoading && !systemCommodities.length"
                    label="در حال دریافت فهرست کالاها"
                  />
                  <WorkspaceNotice
                    v-else-if="commoditiesError && !systemCommodities.length"
                    v2-scope
                    tone="danger"
                    title="خطا در دریافت کالاها"
                    :message="commoditiesError"
                  >
                    <AppButton size="sm" variant="secondary" @click="loadSystemCommodities">
                      تلاش دوباره
                    </AppButton>
                  </WorkspaceNotice>
                  <div v-else class="customer-commission-grid">
                    <AppFormField
                      v-for="commodity in systemCommodities"
                      :key="commodity.id"
                      :label="commodity.name"
                      :hint="
                        commissionPreviewText(
                          customerState.detailEditForm.commodity_commissions[String(commodity.id)],
                          commodity.name,
                        )
                      "
                    >
                      <template #default="{ id }">
                        <AppInput
                          :id="id"
                          v-model="
                            customerState.detailEditForm.commodity_commissions[String(commodity.id)]
                          "
                          inputmode="numeric"
                          placeholder="مثلاً ۳۰۰"
                          :aria-label="`کمیسیون ${commodity.name} به هزار تومان`"
                        />
                      </template>
                    </AppFormField>
                  </div>
                </div>

                <AppFormField label="حداقل مقدار معامله">
                  <template #default="{ id }">
                    <AppInput
                      :id="id"
                      v-model="customerState.detailEditForm.min_trade_quantity"
                      inputmode="numeric"
                      placeholder="مثلاً ۱۰"
                    />
                  </template>
                </AppFormField>

                <AppFormField label="حداکثر مقدار معامله">
                  <template #default="{ id }">
                    <AppInput
                      :id="id"
                      v-model="customerState.detailEditForm.max_trade_quantity"
                      inputmode="numeric"
                      placeholder="مثلاً ۵۰۰"
                    />
                  </template>
                </AppFormField>

                <AppFormField label="حداکثر تعداد روزانه">
                  <template #default="{ id }">
                    <AppInput
                      :id="id"
                      v-model="customerState.detailEditForm.max_daily_trades"
                      inputmode="numeric"
                      placeholder="مثلاً ۴"
                    />
                  </template>
                </AppFormField>

                <AppFormField label="حداکثر حجم روزانه">
                  <template #default="{ id }">
                    <AppInput
                      :id="id"
                      v-model="customerState.detailEditForm.max_daily_commodity_volume"
                      inputmode="decimal"
                      placeholder="مثلاً ۱۰۰۰"
                    />
                  </template>
                </AppFormField>
              </div>

              <WorkspaceNotice
                v-if="limitsError"
                v2-scope
                tone="danger"
                title="ذخیره تنظیمات ناموفق بود"
                :message="limitsError"
              />
              <WorkspaceNotice
                v-else-if="limitsNotice"
                v2-scope
                tone="success"
                title="تغییرات ذخیره شد"
                :message="limitsNotice"
              />

              <WorkspaceFormActions action-class="customer-inline-actions ui-v2-workspace-customer-inline-actions">
                <AppButton variant="primary" :loading="isSavingLimits" @click="saveDetailLimits">
                  مرور تغییرات
                </AppButton>
              </WorkspaceFormActions>
            </div>

            <div
              v-else
              class="customer-financial-review ui-v2-workspace-customer-financial-review"
            >
              <header
                class="customer-financial-review__heading ui-v2-workspace-customer-financial-heading"
              >
                <strong>مرور تغییرات</strong>
                <AppStatusBadge tone="success">فعال</AppStatusBadge>
              </header>
              <table
                class="customer-financial-review__table ui-v2-workspace-customer-financial-table"
              >
                <caption class="ui-v2-workspace-customer-financial-caption">
                  مقایسه تنظیمات مالی قبل و بعد
                </caption>
                <thead>
                  <tr>
                    <th scope="col">مورد</th>
                    <th scope="col">قبل</th>
                    <th scope="col">بعد</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in financialReviewRows" :key="row.key">
                    <th scope="row">{{ row.label }}</th>
                    <td data-label="قبل">{{ row.before }}</td>
                    <td data-label="بعد">{{ row.after }}</td>
                  </tr>
                </tbody>
              </table>
              <WorkspaceNotice
                v2-scope
                tone="info"
                title="اثر از این لحظه به بعد"
                message="این تغییرها فقط روی معاملات آینده اثر دارند؛ تاریخچه تکمیل‌شده عوض نمی‌شود."
              />
              <WorkspaceNotice
                v-if="limitsError"
                v2-scope
                tone="danger"
                title="ثبت تغییرات ناموفق بود"
                :message="limitsError"
              />
              <WorkspaceFormActions
                action-class="customer-financial-review__actions ui-v2-workspace-customer-financial-actions"
              >
                <AppButton
                  variant="primary"
                  :loading="isSavingLimits"
                  @click="confirmDetailLimits"
                >
                  ثبت تغییرات
                </AppButton>
                <AppButton
                  variant="secondary"
                  :disabled="isSavingLimits"
                  @click="returnToLimitsEdit"
                >
                  بازگشت و اصلاح
                </AppButton>
              </WorkspaceFormActions>
            </div>
          </div>

          <div
            v-else-if="canViewHistory && detailTab === 'trades'"
            class="customer-detail-list ui-v2-workspace-customer-detail-list"
          >
            <div class="customer-detail-toolbar ui-v2-workspace-customer-detail-toolbar">
              <strong>آخرین معاملات</strong>
              <AppButton
                size="sm"
                variant="secondary"
                :loading="detailTradesLoading"
                @click="loadDetailTrades(true)"
              >
                نوسازی
              </AppButton>
            </div>
            <WorkspaceNotice
              v-if="detailTradesError"
              v2-scope
              tone="danger"
              role="alert"
              title="خطا در دریافت معاملات"
              :message="detailTradesError"
            >
              <AppButton
                size="sm"
                variant="secondary"
                :loading="detailTradesLoading"
                @click="loadDetailTrades(true)"
                >تلاش دوباره</AppButton
              >
            </WorkspaceNotice>
            <AppLoadingState
              v-if="detailTradesLoading && !detailTrades.length"
              label="در حال دریافت ساختار معاملات"
            />
            <WorkspaceNotice
              v-if="!detailTradesLoading && !detailTradesError && !detailTrades.length"
              v2-scope
              tone="info"
              title="معامله‌ای ثبت نشده است"
              message="برای این مشتری هنوز معامله‌ای در بازه اخیر پیدا نشد."
            />
            <AppInsetGroup v-if="detailTrades.length">
              <AppListItem
                v-for="trade in detailTrades"
                :key="trade.id"
                :title="`${trade.commodity_name} - ${trade.trade_type}`"
                :description="`${trade.counterparty_name || 'طرف مقابل نامشخص'} · ${tradeSettlementLabel(trade.settlement_type)} · ${formatDate(trade.created_at)}`"
                :meta="`${Number(trade.quantity).toLocaleString('fa-IR')} × ${Number(trade.price).toLocaleString('fa-IR')}`"
              >
                <template #leading>
                  <ReceiptText :size="18" />
                </template>
              </AppListItem>
            </AppInsetGroup>
          </div>

          <div
            v-else-if="canViewHistory && detailTab === 'stats'"
            class="customer-detail-list ui-v2-workspace-customer-detail-list"
          >
            <AppFilterChips
              class="customer-period-tabs ui-v2-workspace-customer-period-tabs"
              v-model="statsPeriodKey"
              label="بازه گزارش مشتری"
              :options="statsPeriodOptions"
            />
            <WorkspaceNotice
              v-if="detailStatsError"
              v2-scope
              tone="danger"
              role="alert"
              title="خطا در دریافت آمار"
              :message="detailStatsError"
            >
              <AppButton
                size="sm"
                variant="secondary"
                :loading="detailStatsLoading"
                @click="loadDetailStats(true)"
                >تلاش دوباره</AppButton
              >
            </WorkspaceNotice>
            <AppLoadingState
              v-if="detailStatsLoading && !detailStats"
              label="در حال آماده‌سازی ساختار آمار"
            />
            <AppInsetGroup
              v-if="detailStats"
              class="customer-stats-grid ui-v2-workspace-customer-stats-grid"
            >
              <AppListItem
                title="تعداد معاملات"
                :meta="Number(detailStats.trade_count).toLocaleString('fa-IR')"
              />
              <AppListItem
                title="حجم کل"
                :meta="Number(detailStats.total_quantity).toLocaleString('fa-IR')"
              />
              <AppListItem
                title="سود کمیسیون"
                :meta="formatToman(detailStats.commission_profit_toman)"
              />
              <div
                class="customer-stats-commodities ui-v2-workspace-customer-stats-commodities"
              >
                <span class="customer-meta-label ui-v2-workspace-customer-meta-label"
                  >تفکیک کالا</span
                >
                <ul>
                  <li v-for="commodity in detailStats.commodities" :key="commodity.commodity_id">
                    <span>{{ commodity.commodity_name }}</span>
                    <strong>{{
                      Number(commodity.total_quantity).toLocaleString('fa-IR')
                    }}</strong>
                  </li>
                </ul>
              </div>
            </AppInsetGroup>
            <WorkspaceNotice
              v-if="!detailStatsLoading && !detailStatsError && !detailStats"
              v2-scope
              tone="info"
              title="آماری در دسترس نیست"
              message="برای این مشتری هنوز گزارش قابل نمایش وجود ندارد."
            />
          </div>

          <div
            v-else-if="canManageSessions && detailTab === 'sessions'"
            class="customer-detail-list ui-v2-workspace-customer-detail-list"
          >
            <RelationSessionsTab
              :sessions="detailSessions"
              :loading="detailSessionsLoading"
              :error="detailSessionsError"
              :notice="sessionNotice"
              heading="نشست‌های فعال مشتری"
              empty-title="نشست فعالی وجود ندارد"
              empty-message="برای این مشتری نشست فعالی ثبت نشده است."
              loading-label="در حال دریافت نشست‌ها"
              :describe-session="getSessionDescription"
              @retry="loadDetailSessions(true)"
              @terminate="handleTerminateSessionRequest"
            />
          </div>

          <div
            v-else-if="(canDeleteAccount || canCloseRelationOnly) && detailTab === 'danger'"
            class="customer-detail-list ui-v2-workspace-customer-detail-list"
          >
            <AppDangerZone
              v-if="canDeleteAccount"
              title="اقدامات حساس مشتری"
            >
              <div class="customer-danger-card ui-v2-workspace-customer-danger-card">
                <ShieldAlert :size="22" />
                <div>
                  <strong>حذف حساب</strong>
                </div>
              </div>
              <WorkspaceFormActions action-class="customer-inline-actions ui-v2-workspace-customer-inline-actions">
                <AppButton variant="danger" @click="openAccountDeletionDialog(activeRelation)">
                  بررسی و حذف حساب
                </AppButton>
              </WorkspaceFormActions>
            </AppDangerZone>
            <AppDangerZone
              v-else
              title="بستن رابطه مشتری"
            >
              <div class="customer-danger-card ui-v2-workspace-customer-danger-card">
                <ShieldAlert :size="22" />
                <div>
                  <strong>بستن رابطه بدون حذف حساب</strong>
                </div>
              </div>
              <WorkspaceFormActions action-class="customer-inline-actions ui-v2-workspace-customer-inline-actions">
                <AppButton
                  variant="danger"
                  @click="openConfirmDialog('close-relation', activeRelation)"
                >
                  بررسی و بستن رابطه
                </AppButton>
              </WorkspaceFormActions>
            </AppDangerZone>
          </div>
        </div>
      </WorkspaceSection>

      <WorkspaceSection
        v-if="!hasDetailRoute || !isMobile"
        class="customer-list-section ui-v2-workspace-customer-list-section"
        title="لیست مشتریان"
        v2-scope
      >
        <template #actions>
          <div
            v-if="hasLoadedRelations && actionablePendingCount"
            class="workspace-summary-badges ui-v2-workspace-customer-summary-badges"
          >
            <AppStatusBadge tone="warning">
              {{ actionablePendingCount.toLocaleString('fa-IR') }} دعوت در انتظار اقدام
            </AppStatusBadge>
          </div>
        </template>
        <div class="customer-list-controls ui-v2-workspace-customer-list-controls">
          <AppSearchField
            v-model="searchQuery"
            label="جستجوی مشتری"
            placeholder="نام، شماره موبایل یا نام حساب را جستجو کنید."
          />
          <AppFilterChips
            class="ui-v2-workspace-customer-filter-chips"
            v-model="relationFilter"
            label="فیلتر مشتریان"
            focus-selection-on-keyboard
            :options="relationFilterOptions"
          />
        </div>

        <WorkspaceNotice
          v-if="error && (!hasDetailRoute || hasLoadedRelations)"
          v2-scope
          tone="danger"
          role="alert"
          title="خطا در دریافت مشتریان"
          :message="error"
        >
          <AppButton
            class="customer-list-retry"
            size="sm"
            variant="secondary"
            :loading="isLoading || isRefreshingRelations"
            @click="loadRelations(true)"
          >
            تلاش دوباره
          </AppButton>
        </WorkspaceNotice>
        <AppLoadingState
          v-if="isLoading && !hasDetailRoute"
          label="در حال دریافت ساختار فهرست مشتریان"
        />
        <WorkspaceNotice
          v-if="listActionNotice"
          v2-scope
          tone="success"
          title="اقدام انجام شد"
          :message="listActionNotice"
        />
        <AppEmptyState
          v-if="hasLoadedRelations && !customerState.orderedRelations.value.length"
          tone="info"
          title="هنوز مشتری ثبت نشده است"
          message="برای شروع، از دکمه افزودن مشتری استفاده کنید."
          role="status"
        >
          <template #actions>
            <AppButton variant="primary" @click="openCreatePanel">افزودن مشتری</AppButton>
          </template>
        </AppEmptyState>
        <AppEmptyState
          v-else-if="hasLoadedRelations && !filteredRelations.length"
          tone="info"
          title="نتیجه‌ای پیدا نشد"
          message="فیلتر یا عبارت جستجو را تغییر دهید."
          role="status"
        >
          <template #actions>
            <AppButton variant="secondary" @click="clearCustomerSearch"
              >پاک کردن جستجو و فیلتر</AppButton
            >
          </template>
        </AppEmptyState>
        <div
          v-if="hasLoadedRelations && filteredRelations.length"
          ref="relationListRef"
          class="workspace-relation-list ui-v2-workspace-customer-relation-list"
          @scroll.passive="handleListScroll"
        >
          <AppInsetGroup
            v-if="visiblePendingRelations.length"
            class="customer-list-group ui-v2-workspace-customer-list-group"
            title="دعوت‌های در انتظار"
          >
            <RelationPendingCard
              v-for="relation in visiblePendingRelations"
              :key="relation.id"
              card-class="customer-pending-card"
              :title="getRelationTitle(relation)"
              :mobile-number="relation.mobile_number || ''"
              :sms-status-message="invitationSmsStatusMessage(relation.sms_status) || ''"
              :copied-surface="copiedRelationId === relation.id ? copiedInvitationSurface : null"
              :has-registration-link="Boolean(invitationRelationLink(relation, 'web'))"
              :has-bot-link="Boolean(invitationRelationLink(relation, 'bot'))"
              :has-web-link="Boolean(invitationRelationLink(relation, 'web'))"
              :feedback="invitationFeedback[relation.id] ?? null"
              :deadline-label="formatInvitationDeadline(relation.expires_at)"
              @select-detail="openRelation(relation.id)"
              @copy-bot="copyRegistrationLink(relation, 'bot')"
              @copy-web="copyRegistrationLink(relation, 'web')"
              @cancel-invitation="openConfirmDialog('cancel-invitation', relation)"
            >
              <template #title>
                <CustomerNameWithBadge :name="getRelationTitle(relation)" compact />
              </template>
            </RelationPendingCard>
          </AppInsetGroup>

          <AppInsetGroup
            v-if="visibleManageableRelations.length"
            class="customer-list-group ui-v2-workspace-customer-list-group"
            title="پرونده‌های مشتریان"
          >
            <AppListItem
              v-for="relation in visibleManageableRelations"
              :key="relation.id"
              :title="getRelationTitle(relation)"
              :description="getRelationDescription(relation)"
              interactive
              @select="openRelation(relation.id)"
            >
              <template #title>
                <CustomerNameWithBadge :name="getRelationTitle(relation)" compact />
              </template>
              <template #leading>
                <Users :size="18" />
              </template>
              <template #trailing>
                <div class="customer-list-badges ui-v2-workspace-customer-list-badges">
                  <AppStatusBadge
                    :tone="
                      activeRelation?.id === relation.id
                        ? 'primary'
                        : getStatusTone(relation.status)
                    "
                  >
                    {{
                      activeRelation?.id === relation.id
                        ? 'انتخاب‌شده'
                        : getStatusLabel(relation.status)
                    }}
                  </AppStatusBadge>
                </div>
              </template>
            </AppListItem>
          </AppInsetGroup>
        </div>
      </WorkspaceSection>
    </div>

    <AppConfirmDialog
      :open="isConfirmDialogOpen"
      :title="confirmTitle"
      :message="confirmMessage"
      :confirm-label="
        confirmAction === 'terminate-session'
          ? 'پایان همین نشست'
          : confirmAction === 'close-relation'
            ? 'بستن همین رابطه'
            : 'لغو رابطه و دعوت'
      "
      :tone="confirmAction === 'terminate-session' ? 'warning' : 'danger'"
      :busy="isConfirmBusy"
      :error="confirmError"
      :confirm-disabled="isConfirmBusy"
      @cancel="closeConfirmDialog"
      @confirm="handleConfirmAction"
    />

    <WorkspaceAccountDeletionDialog
      :open="isAccountDeletionDialogOpen"
      :subject-name="confirmRelation ? getRelationTitle(confirmRelation) : ''"
      :busy="isConfirmBusy"
      :error="confirmError"
      @cancel="closeAccountDeletionDialog"
      @confirm="handleConfirmAction"
    />

    <AppFab
      v-show="!hasDetailRoute || !isMobile"
      class="customer-workspace-create"
      size="extended"
      label="افزودن مشتری"
      extended-label="افزودن مشتری"
      @click="openCreatePanel"
    >
      <UserPlus :size="20" />
    </AppFab>

    <component
      :is="isMobile ? AppBottomSheet : AppResponsiveDialog"
      :open="isCreatePanelOpen"
      title="افزودن مشتری"
      :show-close="!isCreateSubmitting"
      :close-on-backdrop="!isCreateSubmitting"
      :close-on-escape="!isCreateSubmitting"
      @close="closeCreatePanel"
    >
      <div class="customer-create-panel ui-v2-workspace-customer-create-panel">
        <fieldset
          class="ui-v2-workspace-customer-create-fieldset"
          :disabled="isCreateSubmitting"
          :aria-busy="isCreateSubmitting ? 'true' : undefined"
        >
          <legend>اطلاعات دعوت مشتری</legend>
          <AppFormField label="نام مدیریتی">
            <template #default="{ id }">
              <AppInput
                :id="id"
                v-model="customerState.createForm.management_name"
                placeholder="مثلاً حسن رضایی"
              />
            </template>
          </AppFormField>

          <AppFormField label="شماره موبایل">
            <template #default="{ id }">
              <AppInput
                :id="id"
                v-model="customerState.createForm.mobile_number"
                inputmode="tel"
                placeholder="0912xxxxxxx"
              />
            </template>
          </AppFormField>

          <AppFormField label="سطح مشتری">
            <template #default="{ id }">
              <AppSelect
                :id="id"
                v-model="customerState.createForm.customer_tier"
                :options="[
                  { value: 'tier1', label: 'سطح ۱' },
                  { value: 'tier2', label: 'سطح ۲' },
                ]"
                @update:model-value="handleCreateTierChange"
              />
            </template>
          </AppFormField>

          <div
            v-if="customerState.createForm.customer_tier === 'tier2'"
            class="customer-commission-section"
          >
            <div class="customer-commission-section__header">
              <strong>کمیسیون هر کالا (به هزار تومان)</strong>
              <p class="customer-meta-label">
                مثلاً برای ۳۰۰٬۰۰۰ تومان عدد ۳۰۰ وارد کنید. خالی = ۰ تومان.
              </p>
            </div>
            <AppLoadingState
              v-if="commoditiesLoading && !systemCommodities.length"
              label="در حال دریافت فهرست کالاها"
            />
            <WorkspaceNotice
              v-else-if="commoditiesError && !systemCommodities.length"
              v2-scope
              tone="danger"
              title="خطا در دریافت کالاها"
              :message="commoditiesError"
            >
              <AppButton size="sm" variant="secondary" @click="loadSystemCommodities">
                تلاش دوباره
              </AppButton>
            </WorkspaceNotice>
            <div v-else class="customer-commission-grid">
              <AppFormField
                v-for="commodity in systemCommodities"
                :key="commodity.id"
                :label="commodity.name"
                :hint="
                  commissionPreviewText(
                    customerState.createForm.commodity_commissions[String(commodity.id)],
                    commodity.name,
                  )
                "
              >
                <template #default="{ id }">
                  <AppInput
                    :id="id"
                    v-model="
                      customerState.createForm.commodity_commissions[String(commodity.id)]
                    "
                    inputmode="numeric"
                    placeholder="مثلاً ۳۰۰"
                    :aria-label="`کمیسیون ${commodity.name} به هزار تومان`"
                  />
                </template>
              </AppFormField>
            </div>
          </div>

          <div class="customer-edit-form-grid ui-v2-workspace-customer-form-grid">
            <AppFormField label="حداقل مقدار معامله">
              <template #default="{ id }">
                <AppInput
                  :id="id"
                  v-model="customerState.createForm.min_trade_quantity"
                  inputmode="numeric"
                  placeholder="اختیاری"
                />
              </template>
            </AppFormField>
            <AppFormField label="حداکثر مقدار معامله">
              <template #default="{ id }">
                <AppInput
                  :id="id"
                  v-model="customerState.createForm.max_trade_quantity"
                  inputmode="numeric"
                  placeholder="اختیاری"
                />
              </template>
            </AppFormField>
            <AppFormField label="حداکثر تعداد روزانه">
              <template #default="{ id }">
                <AppInput
                  :id="id"
                  v-model="customerState.createForm.max_daily_trades"
                  inputmode="numeric"
                  placeholder="اختیاری"
                />
              </template>
            </AppFormField>
            <AppFormField label="حداکثر حجم روزانه">
              <template #default="{ id }">
                <AppInput
                  :id="id"
                  v-model="customerState.createForm.max_daily_commodity_volume"
                  inputmode="numeric"
                  placeholder="اختیاری"
                />
              </template>
            </AppFormField>
          </div>
          <p class="customer-meta-label ui-v2-workspace-customer-meta-label">
            خالی یعنی بدون سقف
          </p>

          <div
            v-if="generatedCreateAccountName"
            class="customer-generated-account ui-v2-workspace-customer-generated-account"
          >
            <span class="customer-meta-label ui-v2-workspace-customer-meta-label">دعوت مشتری</span>
            <strong>آماده ثبت</strong>
          </div>
        </fieldset>

        <WorkspaceNotice
          v-if="createError"
          v2-scope
          tone="danger"
          title="ثبت دعوت ناموفق بود"
          :message="createError"
        />
        <WorkspaceNotice
          v-else-if="createNotice"
          v2-scope
          tone="success"
          title="دعوت ثبت شد"
          :message="createNotice"
        />

        <WorkspaceFormActions
          action-class="ui-v2-workspace-inline-form-actions ui-v2-workspace-customer-create-actions"
        >
          <AppButton variant="secondary" :disabled="isCreateSubmitting" @click="closeCreatePanel">
            انصراف
          </AppButton>
          <AppButton variant="primary" :loading="isCreateSubmitting" @click="createRelation">
            ثبت دعوت مشتری
          </AppButton>
        </WorkspaceFormActions>
      </div>
    </component>
  </AppPage>
</template>

<style scoped>
.customer-workspace-view {
  min-block-size: 100%;
  background: var(--md-sys-color-surface);
  color: var(--md-sys-color-on-surface);
}

.customer-workspace-content {
  display: grid;
  gap: 0.75rem;
  min-inline-size: 0;
  padding-inline: 1rem;
  padding-block: 0.5rem 1rem;
}

.customer-detail-section,
.customer-list-section {
  min-inline-size: 0;
}

.customer-detail-shell {
  display: grid;
  gap: 1rem;
  min-inline-size: 0;
  padding: 1rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.customer-list-controls {
  display: grid;
  gap: 0.5rem;
  min-inline-size: 0;
}

.workspace-relation-list {
  display: grid;
  gap: 0.5rem;
  min-inline-size: 0;
  padding-bottom: 5rem;
}

.customer-list-group {
  min-inline-size: 0;
}

.customer-detail-grid,
.customer-stats-grid,
.customer-detail-list {
  display: grid;
  gap: 0.5rem;
  min-inline-size: 0;
}

.customer-edit-form-card,
.customer-financial-review {
  display: grid;
  gap: 0.75rem;
  padding: 0.9rem 1rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.customer-edit-form-grid {
  display: grid;
  gap: 0.75rem;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
}

.customer-commission-section {
  grid-column: 1 / -1;
  display: grid;
  gap: 0.65rem;
  padding: 0.85rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container);
}

.customer-commission-section__header {
  display: grid;
  gap: 0.25rem;
}

.customer-commission-section__header strong {
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
}

.customer-commission-grid {
  display: grid;
  gap: 0.65rem;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
}

.customer-financial-review__heading,
.customer-detail-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.customer-financial-review__table {
  inline-size: 100%;
  border-collapse: collapse;
  font-size: var(--md-sys-typescale-body-small-size);
}

.customer-financial-review__table th,
.customer-financial-review__table td {
  padding: 0.5rem 0.4rem;
  text-align: start;
  border-block-end: 1px solid var(--md-sys-color-outline-variant);
}

.customer-financial-caption {
  caption-side: top;
  text-align: start;
  padding-block-end: 0.4rem;
  color: var(--md-sys-color-on-surface-variant);
}

.customer-meta-label {
  margin: 0;
  font-size: var(--md-sys-typescale-body-small-size);
  color: var(--md-sys-color-on-surface-variant);
}

.customer-danger-card {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  min-block-size: 48px;
  color: var(--md-sys-color-on-surface);
}

.customer-danger-card strong {
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
}

.customer-pending-summary {
  white-space: nowrap;
}

.customer-workspace-create {
  position: fixed;
  inset-block-end: calc(var(--ds-bottom-nav-height, 80px) + env(safe-area-inset-bottom, 0px) + 1rem);
  inset-inline-end: 1rem;
  z-index: var(--md-sys-z-fab);
}

.customer-create-panel {
  display: grid;
  gap: 0.75rem;
  min-inline-size: 0;
}

.ui-v2-workspace-customer-create-fieldset {
  border: 0;
  padding: 0;
  margin: 0;
  display: grid;
  gap: 0.75rem;
  min-inline-size: 0;
}

.ui-v2-workspace-customer-create-fieldset legend {
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
  margin-block-end: 0.25rem;
}

.customer-generated-account {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  padding: 0.75rem 0.9rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
  border: 1px solid var(--md-sys-color-outline-variant);
  color: var(--md-sys-color-on-surface);
}

@media (min-width: 1024px) {
  .customer-workspace-create {
    inset-block-end: 1.5rem;
    inset-inline-end: 1.5rem;
  }
}

@media (min-width: 900px) {
  .customer-workspace-content {
    grid-template-columns: minmax(320px, 390px) minmax(0, 1fr);
    align-items: start;
    gap: 1rem;
  }

  .customer-workspace-content:not(.has-detail) {
    grid-template-columns: minmax(0, 1fr);
  }

  .customer-list-section {
    order: 1;
    position: sticky;
    inset-block-start: 5rem;
    max-block-size: calc(100dvh - 8rem);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }

  .customer-detail-section {
    order: 2;
  }

  .customer-workspace-content.has-detail .workspace-relation-list {
    overflow-y: auto;
    overscroll-behavior: contain;
  }
}

@media (prefers-reduced-motion: reduce) {
  .customer-workspace-view,
  .customer-workspace-create,
  .customer-detail-shell,
  .customer-edit-form-card,
  .customer-financial-review {
    transition: none;
  }
}
</style>
