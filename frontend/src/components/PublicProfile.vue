<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { MessageCircle, Settings, ShieldBan, ShieldCheck, Wrench } from 'lucide-vue-next'
import CustomerNameWithBadge from './CustomerNameWithBadge.vue'
import { AppButton, AppConfirmDialog, AppErrorState, AppListItem, AppSkeleton } from './ui'
import {
  ProfileActions,
  ProfileAdminControls,
  ProfileContactSection,
  ProfileIdentityHeader,
  ProfileRelationshipSection,
  ProfileSummary,
  ProfileTradeHistoryPanel,
  type ProfileActionItem,
  type ProfileFilterOption,
  type ProfileTradeHistoryItem,
} from './profile'
import { isAdminRoleValue, readCachedCurrentUserRole } from '../utils/adminAccess'
import { apiFetch } from '../utils/auth'
import { buildChatFileUrl, getAvatarInitial, uploadAvatarImage } from '../utils/chatFiles'
import { currentUserSummary } from '../utils/currentUser'
import { routeRequestJson } from '../utils/routeRequest'
import { formatLastSeenStatus, isUserOnline as isPresenceOnline } from '../utils/userPresence'
import { formatIranDate } from '../utils/iranTime'
import { useWebSocket } from '../composables/useWebSocket'
import { WS_NOTIFICATION_EVENTS } from '../types/notifications'

const props = defineProps<{
  user: { id: number; account_name: string } | null
  viewerUserId?: number | null
  apiBaseUrl: string
  jwtToken: string | null
  initialOwnerWorkspace?: 'customers' | 'accountants' | null
  hideBackButton?: boolean
}>()

const emit = defineEmits(['navigate'])
const { on: wsOn, off: wsOff } = useWebSocket()

interface PublicUser {
  id: number
  account_name: string
  avatar_file_id?: string | null
  mobile_number?: string | null
  address?: string | null
  last_seen_at?: string | null
  created_at_jalali?: string | null
  trades_count?: number | null
  accountant_relations?: PublicAccountantRelationSummary[]
  customer_owner_user_id?: number | null
  customer_owner_account_name?: string | null
  customer_management_name?: string | null
  customer_tier?: 'tier1' | 'tier2' | null
}

interface PublicAccountantRelationSummary {
  accountant_user_id?: number | null
  accountant_account_name?: string | null
  relation_display_name: string
  duty_description?: string | null
}

interface CounterpartyDirectoryEntry {
  id: number
  account_name: string
  mobile_number?: string | null
}

interface CommodityFilterOption {
  id: number
  name: string
  suggestions: string[]
}

interface ProfileStatCard {
  key: string
  label: string
  value: string
}

interface ProfileActionCard {
  key: 'message' | 'block_toggle' | 'admin_settings'
  label: string
  description?: string | null
  disabled?: boolean
}

interface PublicBlockStatus {
  can_block: boolean
  can_block_now: boolean
  max_blocked: number
  current_blocked: number
  remaining: number
  reason_code?: string | null
  reason_message?: string | null
}

type PublicBlockActionKind = 'block' | 'unblock'

interface PendingPublicBlockAction {
  kind: PublicBlockActionKind
  targetUserId: number
}

interface PublicBlockFeedback {
  tone: 'success' | 'error'
  message: string
}

const profileData = ref<PublicUser | null>(null)
const mutualTrades = ref<ProfileTradeHistoryItem[]>([])
const isLoading = ref(true)
const error = ref('')
const isHistoryLoading = ref(false)
const isHistoryLoadingMore = ref(false)
const historyError = ref('')
const historyPaginationError = ref('')
const historyNextCursor = ref<string | null>(null)
const historyHasMore = ref(false)
const historyFromDate = ref('')
const historyToDate = ref('')
const historyCommodityQuery = ref('')
const historyTradeType = ref('')
const historySettlementType = ref('')
const historyActivePresetMonths = ref<number | null>(null)
const historyLoadedQueryKey = ref('')
const historyExportingFormat = ref<'excel' | 'pdf' | null>(null)
const historyCommodityOptions = ref<CommodityFilterOption[]>([])
const historyCommodityOptionsLoading = ref(false)
const historyCommodityOptionsLoaded = ref(false)
const historyCounterpartyUserId = ref<number | null>(null)
const historyCounterpartyOptions = ref<CounterpartyDirectoryEntry[]>([])
const historyCounterpartyOptionsLoading = ref(false)
const historyCounterpartyOptionsLoaded = ref(false)
const historyCounterpartyError = ref('')
let historyRequestRevision = 0
let profileRequestRevision = 0
let realtimeTradeRefreshTimer: ReturnType<typeof setTimeout> | null = null
const avatarBusy = ref(false)
const avatarInput = ref<HTMLInputElement | null>(null)
const addressEditing = ref(false)
const addressDraft = ref('')
const addressBusy = ref(false)
const addressError = ref('')
const publicBlockBusy = ref(false)
const publicBlockState = ref<boolean | null>(null)
const publicBlockStatus = ref<PublicBlockStatus | null>(null)
const pendingPublicBlockAction = ref<PendingPublicBlockAction | null>(null)
const publicBlockDialogError = ref('')
const publicBlockFeedback = ref<PublicBlockFeedback | null>(null)
const appliedInitialOwnerWorkspace = ref<'customers' | 'accountants' | null>(null)
const viewerRole = computed(() => readCachedCurrentUserRole())
const requestedProfileUserId = computed(() => {
  const profileUserId = Number(props.user?.id)
  return Number.isInteger(profileUserId) && profileUserId > 0 ? profileUserId : null
})
const isRequestedProfileOwnedByViewer = computed(() => {
  const profileUserId = requestedProfileUserId.value
  const viewerUserId = Number(props.viewerUserId)
  return profileUserId !== null
    && Number.isInteger(viewerUserId)
    && viewerUserId > 0
    && profileUserId === viewerUserId
})

function asTrimmedString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function asSafeMaskedMobile(value: unknown): string | null {
  const mobile = asTrimmedString(value)
  if (!mobile) return null

  // Never accept a fully readable number as a "masked" value. The server may
  // use ASCII or Persian digits, but a valid projection must contain enough
  // masking characters to make the disclosure non-reversible here.
  const isAllowedShape = /^[0-9۰-۹٠-٩+()\-\s*＊•●xX]+$/.test(mobile)
  const maskingCharacters = mobile.match(/[＊*•●xX]/g)?.length || 0
  const digitCharacters = mobile.match(/[0-9۰-۹٠-٩]/g)?.length || 0
  return isAllowedShape && maskingCharacters >= 2 && digitCharacters >= 2
    ? mobile
    : null
}

function normalizePublicProfile(payload: PublicUser, isRequestedSelfProfile: boolean): PublicUser {
  const id = Number(payload.id)
  const commonProfile: PublicUser = {
    id,
    account_name: asTrimmedString(payload.account_name) || '',
    avatar_file_id: asTrimmedString(payload.avatar_file_id),
  }

  // Contact fields are product-visible on every authorized profile. Other
  // owner-only fields still fail closed if an older response is over-broad.
  if (!isRequestedSelfProfile) {
    return {
      ...commonProfile,
      mobile_number: asTrimmedString(payload.mobile_number),
      address: asTrimmedString(payload.address),
    }
  }

  return {
    ...payload,
    ...commonProfile,
    mobile_number: asTrimmedString(payload.mobile_number),
    address: asTrimmedString(payload.address),
    last_seen_at: asTrimmedString(payload.last_seen_at),
    created_at_jalali: asTrimmedString(payload.created_at_jalali),
    trades_count: Number.isFinite(Number(payload.trades_count)) ? Number(payload.trades_count) : null,
  }
}

