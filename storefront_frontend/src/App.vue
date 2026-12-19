<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { BarChart3, Info, MessageSquare, ReceiptText } from 'lucide-vue-next'
import BrandMark from './components/BrandMark.vue'
import StorefrontStatusScreen from './components/StorefrontStatusScreen.vue'
import OtpLoginView from './components/OtpLoginView.vue'
import PricesBoardView from './components/PricesBoardView.vue'
import OrderSheetModal from './components/OrderSheetModal.vue'
import OrdersHistoryView from './components/OrdersHistoryView.vue'
import ChatReceiptView from './components/ChatReceiptView.vue'
import ContactInfoView from './components/ContactInfoView.vue'
import StorefrontPwaInstallCard from './components/StorefrontPwaInstallCard.vue'
import StorefrontEntryNoticeModal from './components/StorefrontEntryNoticeModal.vue'
import { applyStorefrontTheme } from './utils/theme'
import { useStorefrontPwaInstall } from './utils/pwaInstall'
import {
  bootstrapToPublicInfo,
  clearSessionTokens,
  configureStorefrontApi,
  getAccessToken,
  getChatMessages,
  getMe,
  getOrders,
  getPrices,
  getPublicBootstrap,
  hasSession,
  logout as apiLogout,
  readInjectedBootstrap,
  refreshAccessToken,
  StorefrontApiError,
  type AuthTokenResponse,
  type OrderSide,
  type PriceBoardItem,
  type PriceBoardResponse,
  type PriceBoardSettlementRow,
  type SettlementType,
  type StorefrontChatMessage,
  type StorefrontCustomer,
  type StorefrontOrder,
  type StorefrontPublicInfo,
} from './services/storefrontApi'
import {
  clearStoredSession,
  readStoredSession,
  writeStoredSession,
} from './services/storefrontSession'
import {
  StorefrontWsClient,
  type StorefrontWsEvent,
  type StorefrontWsState,
} from './services/storefrontWs'

type BootstrapState = 'loading' | 'ready' | 'apex' | 'not_found' | 'suspended' | 'error'
type TabKey = 'prices' | 'orders' | 'chat' | 'contact'
type StatusKind = 'apex' | 'not_found' | 'suspended' | 'error'

const PAGE_SIZE = 50
const FALLBACK_POLL_MS = 60_000
const CHAT_POLL_INTERVAL_MS = 4_000

const injectedBootstrap = readInjectedBootstrap()
let usedInitialInjectedBootstrap = Boolean(injectedBootstrap)
const bootstrapState = ref<BootstrapState>(injectedBootstrap ? 'ready' : 'loading')
const bootError = ref('')
const storefront = ref<StorefrontPublicInfo | null>(
  injectedBootstrap ? bootstrapToPublicInfo(injectedBootstrap) : null,
)
if (injectedBootstrap) {
  applyStorefrontTheme(injectedBootstrap.storefront)
}

const customer = ref<StorefrontCustomer | null>(null)
const sessionChecked = ref(Boolean(injectedBootstrap) && !hasSession())
const sessionNotice = ref('')
const prices = ref<PriceBoardResponse | null>(null)
const orders = ref<StorefrontOrder[]>([])
const ordersStatus = ref('')
const ordersHasMore = ref(false)
const messages = ref<StorefrontChatMessage[]>([])
const messagesHasMore = ref(false)
const chatLoaded = ref(false)
const relatedOrderId = ref<number | null>(null)
const unreadChat = ref(false)
const activeTab = ref<TabKey>('prices')
const loading = reactive({ prices: false, orders: false, chat: false, older: false })
const errors = reactive({ prices: '', orders: '', chat: '' })
const sheetOpen = ref(false)
const sheetCommodityId = ref<number | null>(null)
const sheetFallbackItem = ref<PriceBoardItem | null>(null)
const sheetSide = ref<OrderSide>('buy')
const sheetSettlementType = ref<SettlementType>('cash')
const sheetSettlementLabel = ref('نقد')
const acceptedNoticeHash = ref<string | null>(null)
const logoutDialog = ref(false)
const wsState = ref<StorefrontWsState>('idle')
const sheetRef = ref<InstanceType<typeof OrderSheetModal> | null>(null)
const { refreshPromptEligibility } = useStorefrontPwaInstall()

