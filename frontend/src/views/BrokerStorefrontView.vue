<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Copy, Store, UserPlus } from 'lucide-vue-next'
import {
  AppBackButton,
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppLoadingState,
  AppPage,
  AppTopBar,
} from '../components/ui'
import BrokerCustomerInviteDialog from '../components/broker-storefront/BrokerCustomerInviteDialog.vue'
import BrokerStorefrontBoardPanel from '../components/broker-storefront/BrokerStorefrontBoardPanel.vue'
import BrokerStorefrontBrandingPanel from '../components/broker-storefront/BrokerStorefrontBrandingPanel.vue'
import BrokerStorefrontChatPanel from '../components/broker-storefront/BrokerStorefrontChatPanel.vue'
import BrokerStorefrontCommoditiesPanel from '../components/broker-storefront/BrokerStorefrontCommoditiesPanel.vue'
import BrokerStorefrontCustomersPanel from '../components/broker-storefront/BrokerStorefrontCustomersPanel.vue'
import BrokerStorefrontNav from '../components/broker-storefront/BrokerStorefrontNav.vue'
import BrokerStorefrontOrdersPanel from '../components/broker-storefront/BrokerStorefrontOrdersPanel.vue'
import BrokerStorefrontOverviewPanel from '../components/broker-storefront/BrokerStorefrontOverviewPanel.vue'
import { useSafeBack } from '../composables/useSafeBack'
import { useWebSocket } from '../composables/useWebSocket'
import {
  fetchAuthenticatedMediaBlobUrl,
  getBrokerChatThreads,
  getBrokerEligibility,
  getBrokerOrders,
  getBrokerStorefront,
  getStorefrontCommodities,
  updateBrokerStorefront,
  type BrokerChatMessage,
  type BrokerCustomer,
  type BrokerEligibility,
  type BrokerOrder,
  type BrokerStorefront,
  type BrokerStorefrontCommodity,
  type CustomerDeleteResult,
} from '../services/brokerStorefrontApi'
import { playNotificationSound, unlockAudioContext } from '../utils/audio'

const router = useRouter()
const { goBack } = useSafeBack({ name: 'operations' })
const { on: wsOn, off: wsOff } = useWebSocket()

const eligibility = ref<BrokerEligibility | null>(null)
const storefront = ref<BrokerStorefront | null>(null)
const loading = ref(true)
const bootstrapError = ref<string | null>(null)
const ineligible = ref(false)

const activeTab = ref('overview')
const orders = ref<BrokerOrder[]>([])
const ordersLoading = ref(false)
const ordersError = ref<string | null>(null)
const activeFilter = ref('all')
const soundEnabled = ref(true)
const audioPrimed = ref(false)
const commoditiesTotal = ref(0)
const commoditiesEnabled = ref(0)
const storefrontCommodities = ref<BrokerStorefrontCommodity[]>([])
const commoditiesLoading = ref(false)
const customersRefreshVersion = ref(0)
const autoOpenCommodityCreate = ref(false)
let landingTabResolved = false

const chatUnreadCount = ref(0)
const chatTargetCustomer = ref<{ id: number; full_name: string; mobile_number: string } | null>(null)
const activeChatCustomerId = ref<number | null>(null)
const latestIncomingChatMessage = ref<BrokerChatMessage | null>(null)
const chatReconnectVersion = ref(0)

const logoUrl = ref<string | null>(null)
const tradingBusy = ref(false)
const tradingError = ref<string | null>(null)
const copied = ref(false)

const inviteOpen = ref(false)
const inviteMode = ref<'create' | 'share'>('create')
const inviteCustomer = ref<BrokerCustomer | null>(null)
const inviteJustCreated = ref(false)

let bootstrapController: AbortController | null = null
let ordersController: AbortController | null = null
let logoController: AbortController | null = null
let copyTimer: ReturnType<typeof setTimeout> | null = null

const baseDomain = computed(() => eligibility.value?.base_domain || 'talahub.net')