const isOwnProfile = computed(() => {
  return profileData.value !== null && isRequestedProfileOwnedByViewer.value
})
const viewerIsAdmin = computed(() => isAdminRoleValue(viewerRole.value))
const showVisitorSections = computed(() => !isOwnProfile.value)
const showOwnerSections = computed(() => isOwnProfile.value)
const showAdminSections = computed(() => !isOwnProfile.value && viewerIsAdmin.value)
const viewerIsCustomer = computed(() => {
  return currentUserSummary.value?.is_customer === true || (isOwnProfile.value && customerProfileContext.value !== null)
})
const viewerIsAccountant = computed(() => currentUserSummary.value?.is_accountant === true)
const profileAvatarUrl = computed(() => buildChatFileUrl(profileData.value?.avatar_file_id ?? null, props.apiBaseUrl))
const profileDisplayName = computed(() => (
  (isOwnProfile.value && asTrimmedString(profileData.value?.customer_management_name))
  || profileData.value?.account_name
  || ''
))
const profilePresenceStatus = computed(() => (
  isOwnProfile.value
    ? formatLastSeenStatus(profileData.value?.last_seen_at, { emptyText: null })
    : null
))
const profileIsOnline = computed(() => (
  isOwnProfile.value && isPresenceOnline(profileData.value?.last_seen_at)
))
const profileMobileNumber = computed(() => {
  return asTrimmedString(profileData.value?.mobile_number) || 'ثبت نشده'
})
const accountantRelations = computed<PublicAccountantRelationSummary[]>(() => {
  return isOwnProfile.value && Array.isArray(profileData.value?.accountant_relations)
    ? profileData.value!.accountant_relations!
    : []
})
const customerProfileContext = computed(() => {
  if (!isOwnProfile.value || !profileData.value?.customer_management_name || !profileData.value?.customer_tier) {
    return null
  }

  return {
    ownerAccountName: profileData.value.customer_owner_account_name || null,
    managementName: profileData.value.customer_management_name,
    customerTier: profileData.value.customer_tier,
  }
})
const showCustomerTierInProfileBanner = computed(() => {
  return false
})
const customerTierLabelText = computed(() => {
  if (!customerProfileContext.value || !showCustomerTierInProfileBanner.value) return ''
  return customerProfileContext.value.customerTier === 'tier2' ? 'سطح 2' : 'سطح 1'
})
const shouldHideCustomerTradeRelationshipDetails = computed(() => {
  return viewerIsCustomer.value || (isOwnProfile.value && customerProfileContext.value !== null)
})
const showTargetTradeHistory = computed(() => {
  return isOwnProfile.value
})
const tradeHistoryPerspectiveUserId = computed(() => {
  if (showTargetTradeHistory.value) {
    const profileUserId = Number(profileData.value?.id)
    return Number.isInteger(profileUserId) && profileUserId > 0 ? profileUserId : null
  }

  const viewerUserId = Number(props.viewerUserId)
  return Number.isInteger(viewerUserId) && viewerUserId > 0 ? viewerUserId : null
})
const tradeHistoryTitle = computed(() => {
  if (isOwnProfile.value) {
    return 'تاریخچه معاملات من'
  }
  return showTargetTradeHistory.value ? 'تاریخچه معاملات این کاربر' : 'تاریخچه معاملات مشترک'
})
const tradeHistoryEmptyText = computed(() => {
  if (isOwnProfile.value) {
    return 'هنوز هیچ معامله‌ای انجام نداده‌اید.'
  }
  return showTargetTradeHistory.value ? 'هیچ معامله‌ای برای این کاربر یافت نشد.' : 'هیچ معامله مشترکی یافت نشد.'
})

const historyPresetOptions = [
  { label: '۱ ماه', months: 1 },
  { label: '۳ ماه', months: 3 },
  { label: '۶ ماه', months: 6 },
  { label: '۱۲ ماه', months: 12 },
]
const historyPresetChipOptions = computed(() => historyPresetOptions.map((preset) => ({
  key: String(preset.months),
  label: preset.label,
})))
const historyTradeTypeOptions: ProfileFilterOption[] = [
  { value: '', label: 'همه جهت‌ها' },
  { value: 'buy', label: 'خرید' },
  { value: 'sell', label: 'فروش' },
]
const historySettlementTypeOptions: ProfileFilterOption[] = [
  { value: '', label: 'همه تسویه‌ها' },
  { value: 'cash', label: 'نقد حاضر' },
  { value: 'tomorrow', label: 'فردایی' },
  { value: 'day_after_tomorrow', label: 'پس‌فردایی' },
]
const historyPresetChipValue = computed(() => (historyActivePresetMonths.value ? String(historyActivePresetMonths.value) : ''))
const historyFromDateLabel = computed(() => formatHistoryDateLabel(historyFromDate.value))
const historyToDateLabel = computed(() => formatHistoryDateLabel(historyToDate.value))
const historyShouldShowCounterpartyFilter = computed(() => (
  isOwnProfile.value && !shouldHideCustomerTradeRelationshipDetails.value
))

function getNormalizedHistoryCommodityQuery() {
  return typeof historyCommodityQuery.value === 'string' ? historyCommodityQuery.value.trim() : ''
}
const hasLoadedHistoryOnce = computed(() => Boolean(historyLoadedQueryKey.value))
const hasActiveHistoryFilters = computed(() => {
  return Boolean(
    historyFromDate.value
    || historyToDate.value
    || getNormalizedHistoryCommodityQuery()
    || historyCounterpartyUserId.value
    || historyTradeType.value
    || historySettlementType.value,
  )
})
const historyCommoditySelectOptions = computed(() => {
  const options = new Map<string, CommodityFilterOption>()

  historyCommodityOptions.value.forEach((option) => {
    options.set(option.name, option)
  })
  mutualTrades.value.forEach((trade, index) => {
    const name = typeof trade.commodity_name === 'string' ? trade.commodity_name.trim() : ''
    if (!name || options.has(name)) return
    options.set(name, {
      id: -1 - index,
      name,
      suggestions: [name],
    })
  })

  return Array.from(options.values())
})
const historyCommodityAppSelectOptions = computed<ProfileFilterOption[]>(() => [
  { value: '', label: 'همه کالاها' },
  ...historyCommoditySelectOptions.value.map((option) => ({
    value: option.name,
    label: option.name,
  })),
])
const historyCounterpartySelectValue = computed({
  get: () => (historyCounterpartyUserId.value ? String(historyCounterpartyUserId.value) : ''),
  set: (value: string) => {
    setHistoryCounterpartyValue(value)
  },
})
const historyCounterpartyAppSelectOptions = computed<ProfileFilterOption[]>(() => [
  { value: '', label: 'همه همکاران' },
  ...historyCounterpartyOptions.value.map((entry) => ({
    value: String(entry.id),
    label: formatCounterpartyLabel(entry),
  })),
])
const targetCustomerHistoryContext = computed(() => {
  if (isOwnProfile.value || !showTargetTradeHistory.value || !customerProfileContext.value) {
    return null
  }

  return {
    ownerAccountName: customerProfileContext.value.ownerAccountName,
    customerTier: customerProfileContext.value.customerTier,
  }
})

