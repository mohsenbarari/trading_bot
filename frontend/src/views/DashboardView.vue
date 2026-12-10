<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Bell, RefreshCw, Store } from 'lucide-vue-next'
import { useNotificationStore } from '../stores/notifications'
import { isAppConnecting } from '../utils/auth'
import {
  clearCurrentUserSummary,
  currentUserSummary,
  loadCurrentUserSummary,
  type CurrentUserSummary,
} from '../utils/currentUser'
import { formatIranDateTime, parseIranDisplayDate } from '../utils/iranTime'
import { marketRuntime } from '../composables/useMarketRuntime'
import { usePullToRefresh } from '../composables/usePullToRefresh'
import { vRipple } from '../directives/ripple'
import PWAInstallOverlay from '../components/PWAInstallOverlay.vue'
import DashboardDailySections from '../components/dashboard/DashboardDailySections.vue'
import {
  AppButton,
  AppDesignSystemScope,
  AppErrorState,
  AppIconButton,
  AppLoadingState,
  AppPage,
  AppStatusBadge,
  AppToast,
} from '../components/ui'

type DashboardUser = CurrentUserSummary
type HomeIdentityState = 'loading' | 'ready' | 'stale' | 'offline' | 'error'

function isDashboardUser(value: CurrentUserSummary | null): value is DashboardUser {
  return Boolean(
    value &&
      value.role.trim() &&
      (value.account_status === 'active' || value.account_status === 'inactive') &&
      typeof value.is_accountant === 'boolean' &&
      typeof value.is_customer === 'boolean' &&
      (value.customer_management_name || value.full_name || value.account_name),
  )
}

const router = useRouter()
const notificationStore = useNotificationStore()
const cachedUser = isDashboardUser(currentUserSummary.value) ? currentUserSummary.value : null
if (currentUserSummary.value && !cachedUser) clearCurrentUserSummary()
const user = ref<DashboardUser | null>(cachedUser)
const identityState = ref<HomeIdentityState>(cachedUser ? 'stale' : 'loading')
const browserOnline = ref(typeof navigator === 'undefined' || navigator.onLine !== false)
const userError = ref('')
const dashboardRoot = ref<InstanceType<typeof AppPage> | null>(null)
const pullScrollTarget = ref<HTMLElement | null>(null)
const dailySectionsRef = ref<InstanceType<typeof DashboardDailySections> | null>(null)
let userRequestInFlight = false

const loading = computed(() => identityState.value === 'loading')

const isRestricted = computed(() => {
  if (!user.value?.trading_restricted_until) return false
  const restrictedUntil = parseIranDisplayDate(user.value.trading_restricted_until)
  return Boolean(restrictedUntil && restrictedUntil > new Date())
})

const isInactiveAccount = computed(() => user.value?.account_status === 'inactive')
const isAccountant = computed(() => user.value?.is_accountant === true)
const isMarketOpen = computed(() => marketRuntime.value.is_open)
const isMarketClosed = computed(() => !isMarketOpen.value)
const marketEntryStatusLabel = computed(() => (isMarketOpen.value ? 'بازار باز' : 'بازار بسته'))
const marketEntrySubtitle = computed(() => (
  isMarketOpen.value
    ? 'مشاهده و ثبت لفظ‌های خرید و فروش'
    : 'فعلاً امکان ثبت لفظ جدید وجود ندارد'
))

const isGloballyLockedAccount = computed(() => Boolean(user.value?.global_web_locked_at))
const hasUnreadNotifications = computed(() =>
  notificationStore.appUnreadCount > 0 ||
  notificationStore.appNotifications.some((notification) => notification.is_read !== true),
)

const globalLockGraceExpiresAtText = computed(() => {
  if (!user.value?.global_lock_grace_expires_at) return ''
  return formatIranDateTime(user.value.global_lock_grace_expires_at)
})