const pendingCount = computed(
  () => orders.value.filter((order) => order.status === 'pending').length,
)

function toPersianNumber(value: number): string {
  return value.toLocaleString('fa-IR')
}

const pageSubtitle = computed(() =>
  storefront.value
    ? storefront.value.brand_name
    : 'راه‌اندازی وب‌اپ اختصاصی مشتریان',
)

function isAbortError(caught: unknown): boolean {
  return caught instanceof Error && caught.name === 'AbortError'
}

function errorText(caught: unknown, fallback: string): string {
  return caught instanceof Error && caught.message ? caught.message : fallback
}

function isOrderPayload(data: unknown): data is BrokerOrder {
  return Boolean(
    data &&
      typeof data === 'object' &&
      typeof (data as BrokerOrder).id === 'number' &&
      typeof (data as BrokerOrder).status === 'string',
  )
}

function upsertOrder(order: BrokerOrder) {
  const exists = orders.value.some((row) => row.id === order.id)
  orders.value = exists
    ? orders.value.map((row) => (row.id === order.id ? order : row))
    : [order, ...orders.value]
}

async function refreshOrders() {
  if (!storefront.value) return
  ordersController?.abort()
  const controller = new AbortController()
  ordersController = controller
  ordersLoading.value = true
  ordersError.value = null
  try {
    const result = await getBrokerOrders({ limit: 50 }, controller.signal)
    if (controller.signal.aborted) return
    orders.value = result
  } catch (caught) {
    if (controller.signal.aborted) return
    if (isAbortError(caught)) return
    ordersError.value = errorText(caught, 'دریافت سفارش‌ها ممکن نشد.')
  } finally {
    if (ordersController === controller) ordersController = null
    if (!controller.signal.aborted) ordersLoading.value = false
  }
}

async function refreshChatUnread() {
  if (!storefront.value) return
  try {
    const threads = await getBrokerChatThreads()
    chatUnreadCount.value = threads.reduce(
      (sum, thread) => sum + Math.max(0, thread.unread_count),
      0,
    )
  } catch {
    // Unread summary is advisory; a failed refresh must not blank the page.
  }
}

async function refreshCommoditiesSummary() {
  if (!storefront.value) return
  commoditiesLoading.value = true
  try {
    const rows = await getStorefrontCommodities()
    storefrontCommodities.value = rows
    commoditiesTotal.value = rows.length
    commoditiesEnabled.value = rows.filter((row) => row.is_enabled).length
  } catch {
    // Commodity summary is advisory; the commodities panel owns its own errors.
  } finally {
    commoditiesLoading.value = false
  }
}

async function refreshStorefront() {
  if (!storefront.value) return
  try {
    const updated = await getBrokerStorefront()
    if (updated) storefront.value = updated
  } catch {
    // Keep the last authoritative snapshot; the panel surfaces its own errors.
  }
}

async function loadStorefrontDashboard(signal: AbortSignal) {
  ordersLoading.value = true
  ordersError.value = null
  commoditiesLoading.value = true
  try {
    const [ordersResult, threadsResult, commoditiesResult] = await Promise.allSettled([
      getBrokerOrders({ limit: 50 }, signal),
      getBrokerChatThreads(signal),
      getStorefrontCommodities(signal),
    ])
    if (signal.aborted) return

    if (threadsResult.status === 'fulfilled') {
      chatUnreadCount.value = threadsResult.value.reduce(
        (sum, thread) => sum + Math.max(0, thread.unread_count),
        0,
      )
    }

    if (commoditiesResult.status === 'fulfilled') {
      storefrontCommodities.value = commoditiesResult.value
      commoditiesTotal.value = commoditiesResult.value.length
      commoditiesEnabled.value = commoditiesResult.value.filter((row) => row.is_enabled).length
    }

    if (ordersResult.status === 'fulfilled') {
      orders.value = ordersResult.value
      if (!landingTabResolved) {
        landingTabResolved = true
        activeTab.value = ordersResult.value.some((order) => order.status === 'pending')
          ? 'orders'
          : 'overview'
      }
    } else if (!isAbortError(ordersResult.reason)) {
      ordersError.value = errorText(ordersResult.reason, 'دریافت اطلاعات وب‌اپ ممکن نشد.')
    }
  } finally {
    if (!signal.aborted) {
      ordersLoading.value = false
      commoditiesLoading.value = false
    }
  }
}