const showPublicBlockAction = computed(() => {
  return showVisitorSections.value
    && !!profileData.value
    && customerProfileContext.value === null
    && !viewerIsCustomer.value
    && !viewerIsAccountant.value
})
const publicBlockActionDisabled = computed(() => {
  if (publicBlockState.value === true) return false
  if (!publicBlockStatus.value) return false
  return !publicBlockStatus.value.can_block_now
})
const publicBlockActionDescription = computed(() => {
  if (publicBlockState.value === true) {
    return null
  }
  if (!publicBlockStatus.value) return null
  if (!publicBlockStatus.value.can_block) {
    return 'قابلیت بلاک برای نقش فعلی شما فعال نیست.'
  }
  if (!publicBlockStatus.value.can_block_now) {
    return 'ظرفیت بلاک شما تکمیل است.'
  }
  return null
})
const publicBlockActionLabel = computed(() => {
  if (publicBlockBusy.value) {
    return 'در حال ثبت...'
  }
  if (pendingPublicBlockAction.value) {
    return 'در انتظار تأیید...'
  }
  if (publicBlockState.value === true) {
    return 'رفع بلاک'
  }
  if (publicBlockState.value === false) {
    return 'بلاک کاربر'
  }
  return 'بلاک / رفع بلاک'
})
const pendingPublicBlockConfirmation = computed(() => {
  const pendingAction = pendingPublicBlockAction.value
  if (!pendingAction) return null

  const isUnblock = pendingAction.kind === 'unblock'
  return {
    title: isUnblock
      ? 'رفع بلاک کاربر؟'
      : 'بلاک کاربر؟',
    message: isUnblock
      ? 'پس از تأیید، وضعیت فقط با پاسخ معتبر سرور به‌روزرسانی می‌شود.'
      : 'با تأیید شما، درخواست بلاک ارسال می‌شود و وضعیت فقط با پاسخ معتبر سرور به‌روزرسانی می‌شود.',
    confirmLabel: isUnblock ? 'تأیید رفع بلاک' : 'تأیید بلاک',
    tone: isUnblock ? 'warning' as const : 'danger' as const,
  }
})
const sharedStatCards = computed<ProfileStatCard[]>(() => {
  if (!isOwnProfile.value || !profileData.value) return []

  const cards: ProfileStatCard[] = []
  const membershipDate = asTrimmedString(profileData.value.created_at_jalali)
  if (membershipDate) {
    cards.push({ key: 'member-since', label: 'عضویت', value: membershipDate })
  }
  if (Number.isFinite(Number(profileData.value.trades_count))) {
    cards.push({
      key: 'trade-count',
      label: 'تعداد معاملات',
      value: Number(profileData.value.trades_count).toLocaleString('fa-IR'),
    })
  }
  return cards
})
const visitorActionCards = computed<ProfileActionCard[]>(() => {
  if (!showVisitorSections.value) return []

  const actions: ProfileActionCard[] = [
    {
      key: 'message',
      label: 'ارسال پیام',
    },
  ]

  if (showPublicBlockAction.value) {
    actions.push({
      key: 'block_toggle',
      label: publicBlockActionLabel.value,
      description: publicBlockActionDescription.value,
      disabled: publicBlockBusy.value || pendingPublicBlockAction.value !== null || publicBlockActionDisabled.value,
    })
  }

  return actions
})
const adminActionCards = computed<ProfileActionCard[]>(() => {
  if (!showAdminSections.value) return []
  return [
    {
      key: 'admin_settings',
      label: 'تنظیمات کاربر',
    },
  ]
})

function getActionIconComponent(action: ProfileActionCard) {
  if (action.key === 'message') return MessageCircle
  if (action.key === 'admin_settings') return Wrench
  if (action.key === 'block_toggle') {
    return publicBlockState.value ? ShieldCheck : ShieldBan
  }
  return Settings
}

function getActionButtonClass(action: ProfileActionCard) {
  if (action.key === 'message') return 'message-menu-btn'
  if (action.key === 'block_toggle') {
    return publicBlockState.value ? 'unblock-btn' : 'block-btn'
  }
  return 'settings-btn'
}

function decorateProfileAction(
  action: ProfileActionCard,
  tone: ProfileActionItem['tone'],
): ProfileActionItem {
  return {
    key: action.key,
    label: action.label,
    description: action.description,
    disabled: action.disabled,
    tone,
    className: getActionButtonClass(action),
    icon: getActionIconComponent(action),
  }
}

const visitorActionItems = computed<ProfileActionItem[]>(() => (
  visitorActionCards.value.map((action) => decorateProfileAction(
    action,
    action.key === 'block_toggle'
      ? (publicBlockState.value ? 'success' : 'danger')
      : action.key === 'message' ? 'info' : 'warning',
  ))
))

const adminActionItems = computed<ProfileActionItem[]>(() => (
  adminActionCards.value.map((action) => decorateProfileAction(action, 'warning'))
))

async function loadProfile() {
  const requestRevision = ++profileRequestRevision
  isLoading.value = true
  error.value = ''
  resetPublicBlockActionUi()
  if (!props.user?.id || !props.jwtToken) {
    error.value = 'اطلاعات کاربر نامعتبر است.'
    isLoading.value = false
    return
  }

  resetHistoryCounterpartyState()

  try {
    const payload = await routeRequestJson<PublicUser>(`/api/users-public/${props.user.id}`, {
      errorContext: {
        surface: 'public-profile',
        scope: 'page',
        operation: 'initial-load',
        resourceLabel: 'پروفایل',
        fallbackMessage: 'خطا در دریافت اطلاعات کاربر',
      },
    })
    if (requestRevision !== profileRequestRevision) return
    if (!payload || typeof payload !== 'object' || Array.isArray(payload) || !Number.isInteger(Number(payload.id))) {
      throw new Error('پاسخ پروفایل معتبر نیست.')
    }
    // The requested route target, rather than a potentially resolved owner id
    // in the payload, defines whether this is the viewer's own profile.
    profileData.value = normalizePublicProfile(payload, isRequestedProfileOwnedByViewer.value)
    addressDraft.value = isOwnProfile.value ? profileData.value.address || '' : ''
    if (showPublicBlockAction.value) {
      await refreshPublicBlockUiState()
    } else {
      publicBlockState.value = null
      publicBlockStatus.value = null
    }
    applyInitialOwnerWorkspace()
  } catch (e: any) {
    if (requestRevision !== profileRequestRevision) return
    error.value = e.message || 'خطا در برقراری ارتباط'
  } finally {
    if (requestRevision === profileRequestRevision) {
      isLoading.value = false
    }
  }
}

onMounted(loadProfile)

function applyInitialOwnerWorkspace() {
  if (!showOwnerSections.value || customerProfileContext.value !== null || viewerIsCustomer.value) {
    return
  }
  if (!props.initialOwnerWorkspace || appliedInitialOwnerWorkspace.value === props.initialOwnerWorkspace) {
    return
  }

  if (props.initialOwnerWorkspace === 'customers') {
    appliedInitialOwnerWorkspace.value = 'customers'
    emit('navigate', 'operations_customers')
  } else if (props.initialOwnerWorkspace === 'accountants') {
    appliedInitialOwnerWorkspace.value = 'accountants'
    emit('navigate', 'operations_accountants')
  }
}

watch(
  () => props.initialOwnerWorkspace,
  () => applyInitialOwnerWorkspace()
)

watch(
  () => profileData.value?.id,
  () => applyInitialOwnerWorkspace()
)

watch(
  () => props.viewerUserId,
  (nextViewerUserId, previousViewerUserId) => {
    if (Number(nextViewerUserId) !== Number(previousViewerUserId)) {
      void loadProfile()
    }
  },
)

watch(
  () => props.user?.id,
  (nextUserId, previousUserId) => {
    if (previousUserId == null) return
    if (Number(nextUserId) !== Number(previousUserId)) {
      void loadProfile()
    }
  },
)

function parseApiError(payload: unknown, fallback: string) {
  if (typeof payload === 'object' && payload && 'detail' in payload) {
    const detail = (payload as { detail?: unknown }).detail
    if (typeof detail === 'string' && detail.trim()) {
      return detail
    }
  }
  return fallback
}