const inactiveAccountMessage = computed(() => {
  if (!isInactiveAccount.value) return ''
  if (isGloballyLockedAccount.value) {
    return 'نشست‌های وب و پیام‌رسان این حساب تا زمان فعال‌سازی مجدد بسته شده است.'
  }
  if (globalLockGraceExpiresAtText.value) {
    return `دسترسی شما به بازار بسته شده است. اگر حساب تا ${globalLockGraceExpiresAtText.value} دوباره فعال نشود، همه نشست‌های وب و پیام‌رسان شما هم بسته می‌شود.`
  }
  return 'دسترسی شما به بازار بسته شده است. برای فعال‌سازی مجدد با مدیریت تماس بگیرید.'
})

const restrictedUntil = computed(() => {
  if (!user.value?.trading_restricted_until) return ''
  return formatIranDateTime(user.value.trading_restricted_until)
})

const currentUserDisplayName = computed(() => {
  if (!user.value) return ''
  return user.value.customer_management_name || user.value.full_name || user.value.account_name || ''
})

const userInitial = computed(() => currentUserDisplayName.value[0] || '?')

const identityFreshnessText = computed(() => {
  if (!user.value?.cached_at) return 'نسخه ذخیره‌شده قبلی نمایش داده شده است.'
  return `آخرین به‌روزرسانی ذخیره‌شده: ${formatIranDateTime(user.value.cached_at)}`
})

const connectionNoticeState = computed<'offline' | 'stale' | null>(() => {
  if (isAppConnecting.value) return null
  if (!browserOnline.value || identityState.value === 'offline') return 'offline'
  if (identityState.value === 'stale') return 'stale'
  return null
})

const pwaPromptEligible = computed(
  () =>
    Boolean(user.value) &&
    identityState.value === 'ready' &&
    !isAppConnecting.value &&
    !isInactiveAccount.value &&
    !isGloballyLockedAccount.value &&
    !isRestricted.value,
)

async function fetchUser() {
  if (userRequestInFlight) return
  userRequestInFlight = true
  if (!user.value) identityState.value = 'loading'
  userError.value = ''
  try {
    const result = await loadCurrentUserSummary({ force: true })
    if (!isDashboardUser(result.user)) {
      clearCurrentUserSummary()
      user.value = null
      identityState.value = browserOnline.value ? 'error' : 'offline'
      userError.value = 'دریافت اطلاعات خانه انجام نشد. برای ادامه دوباره تلاش کنید.'
      return
    }

    user.value = result.user
    identityState.value =
      result.state === 'ready'
        ? browserOnline.value
          ? 'ready'
          : 'offline'
        : browserOnline.value
          ? 'stale'
          : 'offline'
    if (identityState.value !== 'ready') {
      userError.value = 'اطلاعات تازه حساب دریافت نشد.'
    }
  } catch {
    user.value = isDashboardUser(currentUserSummary.value) ? currentUserSummary.value : null
    identityState.value = browserOnline.value
      ? user.value
        ? 'stale'
        : 'error'
      : 'offline'
    userError.value = 'دریافت اطلاعات خانه انجام نشد. برای ادامه دوباره تلاش کنید.'
  } finally {
    userRequestInFlight = false
  }
}

function handleBrowserOffline() {
  browserOnline.value = false
  identityState.value = 'offline'
  userError.value = 'اتصال اینترنت در دسترس نیست.'
}

function handleBrowserOnline() {
  browserOnline.value = true
  if (identityState.value !== 'offline') return
  identityState.value = user.value ? 'stale' : 'error'
  userError.value = user.value
    ? 'اطلاعات تازه حساب دریافت نشده است.'
    : 'دریافت اطلاعات خانه انجام نشد. برای ادامه دوباره تلاش کنید.'
}

function openMarket() {
  if (isInactiveAccount.value || isAccountant.value) return
  router.push('/market')
}

function openProfile() {
  void router.push('/profile')
}

async function refreshDashboard() {
  const tasks: Array<Promise<unknown>> = [fetchUser()]
  const sectionsRefresh = dailySectionsRef.value?.refresh()
  if (sectionsRefresh) tasks.push(Promise.resolve(sectionsRefresh))
  await Promise.allSettled(tasks)
}

const { pullProgress, isPulling, isRefreshing } = usePullToRefresh({
  scrollElementRef: pullScrollTarget,
  onRefresh: refreshDashboard,
  disabled: loading,
})

