<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Copy, ExternalLink, Globe2, Store, Users } from 'lucide-vue-next'
import {
  AppBackButton,
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppLoadingState,
  AppPage,
  AppStatusBadge,
  AppSwitch,
  AppTabs,
  AppTopBar,
} from '../components/ui'
import BrokerStorefrontBrandingPanel from '../components/broker-storefront/BrokerStorefrontBrandingPanel.vue'
import BrokerStorefrontChatPanel from '../components/broker-storefront/BrokerStorefrontChatPanel.vue'
import BrokerStorefrontCommoditiesPanel from '../components/broker-storefront/BrokerStorefrontCommoditiesPanel.vue'
import BrokerStorefrontCustomersPanel from '../components/broker-storefront/BrokerStorefrontCustomersPanel.vue'
import BrokerStorefrontOrdersPanel from '../components/broker-storefront/BrokerStorefrontOrdersPanel.vue'
import { useSafeBack } from '../composables/useSafeBack'
import { useWebSocket } from '../composables/useWebSocket'
import {
  fetchAuthenticatedMediaBlobUrl,
  getBrokerChatThreads,
  getBrokerEligibility,
  getBrokerOrders,
  getBrokerStorefront,
  updateBrokerStorefront,
  type BrokerChatMessage,
  type BrokerEligibility,
  type BrokerOrder,
  type BrokerStorefront,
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

const activeTab = ref('orders')
const orders = ref<BrokerOrder[]>([])
const ordersLoading = ref(false)
const ordersError = ref<string | null>(null)
const activeFilter = ref('all')
const soundEnabled = ref(true)
const audioPrimed = ref(false)

const chatUnreadCount = ref(0)
const chatTargetCustomer = ref<{ id: number; full_name: string; mobile_number: string } | null>(null)
const activeChatCustomerId = ref<number | null>(null)
const latestIncomingChatMessage = ref<BrokerChatMessage | null>(null)

const logoUrl = ref<string | null>(null)
const tradingBusy = ref(false)
const tradingError = ref<string | null>(null)
const copied = ref(false)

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

const tabOptions = computed(() => [
  {
    key: 'orders',
    label: pendingCount.value > 0 ? `سفارش‌ها (${toPersianNumber(pendingCount.value)})` : 'سفارش‌ها',
  },
  { key: 'commodities', label: 'کالاها' },
  { key: 'customers', label: 'مشتریان' },
  {
    key: 'chat',
    label:
      chatUnreadCount.value > 0 ? `فیش و چت (${toPersianNumber(chatUnreadCount.value)})` : 'فیش و چت',
  },
  { key: 'branding', label: 'برند و تنظیمات' },
])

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
  try {
    const [orderRows, threads] = await Promise.all([
      getBrokerOrders({ limit: 50 }, signal),
      getBrokerChatThreads(signal),
    ])
    if (signal.aborted) return
    orders.value = orderRows
    chatUnreadCount.value = threads.reduce(
      (sum, thread) => sum + Math.max(0, thread.unread_count),
      0,
    )
  } catch (caught) {
    if (signal.aborted) return
    if (isAbortError(caught)) return
    ordersError.value = errorText(caught, 'دریافت اطلاعات وب‌اپ ممکن نشد.')
  } finally {
    if (!signal.aborted) ordersLoading.value = false
  }
}