let wsClient: StorefrontWsClient | null = null
let fallbackPollTimer: ReturnType<typeof setInterval> | null = null
let pricesInFlight: Promise<void> | null = null
let chatPollTimer: ReturnType<typeof setInterval> | null = null
let chatPollController: AbortController | null = null
let chatPollInFlight = false
let hasConnectedWsOnce = false

configureStorefrontApi({
  readTokens: readStoredSession,
  writeTokens: writeStoredSession,
  clearTokens: clearStoredSession,
  onSessionExpired: handleSessionExpired,
  onStorefrontUnavailable: handleStorefrontUnavailable,
})

const brandName = computed(() => storefront.value?.brand_name ?? 'تالاهاب')
const isTradingOpen = computed(
  () => prices.value?.is_trading_open ?? Boolean(storefront.value?.is_trading_open),
)
const sheetItem = computed<PriceBoardItem | null>(() => {
  if (sheetCommodityId.value === null) return null
  return (
    prices.value?.items.find((entry) => entry.commodity_id === sheetCommodityId.value) ??
    sheetFallbackItem.value
  )
})
const orderPublicIds = computed<Record<number, string>>(() => {
  const map: Record<number, string> = {}
  for (const order of orders.value) {
    map[order.id] = order.order_public_id
  }
  return map
})
const statusKind = computed<StatusKind>(() => {
  if (bootstrapState.value === 'apex') return 'apex'
  if (bootstrapState.value === 'not_found') return 'not_found'
  if (bootstrapState.value === 'suspended') return 'suspended'
  return 'error'
})
const baseDomain = computed(() => {
  if (typeof window === 'undefined') return ''
  return window.location.hostname.replace(/^www\./, '')
})
const relatedOrder = computed<StorefrontOrder | null>(() => {
  if (relatedOrderId.value === null) return null
  return orders.value.find((order) => order.id === relatedOrderId.value) ?? null
})
const activeEntryNotice = computed(
  () => prices.value?.entry_notice ?? customer.value?.entry_notice ?? storefront.value?.entry_notice ?? null,
)
const entryNoticeAccepted = computed(
  () =>
    Boolean(
      activeEntryNotice.value &&
        acceptedNoticeHash.value === activeEntryNotice.value.notice_version_hash,
    ),
)
const blockingEntryNoticeOpen = computed(
  () => Boolean(customer.value && activeEntryNotice.value && !entryNoticeAccepted.value),
)
const entryNoticeGateClosed = computed(
  () =>
    Boolean(customer.value) &&
    (blockingEntryNoticeOpen.value || (!activeEntryNotice.value && loading.prices)),
)

function looksLikeApexHost(): boolean {
  if (typeof window === 'undefined') return false
  const labels = window.location.hostname.split('.').filter(Boolean)
  if (labels.length <= 2) return true
  return labels.length === 3 && labels[0] === 'www'
}

function describeError(error: unknown): string {
  if (error instanceof StorefrontApiError) return error.detail
  return 'ارتباط با سرور برقرار نشد؛ لطفاً دوباره تلاش کنید.'
}

function stopChatPolling(): void {
  if (chatPollTimer !== null) {
    clearInterval(chatPollTimer)
    chatPollTimer = null
  }
  if (chatPollController) {
    chatPollController.abort()
    chatPollController = null
  }
  chatPollInFlight = false
}