onMounted(() => {
  window.addEventListener('offline', handleBrowserOffline)
  window.addEventListener('online', handleBrowserOnline)
  pullScrollTarget.value =
    (dashboardRoot.value?.$el as HTMLElement | undefined)?.closest<HTMLElement>(
      '.app-route-scroll',
    ) ?? null
  void fetchUser()
})

onUnmounted(() => {
  window.removeEventListener('offline', handleBrowserOffline)
  window.removeEventListener('online', handleBrowserOnline)
})
</script>

<template>
  <AppPage ref="dashboardRoot" class="dashboard-page">
    <AppLoadingState v-if="loading" class="ds-loading-state" label="در حال دریافت خانه" />

    <AppErrorState
      v-else-if="(identityState === 'error' || identityState === 'offline') && !user"
      class="dashboard-identity-error ds-loading-state"
      :title="
        identityState === 'offline'
          ? 'خانه در حالت آفلاین آماده نیست'
          : 'دریافت اطلاعات خانه انجام نشد'
      "
      :message="userError"
    >
      <template v-if="browserOnline" #actions>
        <AppButton type="button" class="dashboard-identity-retry" @click="fetchUser">
          تلاش دوباره
        </AppButton>
      </template>
    </AppErrorState>

    <div v-else-if="user" class="dashboard-content">
      <div
        v-if="isPulling || isRefreshing"
        class="dashboard-pull-indicator"
        :class="{ 'is-ready': !isRefreshing && pullProgress >= 1 }"
        role="status"
        aria-live="polite"
        :style="{ '--pull-progress': pullProgress }"
      >
        <RefreshCw
          :size="16"
          :class="{ 'is-spinning': isRefreshing }"
          aria-hidden="true"
        />
        <span>{{
          isRefreshing
            ? 'در حال به‌روزرسانی خانه'
            : pullProgress >= 1
              ? 'برای به‌روزرسانی رها کنید'
              : 'برای به‌روزرسانی به پایین بکشید'
        }}</span>
      </div>

      <div class="dashboard-home-top">
        <header
          class="dashboard-header"
          aria-labelledby="dashboard-page-title"
        >
          <div class="dashboard-header-main">
            <button
              v-ripple
              type="button"
              class="user-info-center"
              :aria-label="`مشاهده پروفایل ${currentUserDisplayName}`"
              @click="openProfile"
            >
              <span class="avatar" aria-hidden="true">{{ userInitial }}</span>
              <span class="user-name">{{ currentUserDisplayName }}</span>
            </button>

            <AppIconButton
              type="button"
              class="notif-btn"
              :label="hasUnreadNotifications ? 'اعلان‌های خوانده‌نشده' : 'اعلان‌ها'"
              @click="router.push('/account/notifications')"
            >
              <Bell :size="22" />
              <span
                v-if="hasUnreadNotifications"
                class="notif-dot"
                aria-hidden="true"
              ></span>
            </AppIconButton>
          </div>
          <h1 id="dashboard-page-title" class="dashboard-page-title">خانه</h1>
        </header>

        <AppToast
          v-if="connectionNoticeState"
          class="dashboard-notice dashboard-connectivity-notice"
          tone="warning"
          role="status"
          :title="
            connectionNoticeState === 'offline'
              ? 'اتصال اینترنت در دسترس نیست'
              : 'اطلاعات خانه به‌روز نشد'
          "
          :message="identityFreshnessText"
        >
          <AppButton
            v-if="connectionNoticeState === 'stale'"
            type="button"
            size="sm"
            variant="secondary"
            class="dashboard-identity-retry"
            @click="fetchUser"
          >
            به‌روزرسانی
          </AppButton>
        </AppToast>

        <AppToast
          v-if="isInactiveAccount"
          class="dashboard-notice dashboard-alert-card alert-blocked"
          tone="danger"
          role="alert"
          :title="isGloballyLockedAccount ? 'حساب کاربری قفل شده است' : 'حساب کاربری غیرفعال شده است'"
          :message="inactiveAccountMessage"
        >
          <AppButton
            type="button"
            class="dashboard-account-follow-up"
            @click="router.push({ name: 'account' })"
          >
            پیگیری در حساب
          </AppButton>
        </AppToast>

        <AppToast
          v-else-if="isRestricted"
          class="dashboard-notice dashboard-alert-card alert-restricted"
          tone="warning"
          role="alert"
          title="معاملات موقتاً محدود است"
          :message="`دسترسی معاملاتی شما تا ${restrictedUntil} محدود شده است.`"
        />
      </div>

      <section class="main-section">

        <template v-if="!isInactiveAccount">
        <!-- Market Entry — Hero Button -->
        <button
          v-if="!isAccountant"
          type="button"
          class="hero-btn"
          :class="{ 'hero-btn--open': isMarketOpen, 'hero-btn--closed': isMarketClosed }"
          :disabled="isInactiveAccount"
          @click="openMarket"
        >
          <div class="hero-btn-content">
            <div class="hero-icon-box">
              <Store :size="32" />
            </div>
            <div class="hero-text">
              <span class="hero-title-row">
                <span class="hero-title">ورود به بازار</span>
                <AppStatusBadge :tone="isMarketOpen ? 'success' : 'neutral'" class="hero-status-pill">
                  {{ marketEntryStatusLabel }}
                </AppStatusBadge>
              </span>
              <span class="hero-subtitle">{{ marketEntrySubtitle }}</span>
            </div>
          </div>
          <div class="hero-cta-tail">ورود</div>
        </button>
        </template>

        <DashboardDailySections ref="dailySectionsRef" :user="user" />

        <AppDesignSystemScope as="div" class="ui-v2-pwa-section">
          <PWAInstallOverlay :eligible="pwaPromptEligible" />
        </AppDesignSystemScope>
      </section>
    </div>
  </AppPage>