function toDateInputValue(value: Date) {
  const year = value.getFullYear()
  const month = `${value.getMonth() + 1}`.padStart(2, '0')
  const day = `${value.getDate()}`.padStart(2, '0')
  return `${year}-${month}-${day}`
}

function formatHistoryDateLabel(value: string) {
  if (!value) return ''
  return formatIranDate(`${value}T00:00:00Z`, {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  }, 'fa-IR-u-ca-persian') || value
}

function buildHistoryQueryKey() {
  return JSON.stringify({
    from_date: historyFromDate.value || null,
    to_date: historyToDate.value || null,
    commodity_query: getNormalizedHistoryCommodityQuery() || null,
    trade_type: historyTradeType.value || null,
    settlement_type: historySettlementType.value || null,
    counterparty_user_id: historyCounterpartyUserId.value || null,
    self: isOwnProfile.value,
    target_id: profileData.value?.id ?? null,
  })
}

function buildHistoryQueryParams(format?: 'excel' | 'pdf') {
  const params = new URLSearchParams()
  if (format) {
    params.set('format', format)
  }
  if (historyFromDate.value) {
    params.set('from_date', historyFromDate.value)
  }
  if (historyToDate.value) {
    params.set('to_date', historyToDate.value)
  }
  const commodityQuery = getNormalizedHistoryCommodityQuery()
  if (commodityQuery) {
    params.set('commodity_query', commodityQuery)
  }
  if (historyTradeType.value) {
    params.set('trade_type', historyTradeType.value)
  }
  if (historySettlementType.value) {
    params.set('settlement_type', historySettlementType.value)
  }
  return params
}

function buildTradeHistoryEndpoint(isExport = false) {
  if (isOwnProfile.value && historyCounterpartyUserId.value) {
    const counterpartyPath = `/api/trades/with/${historyCounterpartyUserId.value}`
    return isExport ? `${counterpartyPath}/export` : counterpartyPath
  }

  const basePath = isOwnProfile.value
    ? '/api/trades/my'
    : `/api/trades/with/${profileData.value?.id}`
  return isExport ? `${basePath}/export` : basePath
}

function buildTradeHistoryPageEndpoint() {
  return `${buildTradeHistoryEndpoint()}/page`
}

function validateHistoryFilters() {
  if (historyFromDate.value && historyToDate.value && historyFromDate.value > historyToDate.value) {
    return 'بازه زمانی انتخاب‌شده معتبر نیست.'
  }
  return null
}

function normalizeCommodityOptions(payload: unknown): CommodityFilterOption[] {
  if (!Array.isArray(payload)) return []
  return payload
    .map((item) => {
      if (!item || typeof item !== 'object') return null
      const commodity = item as {
        id?: unknown
        name?: unknown
        aliases?: unknown
      }
      const id = Number(commodity.id)
      const name = typeof commodity.name === 'string' ? commodity.name.trim() : ''
      if (!Number.isInteger(id) || id <= 0 || !name) {
        return null
      }
      const aliases = Array.isArray(commodity.aliases)
        ? commodity.aliases
            .map((aliasItem) => {
              if (typeof aliasItem === 'string') return aliasItem.trim()
              if (aliasItem && typeof aliasItem === 'object' && 'alias' in aliasItem) {
                const aliasValue = (aliasItem as { alias?: unknown }).alias
                return typeof aliasValue === 'string' ? aliasValue.trim() : ''
              }
              return ''
            })
            .filter(Boolean)
        : []
      return {
        id,
        name,
        suggestions: Array.from(new Set([name, ...aliases])),
      } as CommodityFilterOption
    })
    .filter((item): item is CommodityFilterOption => item !== null)
}

async function loadHistoryCommodityOptions() {
  if (!isOwnProfile.value || !props.jwtToken || historyCommodityOptionsLoading.value || historyCommodityOptionsLoaded.value) {
    return
  }

  historyCommodityOptionsLoading.value = true
  try {
    const payload = await routeRequestJson<unknown>('/api/commodities/', {
      errorContext: {
        surface: 'public-profile',
        scope: 'section',
        operation: 'initial-load',
        resourceLabel: 'فهرست کالاها',
        fallbackMessage: 'خطا در دریافت فهرست کالاها',
      },
    })
    historyCommodityOptions.value = normalizeCommodityOptions(payload)
    historyCommodityOptionsLoaded.value = true
  } catch (e) {
    console.error('Failed to load commodity suggestions', e)
  } finally {
    historyCommodityOptionsLoading.value = false
  }
}

function formatCounterpartyLabel(entry: CounterpartyDirectoryEntry) {
  return entry.account_name
}

function normalizeCounterpartyDirectoryEntry(value: unknown): CounterpartyDirectoryEntry | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const candidate = value as Record<string, unknown>
  const id = Number(candidate.id)
  const accountName = asTrimmedString(candidate.account_name)
  if (!Number.isInteger(id) || id <= 0 || !accountName) return null
  return {
    id,
    account_name: accountName,
    mobile_number: asSafeMaskedMobile(candidate.mobile_number),
  }
}

async function loadHistoryCounterpartyOptions() {
  const targetProfileUserId = Number(profileData.value?.id)
  if (
    !isOwnProfile.value
    || !Number.isInteger(targetProfileUserId)
    || targetProfileUserId <= 0
    || !props.jwtToken
    || historyCounterpartyOptionsLoading.value
    || historyCounterpartyOptionsLoaded.value
  ) {
    return
  }

  historyCounterpartyOptionsLoading.value = true
  historyCounterpartyError.value = ''
  try {
    const params = new URLSearchParams({ limit: '100' })
    const payload = await routeRequestJson<unknown>(
      `/api/users-public/${targetProfileUserId}/project-users?${params.toString()}`,
      {
        errorContext: {
          surface: 'public-profile',
          scope: 'section',
          operation: 'initial-load',
          resourceLabel: 'اعضای پروژه',
          fallbackMessage: 'خطا در دریافت اعضای پروژه',
        },
      },
    )

    if (!Array.isArray(payload)) {
      throw new Error('پاسخ اعضای پروژه معتبر نیست.')
    }

    historyCounterpartyOptions.value = payload
      .map(normalizeCounterpartyDirectoryEntry)
      .filter((entry): entry is CounterpartyDirectoryEntry => entry !== null && Number(entry.id) !== targetProfileUserId)
    historyCounterpartyOptionsLoaded.value = true
  } catch (e: any) {
    historyCounterpartyError.value = e?.message || 'خطا در دریافت اعضای پروژه'
  } finally {
    historyCounterpartyOptionsLoading.value = false
  }
}

function resetHistoryCounterpartyState() {
  historyCounterpartyOptions.value = []
  historyCounterpartyOptionsLoading.value = false
  historyCounterpartyOptionsLoaded.value = false
  historyCounterpartyError.value = ''
}

function setHistoryCounterpartyValue(value: string) {
  const parsed = Number(value)
  historyCounterpartyUserId.value = Number.isInteger(parsed) && parsed > 0 ? parsed : null
}

function handleHistoryDateInput() {
  historyActivePresetMonths.value = null
}

function openHistoryCounterparty(targetUserId: number) {
  emit('navigate', 'public_profile', { id: targetUserId })
}

async function applyHistoryPreset(months: number) {
  if (!Number.isInteger(months) || months <= 0) {
    historyActivePresetMonths.value = null
    return
  }
  const end = new Date()
  const start = new Date(end)
  start.setMonth(start.getMonth() - months)
  historyActivePresetMonths.value = months
  historyFromDate.value = toDateInputValue(start)
  historyToDate.value = toDateInputValue(end)
  await loadMutualTrades(true)
}

function handleHistoryPresetChipChange(value: string) {
  void applyHistoryPreset(Number(value))
}