async function pollChatSilently(): Promise<void> {
  if (
    !customer.value ||
    bootstrapState.value !== 'ready' ||
    activeTab.value !== 'chat' ||
    document.visibilityState !== 'visible' ||
    chatPollInFlight ||
    loading.chat ||
    loading.older
  ) {
    return
  }
  chatPollInFlight = true
  const controller = new AbortController()
  chatPollController = controller
  try {
    await loadChat({ reset: true, silent: true }, controller.signal)
  } finally {
    if (chatPollController === controller) chatPollController = null
    chatPollInFlight = false
  }
}

function syncChatPolling(): void {
  const shouldPoll =
    Boolean(customer.value) &&
    bootstrapState.value === 'ready' &&
    activeTab.value === 'chat' &&
    document.visibilityState === 'visible'
  if (!shouldPoll) {
    stopChatPolling()
    return
  }
  if (chatPollTimer === null) {
    chatPollTimer = setInterval(() => {
      void pollChatSilently()
    }, CHAT_POLL_INTERVAL_MS)
  }
}

function handleStorefrontUnavailable(): void {
  bootstrapState.value = 'suspended'
  hasConnectedWsOnce = false
  stopChatPolling()
  disconnectRealtime()
}

function handleSessionExpired(reason?: string): void {
  sessionNotice.value = reason || 'نشست شما منقضی شده است؛ لطفاً دوباره وارد شوید.'
  customer.value = null
  acceptedNoticeHash.value = null
  sessionChecked.value = true
  unreadChat.value = false
  chatLoaded.value = false
  relatedOrderId.value = null
  orders.value = []
  messages.value = []
  prices.value = null
  hasConnectedWsOnce = false
  stopChatPolling()
  disconnectRealtime()
}

function syncStorefrontTradingOpen(tradingOpen: boolean): void {
  if (storefront.value && storefront.value.is_trading_open !== tradingOpen) {
    storefront.value = { ...storefront.value, is_trading_open: tradingOpen }
  }
}

function loadPrices(signal?: AbortSignal): Promise<void> {
  if (signal === undefined && pricesInFlight !== null) {
    return pricesInFlight
  }
  const task = (async (): Promise<void> => {
    loading.prices = true
    errors.prices = ''
    try {
      const board = await getPrices(signal)
      if (signal?.aborted) return
      prices.value = board
      syncStorefrontTradingOpen(board.is_trading_open)
    } catch (error) {
      if (!signal?.aborted) errors.prices = describeError(error)
    } finally {
      if (!signal?.aborted) loading.prices = false
    }
  })()
  if (signal !== undefined) return task
  pricesInFlight = task
  return task.finally(() => {
    if (pricesInFlight === task) pricesInFlight = null
  })
}

async function loadOrders(reset = true, signal?: AbortSignal): Promise<void> {
  loading.orders = true
  errors.orders = ''
  try {
    const offset = reset ? 0 : orders.value.length
    const page = await getOrders(
      { status: ordersStatus.value || undefined, limit: PAGE_SIZE, offset },
      signal,
    )
    if (signal?.aborted) return
    if (reset) {
      orders.value = page
    } else {
      const seen = new Set(orders.value.map((order) => order.id))
      orders.value = [...orders.value, ...page.filter((order) => !seen.has(order.id))]
    }
    ordersHasMore.value = page.length === PAGE_SIZE
  } catch (error) {
    if (!signal?.aborted) errors.orders = describeError(error)
  } finally {
    if (!signal?.aborted) loading.orders = false
  }
}

function sortMessages(list: StorefrontChatMessage[]): StorefrontChatMessage[] {
  return [...list].sort((a, b) => (a.id ?? 0) - (b.id ?? 0))
}