</template>

<style scoped>
.dashboard-page {
  position: relative;
}

.user-name {
  min-width: 0;
  overflow: visible;
  text-overflow: unset;
  white-space: normal;
  overflow-wrap: anywhere;
}

.dashboard-content {
  position: relative;
  width: 100%;
  min-width: 0;
}

.main-section {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: var(--ds-page-padding);
}

.hero-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.user-info-center:focus-visible,
.notif-btn:focus-visible,
.logout-btn:focus-visible,
.hero-btn:focus-visible,
.today-trades-refresh:focus-visible {
  outline: 3px solid rgba(245, 158, 11, 0.34);
  outline-offset: 3px;
}

.dashboard-home-top {
  display: grid;
  width: 100%;
  gap: var(--ds-page-padding);
  margin-block-end: var(--ds-page-padding);
}

.dashboard-pull-indicator {
  position: absolute;
  top: 0;
  inset-inline: 0;
  z-index: 20;
  display: flex;
  width: fit-content;
  align-items: center;
  gap: 0.4rem;
  margin-inline: auto;
  padding: 0.35rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 600;
  line-height: 1.7;
  box-shadow: var(--md-sys-elevation-level2);
  pointer-events: none;
  transform: translateY(calc(var(--pull-progress, 0) * 12px));
  transition: background var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard);
}

.dashboard-pull-indicator.is-ready {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.dashboard-pull-indicator svg {
  opacity: calc(0.45 + (var(--pull-progress, 0) * 0.55));
  transform: rotate(calc(var(--pull-progress, 0) * 180deg));
}

.dashboard-pull-indicator .is-spinning {
  opacity: 1;
  animation: dashboard-pull-spin 0.9s linear infinite;
}

@keyframes dashboard-pull-spin {
  to {
    transform: rotate(360deg);
  }
}

.dashboard-header {
  display: grid;
  gap: 0.75rem;
}

.dashboard-header-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.user-info-center {
  display: inline-flex;
  min-width: 0;
  max-width: min(20rem, calc(100vw - 6.5rem));
  min-height: var(--ds-native-row-min-height);
  align-items: center;
  gap: 0.6rem;
  margin-inline-start: -0.35rem;
  padding-block: 0.2rem;
  padding-inline: 0.35rem 0.6rem;
  border: 0;
  border-radius: var(--md-sys-shape-corner-full);
  background: transparent;
  color: var(--md-sys-color-on-surface);
  font: inherit;
  text-align: start;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background var(--md-sys-motion-duration-short4)
    var(--md-sys-motion-easing-standard);
}

.user-info-center:hover {
  background: var(--md-sys-color-surface-container);
}

.user-info-center:active {
  background: var(--md-sys-color-surface-container-high);
}

.avatar {
  display: inline-flex;
  width: 48px;
  height: 48px;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: var(--md-sys-typescale-title-medium-size);
  font-weight: 700;
  line-height: 1;
}

.notif-btn {
  position: relative;
  flex: 0 0 auto;
}

.notif-dot {
  position: absolute;
  top: 8px;
  inset-inline-end: 8px;
  width: 10px;
  height: 10px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-error);
  border: 2px solid var(--md-sys-color-surface);
}