async function bootstrap() {
  bootstrapController?.abort()
  const controller = new AbortController()
  bootstrapController = controller
  loading.value = true
  bootstrapError.value = null
  ineligible.value = false
  let dashboardController: AbortController | null = null
  const onAbort = () => dashboardController?.abort()
  controller.signal.addEventListener('abort', onAbort, { once: true })
  try {
    const result = await getBrokerEligibility(controller.signal)
    if (controller.signal.aborted) return
    eligibility.value = result
    if (!result.eligible) {
      ineligible.value = true
      storefront.value = null
      return
    }
    let dashboardPromise: Promise<void> | null = null
    if (result.has_storefront) {
      dashboardController = new AbortController()
      dashboardPromise = loadStorefrontDashboard(dashboardController.signal)
    }
    const existing = await getBrokerStorefront(controller.signal)
    if (controller.signal.aborted) return
    storefront.value = existing
    if (existing) {
      loading.value = false
      if (dashboardPromise) {
        await dashboardPromise
      } else {
        await loadStorefrontDashboard(controller.signal)
      }
    } else {
      dashboardController?.abort()
      orders.value = []
      ordersError.value = null
    }
  } catch (caught) {
    dashboardController?.abort()
    if (controller.signal.aborted) return
    if (isAbortError(caught)) return
    bootstrapError.value = errorText(caught, 'دریافت اطلاعات وب‌اپ ممکن نشد.')
  } finally {
    controller.signal.removeEventListener('abort', onAbort)
    if (!controller.signal.aborted) loading.value = false
  }
}

function revokeLogoUrl() {
  if (logoUrl.value) {
    URL.revokeObjectURL(logoUrl.value)
    logoUrl.value = null
  }
}

async function loadLogo() {
  logoController?.abort()
  logoController = null
  revokeLogoUrl()
  const current = storefront.value
  if (!current?.has_logo) return
  const controller = new AbortController()
  logoController = controller
  try {
    const url = await fetchAuthenticatedMediaBlobUrl(
      `/api/broker-console/storefront/logo?v=${current.version_id}&variant=thumb`,
      controller.signal,
    )
    if (controller.signal.aborted) {
      URL.revokeObjectURL(url)
      return
    }
    revokeLogoUrl()
    logoUrl.value = url
  } catch {
    // A missing logo falls back to the Gold store icon.
  }
}

watch(
  () => [storefront.value?.id, storefront.value?.has_logo, storefront.value?.version_id],
  () => {
    void loadLogo()
  },
)


function goToOperations() {
  void router.push({ name: 'operations' })
}

async function copyStorefrontLink() {
  const current = storefront.value
  if (!current) return
  try {
    await navigator.clipboard.writeText(current.full_url)
    copied.value = true
    if (copyTimer !== null) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      copied.value = false
      copyTimer = null
    }, 2000)
  } catch {
    copied.value = false
  }
}

async function setTradingOpen(value: boolean) {
  const current = storefront.value
  if (!current || tradingBusy.value) return
  const previous = current.is_trading_open
  storefront.value = { ...current, is_trading_open: value }
  tradingBusy.value = true
  tradingError.value = null
  try {
    const updated = await updateBrokerStorefront({ is_trading_open: value })
    storefront.value = updated
  } catch (caught) {
    storefront.value = { ...current, is_trading_open: previous }
    tradingError.value = errorText(caught, 'تغییر وضعیت معاملات ممکن نشد.')
  } finally {
    tradingBusy.value = false
  }
}