async function loadChat(
  options: { beforeId?: number | null; reset?: boolean; silent?: boolean } = {},
  signal?: AbortSignal,
): Promise<void> {
  const reset = options.reset ?? true
  const silent = Boolean(options.silent)
  if (!silent) {
    if (reset) {
      loading.chat = true
    } else {
      loading.older = true
    }
    errors.chat = ''
  }
  try {
    const page = await getChatMessages(
      { beforeId: options.beforeId ?? null, limit: PAGE_SIZE },
      signal,
    )
    if (signal?.aborted) return
    if (reset) {
      const merged = new Map<number, StorefrontChatMessage>()
      for (const existing of messages.value) {
        if (typeof existing.id === 'number') {
          merged.set(existing.id, existing)
        }
      }
      for (const message of page) {
        if (typeof message.id === 'number') {
          merged.set(message.id, message)
        }
      }
      messages.value = sortMessages([...merged.values()])
      chatLoaded.value = true
    } else {
      const seen = new Set(messages.value.map((message) => message.id))
      messages.value = sortMessages([
        ...page.filter((message) => !seen.has(message.id)),
        ...messages.value,
      ])
    }
    if (!silent) {
      messagesHasMore.value = page.length === PAGE_SIZE
    }
  } catch (error) {
    if (!silent && !signal?.aborted) errors.chat = describeError(error)
  } finally {
    if (!silent) {
      loading.chat = false
      loading.older = false
    }
  }
}

async function refreshAll(): Promise<void> {
  await Promise.allSettled([loadPrices(), loadOrders(true)])
}

async function reloadStorefront(): Promise<void> {
  try {
    const info = await getPublicBootstrap()
    storefront.value = info
    applyStorefrontTheme(info)
  } catch {
    // A transient failure keeps the last known branding on screen.
  }
}

async function restoreSession(): Promise<void> {
  if (!hasSession()) {
    sessionChecked.value = true
    return
  }
  const companionController = new AbortController()
  const companionRefresh = Promise.allSettled([
    loadPrices(companionController.signal),
    loadOrders(true, companionController.signal),
  ])
  try {
    customer.value = await getMe()
    sessionChecked.value = true
    connectRealtime()
    syncChatPolling()
    await companionRefresh
  } catch (error) {
    companionController.abort()
    loading.prices = false
    loading.orders = false
    errors.prices = ''
    errors.orders = ''
    prices.value = null
    orders.value = []
    if (
      error instanceof StorefrontApiError &&
      (error.status === 401 || error.status === 403)
    ) {
      if (error.status === 403 || error.code === 'customer_inactive') {
        sessionNotice.value = error.detail
      }
      clearSessionTokens()
    }
    customer.value = null
    acceptedNoticeHash.value = null
    sessionChecked.value = true
  }
}

async function boot(): Promise<void> {
  if (usedInitialInjectedBootstrap) {
    usedInitialInjectedBootstrap = false
    bootError.value = ''
    bootstrapState.value = 'ready'
    await restoreSession()
    return
  }
  if (bootstrapState.value !== 'ready') {
    bootstrapState.value = 'loading'
  }
  bootError.value = ''
  try {
    const info = await getPublicBootstrap()
    storefront.value = info
    applyStorefrontTheme(info)
    bootstrapState.value = 'ready'
    await restoreSession()
  } catch (error) {
    if (error instanceof StorefrontApiError) {
      if (error.status === 404) {
        bootstrapState.value = looksLikeApexHost() ? 'apex' : 'not_found'
        return
      }
      if (error.status === 503) {
        bootstrapState.value = 'suspended'
        return
      }
      bootError.value = error.detail
    } else {
      bootError.value = 'ارتباط با سرور برقرار نشد؛ لطفاً دوباره تلاش کنید.'
    }
    if (bootstrapState.value !== 'ready') {
      bootstrapState.value = 'error'
    } else {
      await restoreSession()
    }
  }
}

async function handleAuthenticated(auth: AuthTokenResponse): Promise<void> {
  acceptedNoticeHash.value = null
  customer.value = auth.customer
  sessionChecked.value = true
  sessionNotice.value = ''
  await refreshAll()
  connectRealtime()
  syncChatPolling()
}
function disconnectRealtime(): void {
  if (wsClient) {
    wsClient.disconnect()
    wsClient = null
  }
  wsState.value = 'closed'
}