async function resetHistoryFilters() {
  const hadLoadedHistory = hasLoadedHistoryOnce.value
  historyActivePresetMonths.value = null
  historyFromDate.value = ''
  historyToDate.value = ''
  historyCommodityQuery.value = ''
  historyTradeType.value = ''
  historySettlementType.value = ''
  historyCounterpartyUserId.value = null
  historyError.value = ''
  historyPaginationError.value = ''
  if (hadLoadedHistory) {
    await loadMutualTrades(true)
  }
}

async function applyHistoryFilters() {
  await loadMutualTrades(true)
}

function resolveDownloadFilename(headerValue: string | null, fallback: string) {
  if (!headerValue) return fallback
  const utf8Match = headerValue.match(/filename\*=UTF-8''([^;]+)/i)
  if (utf8Match?.[1]) {
    return decodeURIComponent(utf8Match[1])
  }
  const quotedMatch = headerValue.match(/filename="?([^";]+)"?/i)
  return quotedMatch?.[1] || fallback
}

async function downloadHistoryExport(format: 'excel' | 'pdf') {
  if (!isOwnProfile.value || !profileData.value || !props.jwtToken || historyExportingFormat.value) return

  const validationError = validateHistoryFilters()
  if (validationError) {
    historyError.value = validationError
    return
  }

  historyExportingFormat.value = format
  historyError.value = ''
  try {
    const params = buildHistoryQueryParams(format)
    params.set('_download_ts', Date.now().toString())
    const endpoint = `${buildTradeHistoryEndpoint(true)}?${params.toString()}`
    const response = await apiFetch(endpoint)
    if (!response.ok) {
      const payload = await response.json().catch(() => null)
      throw new Error(parseApiError(payload, 'خطا در دریافت خروجی تاریخچه معاملات'))
    }

    const blob = await response.blob()
    const fallbackName = `trade_history.${format === 'excel' ? 'xlsx' : 'pdf'}`
    const downloadName = resolveDownloadFilename(response.headers.get('content-disposition'), fallbackName)
    const blobUrl = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = blobUrl
    anchor.download = downloadName
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(blobUrl)
  } catch (e: any) {
    historyError.value = e?.message || 'خطا در دریافت خروجی تاریخچه معاملات'
  } finally {
    historyExportingFormat.value = null
  }
}

const historyOverflowActions = computed(() => [
  {
    id: 'reset',
    label: 'حذف فیلتر',
    disabled: !hasActiveHistoryFilters.value && !historyLoadedQueryKey.value,
  },
  {
    id: 'excel',
    label: historyExportingFormat.value === 'excel' ? 'در حال دانلود...' : 'خروجی Excel',
    disabled: isHistoryLoading.value || historyExportingFormat.value !== null,
  },
  {
    id: 'pdf',
    label: historyExportingFormat.value === 'pdf' ? 'در حال دانلود...' : 'خروجی PDF',
    disabled: isHistoryLoading.value || historyExportingFormat.value !== null,
  },
])

function handleHistoryOverflow(id: string) {
  if (id === 'reset') {
    void resetHistoryFilters()
    return
  }
  if (id === 'excel') {
    void downloadHistoryExport('excel')
    return
  }
  if (id === 'pdf') {
    void downloadHistoryExport('pdf')
  }
}

function tradeHistoryIdentity(trade: ProfileTradeHistoryItem) {
  const tradeNumber = Number(trade?.trade_number)
  return Number.isInteger(tradeNumber) && tradeNumber > 0
    ? `number:${tradeNumber}`
    : `id:${String(trade?.id ?? '')}`
}

function mergeTradeHistoryRows(
  current: ProfileTradeHistoryItem[],
  incoming: ProfileTradeHistoryItem[],
) {
  const seen = new Set<string>()
  return [...current, ...incoming].filter((trade) => {
    const identity = tradeHistoryIdentity(trade)
    if (seen.has(identity)) return false
    seen.add(identity)
    return true
  })
}

async function loadMutualTrades(force = false, append = false) {
  if (!isOwnProfile.value || !profileData.value) return
  if (append && (isHistoryLoading.value || isHistoryLoadingMore.value)) return
  if (!append && !force && (isHistoryLoading.value || isHistoryLoadingMore.value)) return

  const requestRevision = append
    ? historyRequestRevision
    : ++historyRequestRevision

  const validationError = validateHistoryFilters()
  if (validationError) {
    historyError.value = validationError
    if (!append) {
      isHistoryLoading.value = false
      isHistoryLoadingMore.value = false
    }
    return
  }

  const queryKey = buildHistoryQueryKey()
  const requestEndpoint = buildTradeHistoryPageEndpoint()
  if (append && historyLoadedQueryKey.value !== queryKey) {
    await loadMutualTrades(true, false)
    return
  }
  if (append && (!historyHasMore.value || !historyNextCursor.value)) return
  if (!append && !force && historyLoadedQueryKey.value === queryKey) {
    return
  }

  if (append) {
    isHistoryLoadingMore.value = true
    historyPaginationError.value = ''
  } else {
    isHistoryLoading.value = true
    isHistoryLoadingMore.value = false
    historyError.value = ''
    historyPaginationError.value = ''
  }
  try {
    const params = buildHistoryQueryParams()
    params.set('limit', '50')
    if (append && historyNextCursor.value) {
      params.set('cursor', historyNextCursor.value)
    }
    const endpoint = `${requestEndpoint}?${params.toString()}`
    const payload = await routeRequestJson<any>(endpoint, {
      errorContext: {
        surface: 'public-profile',
        scope: 'section',
        operation: append ? 'load-more' : 'refresh',
        resourceLabel: 'تاریخچه معاملات',
        fallbackMessage: 'خطا در دریافت تاریخچه معاملات',
      },
    })
    const requestIsStale = requestRevision !== historyRequestRevision
    if (requestIsStale) return
    const items = Array.isArray(payload)
      ? payload as ProfileTradeHistoryItem[]
      : Array.isArray(payload?.items)
        ? payload.items as ProfileTradeHistoryItem[]
        : null
    if (items === null) {
      throw new Error('پاسخ تاریخچه معاملات معتبر نیست.')
    }
    mutualTrades.value = append
      ? mergeTradeHistoryRows(mutualTrades.value, items)
      : mergeTradeHistoryRows([], items)
    historyNextCursor.value = !Array.isArray(payload) && typeof payload?.next_cursor === 'string'
      ? payload.next_cursor
      : null
    historyHasMore.value = !Array.isArray(payload) && payload?.has_more === true
    historyLoadedQueryKey.value = queryKey
  } catch (e: any) {
    const requestIsStale = requestRevision !== historyRequestRevision
    if (requestIsStale) return
    console.error('Failed to load history', e)
    if (append) {
      historyPaginationError.value = e?.message === 'NetworkError' || e?.errorCode === 'NETWORK_ERROR'
        ? 'خطا در دریافت ادامه تاریخچه معاملات'
        : e?.message || 'خطا در دریافت ادامه تاریخچه معاملات'
    } else {
      historyError.value = e?.message === 'NetworkError' || e?.errorCode === 'NETWORK_ERROR'
        ? 'خطا در دریافت تاریخچه معاملات'
        : e?.message || 'خطا در دریافت تاریخچه معاملات'
    }
  } finally {
    if (append && requestRevision === historyRequestRevision) {
      isHistoryLoadingMore.value = false
    } else if (!append && requestRevision === historyRequestRevision) {
      isHistoryLoading.value = false
    }
  }
}

async function loadMoreMutualTrades() {
  await loadMutualTrades(false, true)
}