function handleStorefrontSaved(saved: BrokerStorefront) {
  const wasOnboarding = !storefront.value
  storefront.value = saved
  if (wasOnboarding) {
    landingTabResolved = true
    activeTab.value = 'overview'
    autoOpenCommodityCreate.value = false
    void refreshOrders()
    void refreshChatUnread()
    void refreshCommoditiesSummary()
  }
}

function handleOverviewNavigate(
  tab: string,
  options?: { filter?: string; openCreate?: boolean },
) {
  if (tab === 'orders' && options?.filter) {
    activeFilter.value = options.filter
  }
  autoOpenCommodityCreate.value = tab === 'commodities' && Boolean(options?.openCreate)
  activeTab.value = tab
}

function handleNavSelect(tab: string) {
  if (tab !== 'commodities') autoOpenCommodityCreate.value = false
  activeTab.value = tab
  if (
    (tab === 'overview' || tab === 'board' || tab === 'customers' || tab === 'branding') &&
    storefrontCommodities.value.length === 0 &&
    !commoditiesLoading.value
  ) {
    void refreshCommoditiesSummary()
  }
}

function openInviteCreate() {
  inviteMode.value = 'create'
  inviteCustomer.value = null
  inviteJustCreated.value = false
  inviteOpen.value = true
  if (storefrontCommodities.value.length === 0 && !commoditiesLoading.value) {
    void refreshCommoditiesSummary()
  }
}

function openInviteShare(customer: BrokerCustomer, justCreated = false) {
  inviteMode.value = 'share'
  inviteCustomer.value = customer
  inviteJustCreated.value = justCreated
  inviteOpen.value = true
}

function handleInviteCreated() {
  void refreshStorefront()
  customersRefreshVersion.value += 1
}

function handleCustomerInvited(customer: BrokerCustomer) {
  openInviteShare(customer, true)
}

function handleShareInvite(customer: BrokerCustomer) {
  openInviteShare(customer, false)
}

function handleCommoditiesChanged(counts: { total: number; enabled: number }) {
  commoditiesTotal.value = counts.total
  commoditiesEnabled.value = counts.enabled
}

function handleCommoditiesLoaded(rows: BrokerStorefrontCommodity[]) {
  storefrontCommodities.value = rows
  commoditiesTotal.value = rows.length
  commoditiesEnabled.value = rows.filter((row) => row.is_enabled).length
}

function openCommodityCreateFromOrders() {
  autoOpenCommodityCreate.value = true
  activeTab.value = 'commodities'
}

function handleAutoOpenHandled() {
  autoOpenCommodityCreate.value = false
}

function handleCustomersChanged() {
  void refreshStorefront()
}

function handleSubdomainLockUpdated(result: CustomerDeleteResult) {
  const current = storefront.value
  if (!current) return
  storefront.value = {
    ...current,
    active_customer_count: result.remaining_customer_count,
    subdomain_locked: result.subdomain_locked,
    subdomain_lock_message: result.subdomain_lock_message,
  }
}

function primeAudio() {
  if (audioPrimed.value || !soundEnabled.value) return
  unlockAudioContext()
  audioPrimed.value = true
}

function handleOpenChat(customer: { id: number; full_name: string; mobile_number: string }) {
  chatTargetCustomer.value = customer
  activeChatCustomerId.value = customer.id
  autoOpenCommodityCreate.value = false
  activeTab.value = 'chat'
}

function handleOpenedCustomerHandled() {
  chatTargetCustomer.value = null
}

function handleActiveChatCustomerChange(customerId: number | null) {
  activeChatCustomerId.value = customerId
}

function handleChatUnreadChanged(count: number) {
  chatUnreadCount.value = Math.max(0, count)
}

function handleOrderCreated(data: unknown) {
  if (!isOrderPayload(data)) return
  upsertOrder(data)
  if (soundEnabled.value) playNotificationSound()
}

function handleOrderUpdated(data: unknown) {
  if (!isOrderPayload(data)) return
  upsertOrder(data)
}