function connectRealtime(): void {
  disconnectRealtime()
  if (typeof WebSocket === 'undefined') return
  wsClient = new StorefrontWsClient({
    getToken: () => getAccessToken(),
    refreshToken: () => refreshAccessToken(),
    hasSession: () => hasSession(),
    onEvent: handleWsEvent,
    onAuthFailure: () => handleSessionExpired(),
    onStorefrontUnavailable: handleStorefrontUnavailable,
    onStateChange: (state) => {
      wsState.value = state
      if (state === 'open') {
        if (hasConnectedWsOnce) {
          void loadPrices()
          void loadOrders(true)
          if (activeTab.value === 'chat') {
            void pollChatSilently()
          }
        }
        hasConnectedWsOnce = true
      }
    },
  })
  wsClient.connect()
}

function isStorefrontOrder(value: unknown): value is StorefrontOrder {
  if (typeof value !== 'object' || value === null) return false
  const record = value as Record<string, unknown>
  return (
    typeof record.id === 'number' &&
    typeof record.order_public_id === 'string' &&
    typeof record.side === 'string' &&
    typeof record.status === 'string' &&
    typeof record.commodity_name_snapshot === 'string' &&
    typeof record.quantity === 'number' &&
    typeof record.total_amount_toman === 'number'
  )
}

function matchesCurrentFilter(order: StorefrontOrder): boolean {
  return ordersStatus.value === '' || order.status === ordersStatus.value
}

function upsertOrder(order: StorefrontOrder): void {
  const index = orders.value.findIndex((entry) => entry.id === order.id)
  if (index >= 0) {
    if (!matchesCurrentFilter(order)) {
      orders.value = orders.value.filter((entry) => entry.id !== order.id)
      return
    }
    const next = [...orders.value]
    next[index] = order
    orders.value = next
    return
  }
  if (matchesCurrentFilter(order)) {
    orders.value = [order, ...orders.value]
  }
}

function applyPartialOrderExpired(
  orderId: number | null,
  orderPublicId: string | null,
  decidedAt: string | null,
): void {
  const index = orders.value.findIndex(
    (entry) =>
      (orderId !== null && entry.id === orderId) ||
      (Boolean(orderPublicId) && entry.order_public_id === orderPublicId),
  )
  if (index < 0) return
  const updated: StorefrontOrder = {
    ...orders.value[index],
    status: 'expired',
    decided_at: decidedAt ?? orders.value[index].decided_at,
  }
  if (!matchesCurrentFilter(updated)) {
    orders.value = orders.value.filter((_, idx) => idx !== index)
    return
  }
  const next = [...orders.value]
  next[index] = updated
  orders.value = next
}

function appendChatMessage(message: StorefrontChatMessage): void {
  if (typeof message.id !== 'number') return
  if (messages.value.some((entry) => entry.id === message.id)) return
  messages.value = sortMessages([...messages.value, message])
  if (activeTab.value !== 'chat' && message.sender_role === 'broker') {
    unreadChat.value = true
  }
}