.dashboard-page-title {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--ds-native-title-size);
  font-weight: 800;
  letter-spacing: -0.03em;
  line-height: 1.2;
}

.dashboard-notice {
  box-sizing: border-box;
  max-width: none;
  width: 100%;
  padding: 0.7rem 0.85rem;
  /* Tone colours stay owned by the shared `AppToast` M3 roles. */
  border-radius: var(--md-sys-shape-corner-large);
  box-shadow: none;
}

.dashboard-notice :deep(.ui-button) {
  min-width: 0;
  margin-block-start: 0.4rem;
}

@media (prefers-reduced-motion: reduce) {
  .user-info-center {
    transition-duration: 1ms;
  }

  .dashboard-pull-indicator {
    transition: none;
  }

  .dashboard-pull-indicator .is-spinning {
    animation: none;
  }
}

/* ═══ Hero Button ═══ */
.hero-btn {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 112px;
  padding: 1.1rem 1.15rem;
  border-radius: var(--md-sys-shape-corner-large);
  border: 1px solid var(--md-sys-color-outline-variant);
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level1);
  transition: transform 0.2s, box-shadow 0.2s, border-color 0.2s, background 0.2s;
}
.hero-btn:active {
  transform: scale(0.98);
}
.hero-btn:hover {
  box-shadow: var(--md-sys-elevation-level2);
}
.hero-btn--open {
  border-color: var(--md-ext-market-open-border);
  background: linear-gradient(135deg, var(--md-ext-market-open-bg), var(--md-sys-color-surface-container-low));
}
.hero-btn--closed {
  border-color: var(--md-ext-market-closed-border);
  background: linear-gradient(135deg, var(--md-ext-market-closed-bg), var(--md-sys-color-surface-container-low));
}

.hero-btn--open:hover {
  box-shadow: var(--md-sys-elevation-level2);
}

.hero-btn--closed:hover {
  box-shadow: var(--md-sys-elevation-level2);
}

.hero-btn-content {
  display: flex;
  align-items: center;
  gap: 1rem;
  min-width: 0;
  flex: 1;
}

.hero-icon-box {
  width: 56px;
  height: 56px;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  border-radius: var(--md-sys-shape-corner-large);
  display: flex;
  align-items: center;
  justify-content: center;
}

.hero-text {
  display: flex;
  flex-direction: column;
  text-align: right;
  min-width: 0;
}
.hero-title-row {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  flex-wrap: wrap;
}
.hero-title {
  font-size: 1.05rem;
  font-weight: 900;
  color: var(--md-sys-color-on-surface);
  line-height: 1.25;
}
.hero-status-pill {
  min-height: 1.55rem;
  font-size: 0.72rem;
  white-space: nowrap;
}
.hero-subtitle {
  font-size: var(--ds-font-sm);
  color: var(--md-sys-color-on-surface-variant);
  margin-top: 0.15rem;
  font-weight: 500;
  line-height: 1.55;
}

.hero-cta-tail {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 2rem;
  padding: 0.25rem 0.7rem;
  border-radius: 999px;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: 0.72rem;
  font-weight: 900;
  flex-shrink: 0;
}

@media (prefers-reduced-motion: reduce) {
  .hero-btn {
    transition: none;
  }

  .hero-btn:active {
    transform: none;
  }
}

</style>