function handleOrderExpired(data: unknown) {
  if (!data || typeof data !== 'object') return
  const payload = data as { id?: unknown; order_id?: unknown; decided_at?: unknown }
  const orderId =
    typeof payload.id === 'number'
      ? payload.id
      : typeof payload.order_id === 'number'
        ? payload.order_id
        : null
  if (orderId === null) return
  orders.value = orders.value.map((order) =>
    order.id === orderId
      ? {
          ...order,
          status: 'expired',
          decided_at: typeof payload.decided_at === 'string' ? payload.decided_at : null,
        }
      : order,
  )
}

function handleIncomingChatMessage(data: unknown) {
  if (!data || typeof data !== 'object') return
  const message = data as BrokerChatMessage
  if (typeof message.broker_customer_id !== 'number') return
  latestIncomingChatMessage.value = { ...message }
  if (message.sender_role !== 'customer') return
  const chatOpenOnCustomer =
    activeTab.value === 'chat' && activeChatCustomerId.value === message.broker_customer_id
  if (!chatOpenOnCustomer) {
    void refreshChatUnread()
  }
}

function handleReconnect() {
  if (!storefront.value) return
  void refreshStorefront()
  void refreshOrders()
  void refreshChatUnread()
  void refreshCommoditiesSummary()
  chatReconnectVersion.value += 1
}

function handleOrderUpdatedFromPanel(order: BrokerOrder) {
  upsertOrder(order)
}