function scheduleLoadedTradeHistoryRefresh() {
  if (!isOwnProfile.value || !profileData.value || !hasLoadedHistoryOnce.value) return
  if (realtimeTradeRefreshTimer !== null) clearTimeout(realtimeTradeRefreshTimer)
  realtimeTradeRefreshTimer = setTimeout(() => {
    realtimeTradeRefreshTimer = null
    void loadMutualTrades(true, false)
  }, 80)
}

function handleRealtimeTradeCreated() {
  // The server publishes this event on recipient-private channels only. Keep
  // active filters authoritative by refetching instead of injecting a row that
  // might not belong to the selected date/commodity/counterparty projection.
  scheduleLoadedTradeHistoryRefresh()
}

function handleAppNotification(payload: unknown) {
  if (!payload || typeof payload !== 'object') return
  const notification = payload as Record<string, unknown>
  const embedded = notification.extra_payload
  const embeddedCategory = embedded && typeof embedded === 'object'
    ? (embedded as Record<string, unknown>).category
    : null
  const category = String(notification.category ?? embeddedCategory ?? '').trim().toLowerCase()
  if (category === 'trade') scheduleLoadedTradeHistoryRefresh()
}

function handleRealtimeReconnect() {
  scheduleLoadedTradeHistoryRefresh()
}

onMounted(() => {
  wsOn(WS_NOTIFICATION_EVENTS.tradeCreated, handleRealtimeTradeCreated)
  wsOn(WS_NOTIFICATION_EVENTS.appMessage, handleAppNotification)
  wsOn(WS_NOTIFICATION_EVENTS.wsReconnect, handleRealtimeReconnect)
})

onUnmounted(() => {
  if (realtimeTradeRefreshTimer !== null) clearTimeout(realtimeTradeRefreshTimer)
  wsOff(WS_NOTIFICATION_EVENTS.tradeCreated, handleRealtimeTradeCreated)
  wsOff(WS_NOTIFICATION_EVENTS.appMessage, handleAppNotification)
  wsOff(WS_NOTIFICATION_EVENTS.wsReconnect, handleRealtimeReconnect)
})

function triggerAvatarPicker() {
  if (avatarBusy.value || !isOwnProfile.value) return
  avatarInput.value?.click()
}

async function updateOwnAvatar(avatarFileId: string | null) {
  if (!props.jwtToken) {
    throw new Error('نشست کاربری معتبر نیست.')
  }

  const response = await apiFetch('/api/auth/me/avatar', {
    method: 'PUT',
    body: JSON.stringify({ avatar_file_id: avatarFileId }),
  })

  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    throw new Error(parseApiError(payload, 'ذخیره آواتار ناموفق بود.'))
  }

  if (profileData.value) {
    profileData.value.avatar_file_id = avatarFileId
  }
}

async function handleAvatarSelected(event: Event) {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (!file || !isOwnProfile.value) return

  avatarBusy.value = true
  error.value = ''
  try {
    const uploaded = await uploadAvatarImage(file, props.apiBaseUrl)
    await updateOwnAvatar(uploaded.file_id)
  } catch (e: any) {
    error.value = e?.message || 'آپلود آواتار ناموفق بود.'
  } finally {
    avatarBusy.value = false
    if (input) input.value = ''
  }
}

function startAddressEdit() {
  if (!isOwnProfile.value || !profileData.value) return
  addressDraft.value = profileData.value.address || ''
  addressError.value = ''
  addressEditing.value = true
}

function cancelAddressEdit() {
  addressDraft.value = profileData.value?.address || ''
  addressError.value = ''
  addressEditing.value = false
}

async function saveOwnAddress() {
  if (!isOwnProfile.value || !props.jwtToken || !profileData.value || addressBusy.value) return

  const normalizedAddress = addressDraft.value.trim()
  if (normalizedAddress.length < 5) {
    addressError.value = 'آدرس باید حداقل ۵ کاراکتر داشته باشد.'
    return
  }

  addressBusy.value = true
  addressError.value = ''
  try {
    const response = await apiFetch('/api/auth/me/address', {
      method: 'PUT',
      body: JSON.stringify({ address: normalizedAddress }),
    })
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      throw new Error(parseApiError(payload, 'ذخیره آدرس ناموفق بود.'))
    }

    const savedAddress = typeof (payload as { address?: unknown } | null)?.address === 'string'
      ? (payload as { address: string }).address
      : normalizedAddress
    profileData.value.address = savedAddress
    addressDraft.value = savedAddress
    addressEditing.value = false
  } catch (e: any) {
    addressError.value = e?.message || 'ذخیره آدرس ناموفق بود.'
  } finally {
    addressBusy.value = false
  }
}

async function getCurrentPublicBlockState() {
  if (!profileData.value || !props.jwtToken) {
    throw new Error('نشست کاربری معتبر نیست.')
  }

  const response = await apiFetch(`/api/blocks/check/${profileData.value.id}`)
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    throw new Error(getSafePublicBlockReadError(response.status, 'خطا در بررسی وضعیت بلاک کاربر'))
  }

  if (
    !payload
    || typeof payload !== 'object'
    || Array.isArray(payload)
    || typeof (payload as { is_blocked_by_me?: unknown }).is_blocked_by_me !== 'boolean'
  ) {
    throw new Error('پاسخ وضعیت بلاک کاربر معتبر نیست.')
  }

  return (payload as { is_blocked_by_me: boolean }).is_blocked_by_me
}

function normalizePublicBlockStatus(payload: Partial<PublicBlockStatus> | null | undefined): PublicBlockStatus {
  const canBlock = Boolean(payload?.can_block)
  const maxBlocked = Number(payload?.max_blocked ?? 0)
  const currentBlocked = Math.max(0, Number(payload?.current_blocked ?? 0))
  const remaining = canBlock ? Math.max(0, Number(payload?.remaining ?? Math.max(0, maxBlocked - currentBlocked))) : 0
  const canBlockNow = typeof payload?.can_block_now === 'boolean'
    ? payload.can_block_now
    : (canBlock && remaining > 0)

  return {
    can_block: canBlock,
    can_block_now: canBlockNow,
    max_blocked: maxBlocked,
    current_blocked: currentBlocked,
    remaining,
    reason_code: typeof payload?.reason_code === 'string' ? payload.reason_code : null,
    reason_message: typeof payload?.reason_message === 'string' ? payload.reason_message : null,
  }
}

function derivePublicBlockStatus(currentStatus: PublicBlockStatus, nextBlockedCount: number): PublicBlockStatus {
  const currentBlocked = Math.max(0, nextBlockedCount)
  const remaining = currentStatus.can_block ? Math.max(0, currentStatus.max_blocked - currentBlocked) : 0
  const canBlockNow = currentStatus.can_block && remaining > 0
  let reasonCode: string | null = null
  let reasonMessage: string | null = null

  if (!currentStatus.can_block) {
    reasonCode = 'capability_disabled'
    reasonMessage = 'قابلیت بلاک برای شما غیرفعال است.'
  } else if (!canBlockNow) {
    reasonCode = 'limit_reached'
    reasonMessage = `ظرفیت بلاک شما تکمیل است. حداکثر ${currentStatus.max_blocked} کاربر را می‌توانید بلاک کنید.`
  }

  return {
    ...currentStatus,
    current_blocked: currentBlocked,
    remaining,
    can_block_now: canBlockNow,
    reason_code: reasonCode,
    reason_message: reasonMessage,
  }
}

async function getPublicBlockStatus() {
  if (!props.jwtToken) {
    throw new Error('نشست کاربری معتبر نیست.')
  }

  const response = await apiFetch('/api/blocks/status')
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    throw new Error(getSafePublicBlockReadError(response.status, 'خطا در دریافت وضعیت بلاک کاربر'))
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('پاسخ وضعیت بلاک کاربر معتبر نیست.')
  }

  return normalizePublicBlockStatus(payload as Partial<PublicBlockStatus>)
}