function handleWsEvent(event: StorefrontWsEvent): void {
  switch (event.event) {
    case 'broker_storefront:board_updated':
      void loadPrices()
      break
    case 'broker_storefront:trading_status_changed':
    case 'broker_storefront:storefront_updated':
      void reloadStorefront()
      void loadPrices()
      break
    case 'broker_storefront:order_created':
    case 'broker_storefront:order_updated':
      if (isStorefrontOrder(event.data)) {
        upsertOrder(event.data)
        sheetRef.value?.applyOrderUpdate(event.data)
      }
      break
    case 'broker_storefront:order_expired':
      if (isStorefrontOrder(event.data)) {
        upsertOrder(event.data)
        sheetRef.value?.applyOrderUpdate(event.data)
      } else if (typeof event.data === 'object' && event.data !== null) {
        const raw = event.data as Record<string, unknown>
        const orderId =
          typeof raw.order_id === 'number'
            ? raw.order_id
            : typeof raw.id === 'number'
              ? raw.id
              : null
        const orderPublicId =
          typeof raw.order_public_id === 'string' ? raw.order_public_id : null
        const decidedAt = typeof raw.decided_at === 'string' ? raw.decided_at : null
        if (orderId !== null || orderPublicId !== null) {
          applyPartialOrderExpired(orderId, orderPublicId, decidedAt)
          sheetRef.value?.applyOrderExpired(orderId, orderPublicId, decidedAt)
        }
      }
      break
    case 'broker_storefront:chat_message':
      if (typeof event.data === 'object' && event.data !== null) {
        appendChatMessage(event.data as StorefrontChatMessage)
      }
      break
    default:
      break
  }
}

function openSheet(
  item: PriceBoardItem,
  row: PriceBoardSettlementRow,
  side: OrderSide,
): void {
  sheetCommodityId.value = item.commodity_id
  sheetFallbackItem.value = item
  sheetSide.value = side
  sheetSettlementType.value = row.settlement_type
  sheetSettlementLabel.value = row.title || 'نقد'
  sheetOpen.value = true
}

function confirmEntryNotice(): void {
  if (activeEntryNotice.value) {
    acceptedNoticeHash.value = activeEntryNotice.value.notice_version_hash
  }
}

function closeSheet(): void {
  sheetOpen.value = false
}

function applyBoard(board: PriceBoardResponse): void {
  prices.value = board
  syncStorefrontTradingOpen(board.is_trading_open)
}

async function handleOrderSubmitted(order: StorefrontOrder): Promise<void> {
  upsertOrder(order)
  sheetOpen.value = true
  await loadOrders(true)
}

function openChatForOrder(orderId: number): void {
  relatedOrderId.value = orderId
  changeTab('chat')
}

function handleChatSent(message: StorefrontChatMessage): void {
  appendChatMessage(message)
  relatedOrderId.value = null
}

function loadOlderChat(): void {
  const first = messages.value.find((message) => typeof message.id === 'number')
  if (!first || typeof first.id !== 'number') return
  void loadChat({ beforeId: first.id, reset: false })
}

function changeTab(tab: TabKey): void {
  const wasUnread = unreadChat.value
  activeTab.value = tab
  if (tab === 'chat') {
    unreadChat.value = false
    if ((!chatLoaded.value || wasUnread) && !loading.chat) {
      void loadChat({ reset: true })
    }
  }
  syncChatPolling()
  if (tab === 'prices' && prices.value === null) void loadPrices()
  if (tab === 'orders' && orders.value.length === 0 && !loading.orders) {
    void loadOrders(true)
  }
}

function viewOrdersFromSheet(): void {
  closeSheet()
  changeTab('orders')
}

function changeOrdersFilter(status: string): void {
  ordersStatus.value = status
  void loadOrders(true)
}

function requestLogout(): void {
  logoutDialog.value = true
}

async function confirmLogout(): Promise<void> {
  logoutDialog.value = false
  await apiLogout()
  customer.value = null
  acceptedNoticeHash.value = null
  sessionChecked.value = true
  sessionNotice.value = ''
  unreadChat.value = false
  chatLoaded.value = false
  relatedOrderId.value = null
  orders.value = []
  messages.value = []
  prices.value = null
  activeTab.value = 'prices'
  hasConnectedWsOnce = false
  stopChatPolling()
  disconnectRealtime()
}

function handleVisibilityChange(): void {
  if (document.visibilityState === 'visible') {
    refreshPromptEligibility()
    if (customer.value && bootstrapState.value === 'ready') {
      void loadPrices()
      if (activeTab.value === 'chat') {
        void pollChatSilently()
      }
      if (wsState.value === 'closed') {
        connectRealtime()
      }
    }
  }
  syncChatPolling()
}