onMounted(() => {
  window.addEventListener('pointerdown', primeAudio, { passive: true })
  wsOn('broker_storefront:order_created', handleOrderCreated)
  wsOn('broker_storefront:order_updated', handleOrderUpdated)
  wsOn('broker_storefront:order_expired', handleOrderExpired)
  wsOn('broker_storefront:chat_message', handleIncomingChatMessage)
  wsOn('ws:reconnect', handleReconnect)
  void bootstrap()
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', primeAudio)
  wsOff('broker_storefront:order_created', handleOrderCreated)
  wsOff('broker_storefront:order_updated', handleOrderUpdated)
  wsOff('broker_storefront:order_expired', handleOrderExpired)
  wsOff('broker_storefront:chat_message', handleIncomingChatMessage)
  wsOff('ws:reconnect', handleReconnect)
  bootstrapController?.abort()
  bootstrapController = null
  ordersController?.abort()
  ordersController = null
  logoController?.abort()
  logoController = null
  revokeLogoUrl()
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>


<template>
  <AppPage wide class="broker-storefront-page">
    <AppTopBar title="وب‌اپ شخصی من" :subtitle="storefront ? undefined : pageSubtitle">
      <template #leading>
        <AppBackButton @click="goBack" />
      </template>
    </AppTopBar>

    <AppLoadingState v-if="loading" class="broker-storefront-loading" label="در حال دریافت وب‌اپ" />
    <AppErrorState
      v-else-if="bootstrapError"
      class="broker-storefront-error"
      title="دریافت وب‌اپ ممکن نشد"
      :message="bootstrapError"
    >
      <template #actions>
        <AppButton type="button" @click="bootstrap">تلاش دوباره</AppButton>
      </template>
    </AppErrorState>

    <AppEmptyState
      v-else-if="ineligible"
      class="broker-storefront-ineligible"
      data-testid="storefront-ineligible"
      title="دسترسی وب‌اپ اختصاصی برای این حساب فعال نیست."
      message="برای استفاده از این بخش، حساب شما باید فعال، غیرحسابدار و بدون نقش مشتری باشد."
      tone="warning"
      role="status"
    >
      <template #actions>
        <AppButton type="button" @click="goToOperations">بازگشت به عملیات</AppButton>
      </template>
    </AppEmptyState>

    <template v-else-if="!storefront">
      <header class="broker-storefront-onboarding" data-testid="storefront-onboarding">
        <h2>وب‌اپ اختصاصی خود را بسازید</h2>
        <p>
          یک ساب‌دامنه از {{ baseDomain }} انتخاب کنید تا مشتریان شما بتوانند از طریق وب‌اپ
          اختصاصی، نرخ‌ها را ببینند و سفارش ثبت کنند.
        </p>
      </header>
      <BrokerStorefrontBrandingPanel
        mode="create"
        :base-domain="baseDomain"
        :storefront="null"
        @saved="handleStorefrontSaved"
      />
    </template>


    <template v-else>
      <section class="broker-storefront-summary" data-testid="storefront-summary">
        <div class="broker-storefront-summary__row">
          <div class="broker-storefront-summary__identity-wrap">
            <div class="broker-storefront-summary__logo">
              <img
                v-if="logoUrl"
                :src="logoUrl"
                alt="لوگوی وب‌اپ"
                data-testid="storefront-logo"
              />
              <Store v-else :size="20" data-testid="storefront-logo" aria-hidden="true" />
            </div>

            <div class="broker-storefront-summary__identity">
              <h2 class="broker-storefront-summary__brand">{{ storefront.brand_name }}</h2>
              <div class="broker-storefront-summary__meta">
                <a
                  class="broker-storefront-summary__url"
                  :href="storefront.full_url"
                  target="_blank"
                  rel="noopener noreferrer"
                  dir="ltr"
                  data-testid="storefront-url"
                >
                  {{ storefront.subdomain }}.{{ baseDomain }}
                </a>
                <span class="broker-storefront-summary__customers" data-testid="storefront-customer-count">
                  {{ toPersianNumber(storefront.active_customer_count) }} مشتری
                </span>
              </div>
            </div>
          </div>

          <div class="broker-storefront-summary__trading" data-testid="trading-open-summary">
            <button
              type="button"
              role="switch"
              class="broker-trading-pill"
              :class="storefront.effective_trading_open ? 'is-open' : 'is-closed'"
              :aria-checked="String(storefront.is_trading_open)"
              :disabled="tradingBusy"
              @click="setTradingOpen(!storefront.is_trading_open)"
            >
              <span class="broker-trading-pill__dot" aria-hidden="true"></span>
              <span class="broker-trading-pill__text">
                {{ storefront.is_trading_open ? 'معاملات باز' : 'معاملات بسته' }}
              </span>
              <span
                v-if="storefront.is_trading_open && !storefront.effective_trading_open"
                class="broker-trading-pill__note"
              >
                خارج از برنامه
              </span>
            </button>
            <p v-if="tradingError" class="broker-storefront-summary__error" role="alert">
              {{ tradingError }}
            </p>
          </div>
        </div>

        <div class="broker-storefront-summary__quick" data-testid="storefront-quick-actions">
          <AppButton
            type="button"
            class="broker-storefront-summary__action"
            data-testid="quick-invite-customer"
            @click="openInviteCreate"
          >
            <template #icon><UserPlus :size="16" /></template>
            دعوت مشتری
          </AppButton>
          <AppButton
            type="button"
            variant="tonal"
            class="broker-storefront-summary__action"
            data-testid="storefront-copy"
            @click="copyStorefrontLink"
          >
            <template #icon><Copy :size="16" /></template>
            {{ copied ? 'کپی شد' : 'کپی لینک' }}
          </AppButton>
        </div>
      </section>

      <div class="broker-storefront-shell">
        <BrokerStorefrontNav
          class="broker-storefront-shell__nav"
          :model-value="activeTab"
          :pending-orders-count="pendingCount"
          :chat-unread-count="chatUnreadCount"
          @update:model-value="handleNavSelect"
        />

        <div class="broker-storefront-panel">
          <BrokerStorefrontOverviewPanel
            v-if="activeTab === 'overview'"
            :storefront="storefront"
            :base-domain="baseDomain"
            :pending-orders-count="pendingCount"
            :commodities-total="commoditiesTotal"
            :commodities-enabled="commoditiesEnabled"
            :chat-unread-count="chatUnreadCount"
            :trading-busy="tradingBusy"
            :commodities="storefrontCommodities"
            :commodities-loading="commoditiesLoading"
            @navigate="handleOverviewNavigate"
            @open-invite="openInviteCreate"
            @toggle-trading="setTradingOpen"
            @copy-link="copyStorefrontLink"
            @saved="handleStorefrontSaved"
          />
          <BrokerStorefrontBoardPanel
            v-else-if="activeTab === 'board'"
            :commodities="storefrontCommodities"
            :loading="commoditiesLoading"
            @commodities-loaded="handleCommoditiesLoaded"
            @commodities-changed="handleCommoditiesChanged"
            @navigate-commodities="handleNavSelect('commodities')"
          />
          <BrokerStorefrontOrdersPanel
            v-else-if="activeTab === 'orders'"
            :orders="orders"
            :loading="ordersLoading"
            :error="ordersError"
            :sound-enabled="soundEnabled"
            :active-filter="activeFilter"
            :customers-count="storefront.active_customer_count"
            :commodities-count="commoditiesTotal"
            @refresh="refreshOrders"
            @filter-change="activeFilter = $event"
            @toggle-sound="soundEnabled = !soundEnabled"
            @order-updated="handleOrderUpdatedFromPanel"
            @open-invite="openInviteCreate"
            @open-commodities="openCommodityCreateFromOrders"
          />
          <BrokerStorefrontCommoditiesPanel
            v-else-if="activeTab === 'commodities'"
            :auto-open-create="autoOpenCommodityCreate"
            :commodities="storefrontCommodities"
            :default-commissions-toman="storefront.default_commissions_toman"
            @commodities-changed="handleCommoditiesChanged"
            @commodities-loaded="handleCommoditiesLoaded"
            @storefront-dirty="refreshStorefront"
            @auto-open-handled="handleAutoOpenHandled"
          />
          <BrokerStorefrontCustomersPanel
            v-else-if="activeTab === 'customers'"
            :refresh-version="customersRefreshVersion"
            :commodities="storefrontCommodities"
            :commodities-loading="commoditiesLoading"
            :default-commissions-toman="storefront.default_commissions_toman"
            @customers-changed="handleCustomersChanged"
            @subdomain-lock-updated="handleSubdomainLockUpdated"
            @open-chat="handleOpenChat"
            @customer-invited="handleCustomerInvited"
            @share-invite="handleShareInvite"
          />
          <BrokerStorefrontChatPanel
            v-else-if="activeTab === 'chat'"
            :initial-customer-id="chatTargetCustomer?.id ?? null"
            :initial-customer-name="chatTargetCustomer?.full_name ?? null"
            :initial-customer-mobile="chatTargetCustomer?.mobile_number ?? null"
            :incoming-message="latestIncomingChatMessage"
            :reconnect-version="chatReconnectVersion"
            @unread-changed="handleChatUnreadChanged"
            @opened-customer-handled="handleOpenedCustomerHandled"
            @active-customer-change="handleActiveChatCustomerChange"
          />
          <BrokerStorefrontBrandingPanel
            v-else-if="activeTab === 'branding'"
            mode="edit"
            :base-domain="baseDomain"
            :storefront="storefront"
            :logo-url="logoUrl"
            @saved="handleStorefrontSaved"
          />
        </div>
      </div>

      <BrokerCustomerInviteDialog
        v-model:open="inviteOpen"
        :mode="inviteMode"
        :storefront="storefront"
        :customer="inviteCustomer"
        :just-created="inviteJustCreated"
        :commodities="storefrontCommodities"
        :commodities-loading="commoditiesLoading"
        :default-commissions-toman="storefront.default_commissions_toman"
        @created="handleInviteCreated"
      />
    </template>
  </AppPage>
</template>


<style scoped>
.broker-storefront-page {
  display: flex;
  min-width: 0;
  min-height: 100%;
  flex-direction: column;
  gap: 0.65rem;
}

.broker-storefront-onboarding {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  padding: 1rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.broker-storefront-onboarding h2 {
  margin: 0;
  font-size: var(--md-sys-typescale-title-large-size);
}

.broker-storefront-onboarding p {
  margin: 0;
  line-height: 1.8;
}

.broker-storefront-summary {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.55rem;
  padding: 0.65rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-lowest);
}

.broker-storefront-summary__row {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  min-inline-size: 0;
}

.broker-storefront-summary__identity-wrap {
  display: flex;
  min-width: 0;
  flex: 1 1 auto;
  align-items: center;
  gap: 0.6rem;
}

.broker-storefront-summary__logo {
  display: inline-flex;
  inline-size: 38px;
  block-size: 38px;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.broker-storefront-summary__logo img {
  inline-size: 100%;
  block-size: 100%;
  object-fit: contain;
}

.broker-storefront-summary__identity {
  display: flex;
  min-width: 0;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 0.1rem;
}

.broker-storefront-summary__brand {
  margin: 0;
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
  line-height: var(--md-sys-typescale-title-small-line);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.broker-storefront-summary__meta {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 0.35rem;
}

.broker-storefront-summary__url {
  display: inline-block;
  min-block-size: auto;
  min-width: 0;
  padding: 0;
  overflow: hidden;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.broker-storefront-summary__customers {
  flex: 0 0 auto;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  white-space: nowrap;
}

.broker-storefront-summary__trading {
  display: flex;
  flex: 0 0 auto;
  flex-direction: column;
  align-items: flex-end;
  gap: 0.25rem;
}

.broker-trading-pill {
  display: inline-flex;
  min-block-size: 34px;
  align-items: center;
  gap: 0.35rem;
  padding: 0.25rem 0.65rem;
  border: 1px solid transparent;
  border-radius: var(--md-sys-shape-corner-full);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 700;
  line-height: 1.2;
  white-space: nowrap;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.broker-trading-pill:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.broker-trading-pill:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.broker-trading-pill.is-open {
  border-color: var(--md-ext-market-open-border);
  background: var(--md-ext-market-open-bg);
  color: var(--md-ext-market-open-text);
}

.broker-trading-pill.is-closed {
  border-color: var(--md-ext-market-closed-border);
  background: var(--md-ext-market-closed-bg);
  color: var(--md-ext-market-closed-text);
}

.broker-trading-pill__dot {
  inline-size: 7px;
  block-size: 7px;
  flex: 0 0 auto;
  border-radius: var(--md-sys-shape-corner-full);
  background: currentColor;
}

.broker-trading-pill__note {
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 600;
  opacity: 0.85;
}

.broker-storefront-summary__quick {
  display: grid;
  grid-template-columns: minmax(0, 1.3fr) auto;
  align-items: stretch;
  gap: 0.4rem;
  padding-top: 0;
  border-top: 0;
}

.broker-storefront-summary__action {
  min-inline-size: 0;
}

.broker-storefront-summary__quick :deep(.ui-button) {
  min-block-size: 36px;
  min-height: 36px;
  padding: 0.25rem 0.65rem;
  border-radius: var(--md-sys-shape-corner-medium);
  font-size: var(--md-sys-typescale-label-medium-size);
  line-height: 1.2;
  white-space: nowrap;
}

.broker-storefront-summary__quick :deep(.ui-button__label) {
  white-space: nowrap;
  overflow-wrap: normal;
}

.broker-storefront-summary__quick :deep(.ui-button__icon) {
  flex: 0 0 auto;
}

.broker-storefront-summary__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-storefront-shell {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.85rem;
}

.broker-storefront-panel {
  min-width: 0;
}

@media (min-width: 960px) {
  .broker-storefront-summary__logo {
    inline-size: 42px;
    block-size: 42px;
  }

  .broker-storefront-shell {
    display: grid;
    grid-template-columns: 220px minmax(0, 1fr);
    align-items: start;
    gap: 1rem;
  }
}
</style>