async function refreshPublicBlockUiState() {
  if (!showPublicBlockAction.value) {
    publicBlockStatus.value = null
    publicBlockState.value = null
    return
  }

  const [statusPayload, blockedByMe] = await Promise.all([
    getPublicBlockStatus(),
    getCurrentPublicBlockState(),
  ])

  publicBlockStatus.value = statusPayload
  publicBlockState.value = blockedByMe
}

function resetPublicBlockActionUi() {
  pendingPublicBlockAction.value = null
  publicBlockDialogError.value = ''
  publicBlockFeedback.value = null
}

function setPublicBlockFeedback(tone: PublicBlockFeedback['tone'], message: string) {
  publicBlockFeedback.value = { tone, message }
}

function getSafePublicBlockReadError(status: number, fallback: string) {
  if (status === 403) return 'دسترسی به وضعیت بلاک این کاربر برای نقش فعلی شما مجاز نیست.'
  if (status === 404) return 'اطلاعات بلاک این کاربر دیگر در دسترس نیست.'
  return fallback
}

function getSafePublicBlockMutationError(status: number, action: PublicBlockActionKind) {
  if (status === 403) {
    return 'دسترسی شما برای تغییر وضعیت بلاک این کاربر مجاز نیست. وضعیت بلاک تغییر نکرد.'
  }
  if (status === 404) {
    return 'این کاربر دیگر در دسترس نیست. وضعیت بلاک تغییر نکرد.'
  }
  return action === 'unblock'
    ? 'رفع بلاک کاربر انجام نشد. وضعیت بلاک تغییر نکرد.'
    : 'بلاک کاربر انجام نشد. وضعیت بلاک تغییر نکرد.'
}

function isValidatedPublicBlockMutation(payload: unknown): payload is { success: true } {
  return Boolean(
    payload
    && typeof payload === 'object'
    && !Array.isArray(payload)
    && (payload as { success?: unknown }).success === true,
  )
}

function reportPublicBlockActionError(message: string) {
  publicBlockDialogError.value = message
  setPublicBlockFeedback('error', message)
}

function requestPublicProfileBlockToggle() {
  if (
    !showPublicBlockAction.value
    || !profileData.value
    || !props.jwtToken
    || publicBlockBusy.value
    || pendingPublicBlockAction.value
  ) {
    return
  }

  publicBlockDialogError.value = ''
  publicBlockFeedback.value = null

  if (publicBlockState.value === null || publicBlockStatus.value === null) {
    setPublicBlockFeedback('error', 'وضعیت بلاک هنوز آماده نیست. لطفاً چند لحظه دیگر دوباره تلاش کنید.')
    return
  }

  if (!publicBlockState.value && !publicBlockStatus.value.can_block_now) {
    setPublicBlockFeedback(
      'error',
      'امکان بلاک کاربر در حال حاضر وجود ندارد.',
    )
    return
  }

  pendingPublicBlockAction.value = {
    kind: publicBlockState.value ? 'unblock' : 'block',
    targetUserId: profileData.value.id,
  }
}

function cancelPendingPublicBlockAction() {
  if (publicBlockBusy.value) return
  pendingPublicBlockAction.value = null
  publicBlockDialogError.value = ''
}

async function confirmPublicProfileBlockAction() {
  const pendingAction = pendingPublicBlockAction.value
  if (!pendingAction || publicBlockBusy.value) return

  if (
    !showPublicBlockAction.value
    || !profileData.value
    || !props.jwtToken
    || profileData.value.id !== pendingAction.targetUserId
  ) {
    reportPublicBlockActionError('این پروفایل تغییر کرده است. وضعیت بلاک بدون تغییر باقی ماند.')
    return
  }

  publicBlockBusy.value = true
  publicBlockDialogError.value = ''
  publicBlockFeedback.value = null
  try {
    const response = await apiFetch(`/api/blocks/${pendingAction.targetUserId}`, {
      method: pendingAction.kind === 'unblock' ? 'DELETE' : 'POST',
    })
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      reportPublicBlockActionError(getSafePublicBlockMutationError(response.status, pendingAction.kind))
      return
    }
    if (!isValidatedPublicBlockMutation(payload)) {
      reportPublicBlockActionError('پاسخ معتبر از سرور دریافت نشد. وضعیت بلاک تغییر نکرد.')
      return
    }
    if (profileData.value?.id !== pendingAction.targetUserId) {
      pendingPublicBlockAction.value = null
      setPublicBlockFeedback('success', 'تغییر وضعیت ثبت شد. برای بررسی وضعیت جدید، پروفایل کاربر را دوباره باز کنید.')
      return
    }

    const isNowBlocked = pendingAction.kind === 'block'
    publicBlockState.value = isNowBlocked
    if (publicBlockStatus.value) {
      const nextBlockedCount = publicBlockStatus.value.current_blocked + (isNowBlocked ? 1 : -1)
      publicBlockStatus.value = derivePublicBlockStatus(publicBlockStatus.value, nextBlockedCount)
    }
    pendingPublicBlockAction.value = null
    setPublicBlockFeedback(
      'success',
      isNowBlocked ? 'کاربر با موفقیت بلاک شد.' : 'رفع بلاک کاربر انجام شد.',
    )
  } catch {
    reportPublicBlockActionError('ارتباط با سرور برای تغییر وضعیت بلاک برقرار نشد. وضعیت بلاک تغییر نکرد.')
  } finally {
    publicBlockBusy.value = false
  }
}

function handleActionClick(action: { key: string }) {
  if (!profileData.value) return

  if (action.key === 'message') {
    emit('navigate', 'chat', { userId: profileData.value.id, userName: profileData.value.account_name })
  } else if (action.key === 'block_toggle') {
    requestPublicProfileBlockToggle()
  } else if (action.key === 'admin_settings') {
    // Admin user settings live on their own route; embedding a second profile
    // surface here would stack a third modal and duplicate the account screen.
    emit('navigate', 'settings', { userId: profileData.value.id })
  }
}
</script>