onMounted(() => {
  document.addEventListener('visibilitychange', handleVisibilityChange)
  fallbackPollTimer = setInterval(() => {
    if (customer.value && bootstrapState.value === 'ready' && wsState.value !== 'open') {
      void loadPrices()
    }
  }, FALLBACK_POLL_MS)
  void boot()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  if (fallbackPollTimer !== null) {
    clearInterval(fallbackPollTimer)
    fallbackPollTimer = null
  }
  stopChatPolling()
  disconnectRealtime()
})
</script>

<template>
  <div v-if="bootstrapState === 'loading'" class="sf-status-screen" dir="rtl" lang="fa">
    <div class="sf-loading">
      <span class="sf-spinner" aria-hidden="true"></span>
      در حال آماده‌سازی…
    </div>
  </div>
  <StorefrontStatusScreen
    v-else-if="bootstrapState !== 'ready'"
    :kind="statusKind"
    :brand-name="storefront?.brand_name ?? null"
    :base-domain="baseDomain"
    :message="bootError"
    @retry="boot"
  />
  <div v-else class="sf-app">
    <header class="sf-topbar">
      <div class="sf-shell sf-topbar__inner">
        <div class="sf-brand">
          <BrandMark
            :brand-name="brandName"
            :logo-url="storefront?.icon_192_url || storefront?.logo_url || null"
          />
          <div style="min-width: 0">
            <div class="sf-brand__name">{{ brandName }}</div>
            <div v-if="storefront" class="sf-brand__sub">{{ storefront.subdomain }}</div>
          </div>
        </div>
        <div style="margin-inline-start: auto; display: flex; align-items: center; gap: 8px">
          <span
            v-if="customer"
            class="sf-ws-dot"
            :class="`sf-ws-dot--${wsState === 'open' ? 'open' : wsState === 'connecting' ? 'connecting' : 'closed'}`"
            :title="wsState === 'open' ? 'اتصال زنده برقرار است' : 'در حال اتصال مجدد'"
            aria-hidden="true"
          ></span>
          <span
            v-if="customer"
            class="sf-pill"
            :class="isTradingOpen ? 'sf-pill--open' : 'sf-pill--closed'"
          >
            {{ isTradingOpen ? 'میز معاملات باز است' : 'معاملات بسته است' }}
          </span>
        </div>
      </div>
    </header>

    <main class="sf-shell" style="padding-top: 16px; flex: 1; width: 100%">
      <div v-if="!sessionChecked" class="sf-loading">
        <span class="sf-spinner" aria-hidden="true"></span>
        در حال برقراری نشست…
      </div>
      <template v-else-if="!customer">
        <div
          v-if="sessionNotice"
          class="sf-banner sf-banner--warning"
          role="alert"
          style="margin-bottom: 12px"
        >
          {{ sessionNotice }}
        </div>
        <OtpLoginView
          v-if="storefront"
          :storefront="storefront"
          @authenticated="handleAuthenticated"
        />
        <StorefrontPwaInstallCard
          v-if="storefront"
          :storefront="storefront"
          placement="login"
        />
      </template>
      <template v-else>
        <StorefrontPwaInstallCard
          v-if="storefront && activeTab !== 'contact'"
          :storefront="storefront"
          placement="banner"
        />
        <PricesBoardView
          v-if="activeTab === 'prices' && !entryNoticeGateClosed"
          :prices="prices"
          :customer="customer"
          :loading="loading.prices"
          :error="errors.prices"
          @refresh="loadPrices()"
          @select="openSheet"
        />
        <OrdersHistoryView
          v-else-if="activeTab === 'orders'"
          :orders="orders"
          :loading="loading.orders"
          :has-more="ordersHasMore"
          :error="errors.orders"
          :active-status="ordersStatus"
          @refresh="loadOrders(true)"
          @load-more="loadOrders(false)"
          @filter-change="changeOrdersFilter"
          @open-chat="openChatForOrder"
        />
        <ChatReceiptView
          v-else-if="activeTab === 'chat'"
          :messages="messages"
          :related-order="relatedOrder"
          :order-public-ids="orderPublicIds"
          :loading-older="loading.older"
          :has-more="messagesHasMore"
          :error="errors.chat"
          @sent="handleChatSent"
          @load-older="loadOlderChat"
          @clear-related-order="relatedOrderId = null"
        />
        <ContactInfoView
          v-else-if="activeTab === 'contact' && storefront"
          :storefront="storefront"
          :customer="customer"
          @logout="requestLogout"
        />
      </template>
    </main>

    <nav v-if="customer" class="sf-bottom-nav" aria-label="ناوبری اصلی">
      <div class="sf-bottom-nav__inner">
        <button
          type="button"
          class="sf-nav-item"
          :class="{ 'sf-nav-item--active': activeTab === 'prices' }"
          :aria-current="activeTab === 'prices' ? 'page' : undefined"
          @click="changeTab('prices')"
        >
          <BarChart3 :size="20" />
          تابلو قیمت
        </button>
        <button
          type="button"
          class="sf-nav-item"
          :class="{ 'sf-nav-item--active': activeTab === 'orders' }"
          :aria-current="activeTab === 'orders' ? 'page' : undefined"
          @click="changeTab('orders')"
        >
          <ReceiptText :size="20" />
          سفارش‌ها
        </button>
        <button
          type="button"
          class="sf-nav-item"
          :class="{ 'sf-nav-item--active': activeTab === 'chat' }"
          :aria-current="activeTab === 'chat' ? 'page' : undefined"
          @click="changeTab('chat')"
        >
          <MessageSquare :size="20" />
          فیش و چت
          <span v-if="unreadChat" class="sf-nav-item__dot" aria-label="پیام خوانده‌نشده"></span>
        </button>
        <button
          type="button"
          class="sf-nav-item"
          :class="{ 'sf-nav-item--active': activeTab === 'contact' }"
          :aria-current="activeTab === 'contact' ? 'page' : undefined"
          @click="changeTab('contact')"
        >
          <Info :size="20" />
          اطلاعات و تماس
        </button>
      </div>
    </nav>

    <StorefrontEntryNoticeModal
      v-if="customer && activeEntryNotice"
      :open="blockingEntryNoticeOpen"
      :brand-name="brandName"
      :entry-notice="activeEntryNotice"
      @confirm="confirmEntryNotice"
    />

    <OrderSheetModal
      ref="sheetRef"
      :open="sheetOpen"
      :item="sheetItem"
      :side="sheetSide"
      :settlement-type="sheetSettlementType"
      :settlement-label="sheetSettlementLabel"
      :customer="customer"
      :is-trading-open="isTradingOpen"
      @close="closeSheet"
      @submitted="handleOrderSubmitted"
      @prices-updated="applyBoard"
      @view-orders="viewOrdersFromSheet"
    />

    <div
      v-if="logoutDialog"
      class="sf-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="خروج از حساب"
      @click.self="logoutDialog = false"
    >
      <div class="sf-modal" style="max-width: 380px">
        <div class="sf-modal-head">
          <div class="sf-modal-title">خروج از حساب</div>
          <button
            type="button"
            class="sf-icon-btn"
            aria-label="بستن"
            @click="logoutDialog = false"
          >
            ✕
          </button>
        </div>
        <p class="sf-muted" style="font-size: 0.88rem">
          آیا از حساب کاربری خود در این مجموعه خارج می‌شوید؟
        </p>
        <div class="sf-order-actions">
          <button type="button" class="sf-btn sf-btn--primary" @click="confirmLogout">
            خروج از حساب
          </button>
          <button type="button" class="sf-btn" @click="logoutDialog = false">انصراف</button>
        </div>
      </div>
    </div>
  </div>
</template>