async function bootstrap() {
  bootstrapController?.abort()
  const controller = new AbortController()
  bootstrapController = controller
  loading.value = true
  bootstrapError.value = null
  ineligible.value = false
  try {
    const result = await getBrokerEligibility(controller.signal)
    if (controller.signal.aborted) return
    eligibility.value = result
    if (!result.eligible) {
      ineligible.value = true
      storefront.value = null
      return
    }
    const existing = await getBrokerStorefront(controller.signal)
    if (controller.signal.aborted) return
    storefront.value = existing
    if (existing) {
      await loadStorefrontDashboard(controller.signal)
    }
  } catch (caught) {
    if (controller.signal.aborted) return
    if (isAbortError(caught)) return
    bootstrapError.value = errorText(caught, 'دریافت اطلاعات وب‌اپ ممکن نشد.')
  } finally {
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
      `/api/broker-console/storefront/logo?v=${current.version_id}`,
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
    activeTab.value = 'orders'
    void refreshOrders()
    void refreshChatUnread()
  }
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
    <AppTopBar title="وب‌اپ شخصی من" :subtitle="pageSubtitle">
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
        <div class="broker-storefront-summary__logo">
          <img
            v-if="logoUrl"
            :src="logoUrl"
            alt="لوگوی وب‌اپ"
            data-testid="storefront-logo"
          />
          <Store v-else :size="30" aria-hidden="true" />
        </div>

        <div class="broker-storefront-summary__identity">
          <div class="broker-storefront-summary__title-row">
            <h2>{{ storefront.brand_name }}</h2>
            <AppStatusBadge :tone="storefront.is_active ? 'success' : 'neutral'">
              {{ storefront.is_active ? 'فعال' : 'غیرفعال' }}
            </AppStatusBadge>
            <AppStatusBadge tone="info" data-testid="storefront-customer-count">
              <Users :size="14" aria-hidden="true" />
              {{ toPersianNumber(storefront.active_customer_count) }} مشتری
            </AppStatusBadge>
          </div>

          <a
            class="broker-storefront-summary__url"
            :href="storefront.full_url"
            target="_blank"
            rel="noopener noreferrer"
            dir="ltr"
            data-testid="storefront-url"
          >
            <Globe2 :size="16" aria-hidden="true" />
            {{ storefront.full_url }}
          </a>

          <div class="broker-storefront-summary__actions">
            <AppButton
              type="button"
              size="sm"
              variant="secondary"
              data-testid="storefront-copy"
              @click="copyStorefrontLink"
            >
              <template #icon><Copy :size="16" /></template>
              {{ copied ? 'کپی شد' : 'کپی لینک' }}
            </AppButton>
            <a
              class="broker-storefront-summary__open"
              :href="storefront.full_url"
              target="_blank"
              rel="noopener noreferrer"
              data-testid="storefront-open"
            >
              بازکردن وب‌اپ
              <ExternalLink :size="14" aria-hidden="true" />
            </a>
          </div>
        </div>

        <div class="broker-storefront-summary__trading">
          <AppSwitch
            :model-value="storefront.is_trading_open"
            label="معاملات باز"
            :disabled="tradingBusy"
            data-testid="trading-open-summary"
            @update:model-value="setTradingOpen"
          />
          <p v-if="tradingError" class="broker-storefront-summary__error" role="alert">
            {{ tradingError }}
          </p>
        </div>
      </section>

      <AppTabs
        v-model="activeTab"
        :options="tabOptions"
        label="بخش‌های وب‌اپ اختصاصی"
        data-testid="storefront-tabs"
      />

      <div class="broker-storefront-panel">
        <BrokerStorefrontOrdersPanel
          v-if="activeTab === 'orders'"
          :orders="orders"
          :loading="ordersLoading"
          :error="ordersError"
          :sound-enabled="soundEnabled"
          :active-filter="activeFilter"
          @refresh="refreshOrders"
          @filter-change="activeFilter = $event"
          @toggle-sound="soundEnabled = !soundEnabled"
          @order-updated="handleOrderUpdatedFromPanel"
        />
        <BrokerStorefrontCommoditiesPanel v-else-if="activeTab === 'commodities'" />
        <BrokerStorefrontCustomersPanel
          v-else-if="activeTab === 'customers'"
          @customers-changed="handleCustomersChanged"
          @subdomain-lock-updated="handleSubdomainLockUpdated"
          @open-chat="handleOpenChat"
        />
        <BrokerStorefrontChatPanel
          v-else-if="activeTab === 'chat'"
          :initial-customer-id="chatTargetCustomer?.id ?? null"
          :initial-customer-name="chatTargetCustomer?.full_name ?? null"
          :initial-customer-mobile="chatTargetCustomer?.mobile_number ?? null"
          :incoming-message="latestIncomingChatMessage"
          @unread-changed="handleChatUnreadChanged"
          @opened-customer-handled="handleOpenedCustomerHandled"
          @active-customer-change="handleActiveChatCustomerChange"
        />
        <BrokerStorefrontBrandingPanel
          v-else
          mode="edit"
          :base-domain="baseDomain"
          :storefront="storefront"
          @saved="handleStorefrontSaved"
        />
      </div>
    </template>
  </AppPage>
</template>


<style scoped>
.broker-storefront-page {
  display: flex;
  min-width: 0;
  min-height: 100%;
  flex-direction: column;
  gap: 1rem;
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
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 1rem;
  padding: 1rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-storefront-summary__logo {
  display: inline-flex;
  inline-size: 72px;
  block-size: 72px;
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
  flex: 1 1 260px;
  min-width: 0;
  flex-direction: column;
  gap: 0.5rem;
}

.broker-storefront-summary__title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-storefront-summary__title-row h2 {
  margin: 0;
  font-size: var(--md-sys-typescale-title-large-size);
}

.broker-storefront-summary__url {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-medium-size);
  overflow-wrap: anywhere;
}

.broker-storefront-summary__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem;
}

.broker-storefront-summary__open {
  display: inline-flex;
  min-height: 48px;
  align-items: center;
  gap: 0.35rem;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-label-large-size);
}

.broker-storefront-summary__trading {
  display: flex;
  flex: 0 1 220px;
  flex-direction: column;
  gap: 0.4rem;
}

.broker-storefront-summary__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-storefront-panel {
  min-width: 0;
}
</style>