<template>
  <div class="public-profile public-profile-typography">
    <input ref="avatarInput" type="file" accept="image/*" class="hidden-avatar-input" @change="handleAvatarSelected" />
    <ProfileIdentityHeader
      :display-name="profileData ? profileDisplayName : ''"
      :avatar-url="profileAvatarUrl"
      :avatar-initial="getAvatarInitial(profileDisplayName)"
      :editable="showOwnerSections"
      :avatar-busy="avatarBusy"
      :show-presence="showOwnerSections"
      :presence-status="profilePresenceStatus"
      :online="profileIsOnline"
      :hide-back-button="hideBackButton"
      :loading="isLoading && !profileData"
      @back="$emit('navigate', 'home')"
      @pick-avatar="triggerAvatarPicker"
    >
      <template #title>
        <CustomerNameWithBadge
          v-if="customerProfileContext"
          :name="profileDisplayName"
        />
        <template v-else>{{ profileDisplayName }}</template>
      </template>
    </ProfileIdentityHeader>

    <div v-if="isLoading" class="loading-state-skeleton">
      <AppSkeleton variant="card" />
      <div class="loading-state-skeleton__rows">
        <AppSkeleton variant="rect" height="80px" />
        <AppSkeleton variant="rect" height="80px" />
      </div>
    </div>

    <AppErrorState v-else-if="error" title="دریافت پروفایل انجام نشد" :message="error" class="error-state">
      <template #actions>
        <AppButton class="retry-btn" type="button" variant="secondary" :disabled="isLoading" @click="loadProfile">
          تلاش دوباره
        </AppButton>
      </template>
    </AppErrorState>

    <div v-else-if="profileData" class="profile-content" :class="{ 'profile-content--own': showOwnerSections }">
      <ProfileSummary
        :stats="sharedStatCards"
        :customer-context="showOwnerSections ? customerProfileContext : null"
        :customer-tier-label="customerTierLabelText"
      >
        <template #customer-name>
          <CustomerNameWithBadge
            v-if="customerProfileContext"
            :name="customerProfileContext.managementName"
            compact
          />
        </template>

        <ProfileContactSection
          v-model:address-draft="addressDraft"
          :mobile-number="profileMobileNumber"
          :address="profileData.address"
          :is-own-profile="isOwnProfile"
          :address-editing="addressEditing"
          :address-busy="addressBusy"
          :address-error="addressError"
          @start-address-edit="startAddressEdit"
          @cancel-address-edit="cancelAddressEdit"
          @save-address="saveOwnAddress"
        />
      </ProfileSummary>

      <ProfileRelationshipSection
        v-if="showOwnerSections && accountantRelations.length > 0"
        section-class="accountant-relations-section"
        title="لیست حسابداران"
      >
        <div class="public-accountant-list">
          <AppListItem
            v-for="relation in accountantRelations"
            :key="`${relation.accountant_user_id || 'relation'}-${relation.relation_display_name}`"
            class="public-accountant-card"
            :title="relation.relation_display_name"
            :description="relation.duty_description || undefined"
            :meta="relation.accountant_account_name ? `@${relation.accountant_account_name}` : undefined"
          />
        </div>
      </ProfileRelationshipSection>

      <ProfileActions
        v-if="showVisitorSections"
        section-class="visitor-profile-section"
        title="اقدام‌های عمومی"
        :actions="visitorActionItems"
        @select="handleActionClick"
      >
        <p
          v-if="publicBlockFeedback"
          class="public-block-feedback"
          :class="`public-block-feedback--${publicBlockFeedback.tone}`"
          :role="publicBlockFeedback.tone === 'error' ? 'alert' : 'status'"
          data-test="public-block-feedback"
        >
          {{ publicBlockFeedback.message }}
        </p>
      </ProfileActions>

      <ProfileAdminControls v-if="showAdminSections && adminActionItems.length > 0">
        <ProfileActions
          title="مدیریت کاربر"
          :actions="adminActionItems"
          @select="handleActionClick"
        />
      </ProfileAdminControls>

      <ProfileTradeHistoryPanel
        v-if="showOwnerSections"
        v-model:from-date="historyFromDate"
        v-model:to-date="historyToDate"
        v-model:commodity-query="historyCommodityQuery"
        v-model:trade-type="historyTradeType"
        v-model:settlement-type="historySettlementType"
        v-model:counterparty-value="historyCounterpartySelectValue"
        :title="tradeHistoryTitle"
        :trades="mutualTrades"
        :empty-text="tradeHistoryEmptyText"
        :loading="isHistoryLoading"
        :loading-more="isHistoryLoadingMore"
        :has-more="historyHasMore"
        :has-loaded-once="hasLoadedHistoryOnce"
        :error="historyError"
        :pagination-error="historyPaginationError"
        :perspective-user-id="tradeHistoryPerspectiveUserId"
        :profile-user-id="profileData.id"
        :should-hide-customer-trade-relationship-details="shouldHideCustomerTradeRelationshipDetails"
        :customer-context-fallback="targetCustomerHistoryContext"
        :preset-options="historyPresetChipOptions"
        :preset-value="historyPresetChipValue"
        :from-date-label="historyFromDateLabel"
        :to-date-label="historyToDateLabel"
        :show-counterparty-filter="historyShouldShowCounterpartyFilter"
        :commodity-options="historyCommodityAppSelectOptions"
        :commodity-options-loading="historyCommodityOptionsLoading"
        :trade-type-options="historyTradeTypeOptions"
        :settlement-type-options="historySettlementTypeOptions"
        :counterparty-options="historyCounterpartyAppSelectOptions"
        :counterparty-options-loading="historyCounterpartyOptionsLoading"
        :counterparty-error="historyCounterpartyError"
        :overflow-actions="historyOverflowActions"
        @apply-filters="applyHistoryFilters"
        @reset-filters="resetHistoryFilters"
        @preset-change="handleHistoryPresetChipChange"
        @overflow="handleHistoryOverflow"
        @load-more="loadMoreMutualTrades"
        @retry-load-more="loadMoreMutualTrades"
        @open-counterparty="openHistoryCounterparty"
        @load-commodity-options="loadHistoryCommodityOptions"
        @load-counterparty-options="loadHistoryCounterpartyOptions"
      />
    </div>

    <AppConfirmDialog
      :open="Boolean(pendingPublicBlockConfirmation)"
      :title="pendingPublicBlockConfirmation?.title || 'تأیید عملیات'"
      :message="pendingPublicBlockConfirmation?.message"
      :confirm-label="pendingPublicBlockConfirmation?.confirmLabel || 'تأیید'"
      cancel-label="انصراف"
      :tone="pendingPublicBlockConfirmation?.tone || 'warning'"
      :busy="publicBlockBusy"
      :error="publicBlockDialogError || undefined"
      :confirm-disabled="!pendingPublicBlockConfirmation"
      @cancel="cancelPendingPublicBlockAction"
      @confirm="confirmPublicProfileBlockAction"
    />
  </div>
</template>

<style scoped>
.public-profile-typography {
  font-family: Vazirmatn, Tahoma, Arial, sans-serif;
  font-synthesis: none;
}

.hidden-avatar-input {
  display: none;
}

.error-state {
  padding: 2rem 1rem;
  text-align: center;
  color: var(--md-sys-color-on-surface-variant);
}

.loading-state-skeleton {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  padding: 0.25rem 0;
}

.loading-state-skeleton__rows {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.75rem;
}

.profile-content {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 0.75rem;
  width: 100%;
  min-width: 0;
  /* App.vue owns navigation bar and rail bottom clearance. */
  padding: 0.25rem 0 1.5rem;
}

.profile-content--own {
  padding-top: 0;
}

.profile-content .profile-section,
.profile-content--own .profile-section {
  width: 100%;
  min-width: 0;
}

.public-accountant-list {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.public-accountant-card {
  width: 100%;
  border-radius: 0;
  border-block-end: 1px solid var(--md-sys-color-outline-variant);
  background: transparent;
}

.public-accountant-card:last-child {
  border-block-end: none;
}

.public-block-feedback {
  margin: 0.9rem 0 0;
  padding: 0.7rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
  font-weight: 700;
  line-height: 1.7;
  text-align: start;
}

.public-block-feedback--success {
  border: 1px solid var(--md-ext-color-success);
  background: var(--md-ext-color-success-container);
  color: var(--md-ext-color-on-success-container);
}

.public-block-feedback--error {
  border: 1px solid var(--md-sys-color-error);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
}

.retry-btn {
  min-height: var(--ds-touch-target, 48px);
}

:deep(.profile-action-card) {
  width: 100%;
}

:deep(.profile-action-card__icon) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 2rem;
  height: 2rem;
  border-radius: var(--md-sys-shape-corner-small);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.95rem;
  line-height: 1;
  flex: 0 0 auto;
}

:deep(.message-menu-btn .profile-action-card__icon) {
  background: var(--md-ext-color-info-container);
  color: var(--md-ext-color-on-info-container);
}

:deep(.settings-btn .profile-action-card__icon) {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

:deep(.block-btn .profile-action-card__icon) {
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
}

:deep(.unblock-btn .profile-action-card__icon) {
  background: var(--md-ext-color-success-container);
  color: var(--md-ext-color-on-success-container);
}

@media (prefers-reduced-motion: reduce) {
  .public-accountant-card {
    transition: none;
  }
}
</style>
