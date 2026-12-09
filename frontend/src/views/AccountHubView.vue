<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Bell,
  ChevronLeft,
  Database,
  Download,
  LogOut,
  Palette,
  RefreshCw,
  Settings,
  Smartphone,
} from 'lucide-vue-next'
import {
  AppBottomSheet,
  AppButton,
  AppConfirmDialog,
  AppErrorState,
  AppInsetGroup,
  AppListItem,
  AppLoadingState,
  AppPage,
  AppSegmentedButton,
  AppStatusBadge,
  AppSwitch,
  AppTopBar,
} from '../components/ui'
import { WorkspaceNotice } from '../components/workspace'
import {
  canEditOfferOvertimePreference,
  currentUserSummary,
  isAuthoritativeCurrentUserSummary,
  loadCurrentUserSummary,
} from '../utils/currentUser'
import { toPersianDigits } from '../constants/offerOvertimeCopy'
import { getStorageCacheSize } from '../composables/useStorageCacheMetrics'
import { isThemePreference, setThemePreference, themePreference } from '../composables/useTheme'
import { usePWAInstall } from '../utils/pwaInstall'
import {
  ANDROID_OPEN_CHROME_DESCRIPTION,
  ANDROID_OPEN_CHROME_TITLE,
  IOS_SAFARI_INSTALL_STEPS,
  IOS_SAFARI_NON_SAFARI_NOTICE,
  buildAndroidChromeIntentUrl,
  detectAndroidNonChrome,
  detectIosPlatform,
  detectIosSafari,
} from '../utils/pwaPlatform'
import { apiFetch, forceLogout } from '../utils/auth'
import { storeLocalLogoutReceipt, type LocalLogoutOutcome } from '../utils/localLogoutReceipt'
import { useNotificationStore } from '../stores/notifications'
import {
  enableWebPushNotifications,
  getWebPushStatus,
  type WebPushRuntimeState,
} from '../services/webPush'
import { vRipple } from '../directives/ripple'
import {
  openTelegramAccountLink,
  requestTelegramLink,
  TELEGRAM_LINK_REQUEST_FAILED_MESSAGE,
  TELEGRAM_LINK_UNAVAILABLE_MESSAGE,
} from '../services/telegramLink'
import TelegramConnectPanel from '../components/account/TelegramConnectPanel.vue'

const TERMINATE_SESSION_DETAIL = 'نشست با موفقیت پایان یافت'
const THEME_OPTIONS = [
  { key: 'system', label: 'سیستم' },
  { key: 'light', label: 'روشن' },
  { key: 'dark', label: 'تیره' },
]

const router = useRouter()
const notificationStore = useNotificationStore()
const { isInstalled, isInstallable, installApp } = usePWAInstall()
const telegramLinkBusy = ref(false)
const telegramLinkError = ref<string | null>(null)
const cachedAccountIdentity = currentUserSummary.value
const hasCachedAccountIdentity = Boolean(
  isAuthoritativeCurrentUserSummary(cachedAccountIdentity) &&
    (cachedAccountIdentity.customer_management_name?.trim() ||
      cachedAccountIdentity.full_name?.trim() ||
      cachedAccountIdentity.account_name?.trim()),
)
const identityState = ref<'loading' | 'ready' | 'stale' | 'error'>(
  hasCachedAccountIdentity ? 'stale' : 'loading',
)
const identityBusy = ref(false)

const pushState = ref<WebPushRuntimeState>('checking')
const isPushBusy = ref(false)
const pushActionMessage = ref('')
const storageSize = ref<string | null>(null)
const storageSizeState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const logoutDialogOpen = ref(false)
const logoutBusy = ref(false)
const logoutError = ref('')
const iosInstallGuideOpen = ref(false)
const chromeInstallGuideOpen = ref(false)

const isIOS = computed(() => detectIosPlatform())
const isIOSSafari = computed(() => detectIosSafari())
const isAndroidNonChrome = computed(() => detectAndroidNonChrome())
const chromeIntentUrl = computed(() =>
  typeof window !== 'undefined' ? buildAndroidChromeIntentUrl(window.location.href) : null,
)

const user = computed(() => currentUserSummary.value)
const displayName = computed(
  () =>
    user.value?.customer_management_name?.trim() ||
    user.value?.full_name?.trim() ||
    user.value?.account_name?.trim() ||
    '',
)
const userInitial = computed(() => displayName.value.charAt(0) || '?')
const hasIdentity = computed(
  () => isAuthoritativeCurrentUserSummary(user.value) && Boolean(displayName.value),
)
const isAccountant = computed(() => currentUserSummary.value?.is_accountant === true)
const isInactiveAccount = computed(() => user.value?.account_status === 'inactive')
const accountRestriction = computed<{ label: string; tone: 'danger' | 'warning' } | null>(() => {
  if (isInactiveAccount.value) return { label: 'حساب غیرفعال', tone: 'danger' }
  if (user.value?.global_web_locked_at) return { label: 'دسترسی محدود', tone: 'warning' }
  return null
})
const telegramConnected = computed(() => currentUserSummary.value?.telegram_linked === true)
const showTelegramConnectPanel = computed(
  () =>
    !isAccountant.value &&
    (currentUserSummary.value?.can_connect_telegram === true || telegramConnected.value),
)
const showOvertimeRow = computed(
  () => hasIdentity.value && canEditOfferOvertimePreference(user.value),
)
const overtimeSubtitle = computed(() => {
  const minutes = user.value?.offer_overtime_minutes
  if (typeof minutes !== 'number' || !Number.isFinite(minutes) || minutes <= 0) return 'غیرفعال'
  return `${toPersianDigits(minutes)} دقیقه`
})
const storageSubtitle = computed(() => {
  if (storageSizeState.value === 'ready' && storageSize.value) return storageSize.value
  if (storageSizeState.value === 'loading') return 'در حال محاسبه'
  return undefined
})
const unreadCount = computed(() => {
  const count = notificationStore.appUnreadCount
  return typeof count === 'number' && Number.isFinite(count) && count > 0 ? count : 0
})
const unreadBadgeLabel = computed(() => toPersianDigits(unreadCount.value))
const canInstallApp = computed(
  () => !isInstalled.value && (isIOS.value || isAndroidNonChrome.value || isInstallable.value),
)
const installRowDescription = computed(() =>
  isAndroidNonChrome.value
    ? 'برای نصب تک‌کلیکی، در Google Chrome باز کنید.'
    : 'روی صفحه اصلی بگذارید تا مثل یک برنامه باز شود.',
)

const pushStatusLabel = computed(() => {
  if (pushState.value === 'checking') return 'در حال بررسی'
  if (pushState.value === 'unsupported') return 'پشتیبانی نمی‌شود'
  if (pushState.value === 'insecure') return 'نیازمند HTTPS'
  if (pushState.value === 'server-disabled') return 'غیرفعال در سرور'
  if (pushState.value === 'permission-blocked') return 'مسدود در مرورگر'
  if (pushState.value === 'permission-default') return 'آماده فعال‌سازی'
  if (pushState.value === 'subscribed') return 'فعال'
  if (pushState.value === 'unsubscribed') return 'غیرفعال'
  return 'خطا'
})
const pushStatusTone = computed<'neutral' | 'success' | 'warning' | 'danger'>(() => {
  if (pushState.value === 'subscribed') return 'success'
  if (pushState.value === 'permission-default' || pushState.value === 'unsubscribed') return 'warning'
  if (pushState.value === 'checking') return 'neutral'
  return 'danger'
})
const canEnablePush = computed(
  () => pushState.value === 'permission-default' || pushState.value === 'unsubscribed',
)
const pushSwitchDisabled = computed(() => isPushBusy.value || !canEnablePush.value)
const pushStateDescription = computed(() => {
  if (pushState.value === 'checking') return 'وضعیت اعلان در همین مرورگر بررسی می‌شود.'
  if (pushState.value === 'unsupported') return 'این مرورگر یا دستگاه از اعلان مرورگر پشتیبانی نمی‌کند.'
  if (pushState.value === 'insecure') return 'فعال‌سازی اعلان مرورگر فقط در اتصال امن در دسترس است.'
  if (pushState.value === 'server-disabled') return 'اعلان مرورگر در حال حاضر از سمت سرویس فعال نیست.'
  if (pushState.value === 'permission-blocked') return 'اجازه اعلان در تنظیمات همین مرورگر مسدود است.'
  if (pushState.value === 'permission-default') return 'برای دریافت اعلان‌های مهم در همین مرورگر، اجازه نمایش اعلان را فعال کنید.'
  if (pushState.value === 'subscribed') return 'اعلان‌های این مرورگر فعال است.'
  if (pushState.value === 'unsubscribed') return 'این مرورگر اجازه اعلان دارد، اما اشتراک فعالی ندارد.'
  return 'وضعیت اعلان مرورگر مشخص نشد. دوباره بررسی کنید.'
})

function isExactTerminateReceipt(receipt: unknown): boolean {
  return (
    Boolean(receipt) &&
    typeof receipt === 'object' &&
    !Array.isArray(receipt) &&
    (receipt as Record<string, unknown>).detail === TERMINATE_SESSION_DETAIL
  )
}

async function connectTelegram() {
  if (telegramLinkBusy.value || telegramConnected.value) return
  telegramLinkBusy.value = true
  telegramLinkError.value = null
  try {
    const payload = await requestTelegramLink()
    if (openTelegramAccountLink(payload)) return
    telegramLinkError.value = TELEGRAM_LINK_UNAVAILABLE_MESSAGE
  } catch {
    telegramLinkError.value = TELEGRAM_LINK_REQUEST_FAILED_MESSAGE
  } finally {
    telegramLinkBusy.value = false
  }
}

async function refreshStorageSize() {
  if (storageSizeState.value === 'loading') return
  storageSizeState.value = 'loading'
  try {
    const size = await getStorageCacheSize()
    storageSize.value = toPersianDigits(size)
    storageSizeState.value = 'ready'
  } catch {
    // A failed measurement must never claim the device cache is empty.
    storageSize.value = null
    storageSizeState.value = 'error'
  }
}

async function refreshPushState() {
  pushActionMessage.value = ''
  pushState.value = 'checking'
  try {
    const status = await getWebPushStatus()
    pushState.value = status.state
  } catch {
    pushState.value = 'error'
  }
}

async function enablePush() {
  if (isPushBusy.value) return
  isPushBusy.value = true
  pushActionMessage.value = ''
  try {
    const status = await enableWebPushNotifications()
    pushState.value = status.state
    pushActionMessage.value = status.state === 'subscribed' ? 'فعال شد' : pushStatusLabel.value
  } catch {
    pushState.value = 'error'
    pushActionMessage.value = 'فعال‌سازی ناموفق بود'
  } finally {
    isPushBusy.value = false
  }
}

async function onPushToggle(value: boolean) {
  if (!value || isPushBusy.value || !canEnablePush.value) return
  await enablePush()
}

function onThemeSelect(value: string) {
  setThemePreference(isThemePreference(value) ? value : 'system')
}

async function onInstallSelect() {
  if (isIOS.value) {
    iosInstallGuideOpen.value = true
    return
  }
  if (isAndroidNonChrome.value) {
    chromeInstallGuideOpen.value = true
    return
  }
  await installApp()
}

function requestLogout() {
  if (logoutBusy.value) return
  logoutError.value = ''
  logoutDialogOpen.value = true
}

function cancelLogout() {
  if (logoutBusy.value) return
  logoutDialogOpen.value = false
  logoutError.value = ''
}

async function confirmLogout() {
  if (logoutBusy.value) return
  logoutBusy.value = true
  logoutError.value = ''
  let outcome: LocalLogoutOutcome = 'local-only'
  try {
    const response = await apiFetch('/api/sessions/active', { retryNetwork: false })
    const payload = response.ok ? await response.json().catch(() => null) : null
    const currentSession = Array.isArray(payload)
      ? payload.find(
          (session) => session && typeof session === 'object' && session.is_current === true,
        )
      : null
    const rawSessionId = currentSession?.id
    const sessionId =
      typeof rawSessionId === 'number' && Number.isFinite(rawSessionId)
        ? String(rawSessionId)
        : typeof rawSessionId === 'string' && rawSessionId.trim()
          ? rawSessionId.trim()
          : null
    if (sessionId) {
      const deletion = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE',
        retryNetwork: false,
      })
      const receipt = deletion.ok ? await deletion.json().catch(() => null) : null
      if (isExactTerminateReceipt(receipt)) outcome = 'server-confirmed'
    }
  } catch {
    // Local logout must finish even when server-side session cleanup is unavailable.
  } finally {
    logoutBusy.value = false
    logoutDialogOpen.value = false
    storeLocalLogoutReceipt(outcome)
    forceLogout()
  }
}

async function refreshIdentity() {
  if (identityBusy.value) return
  identityBusy.value = true
  if (!hasIdentity.value) identityState.value = 'loading'
  try {
    const result = await loadCurrentUserSummary({ force: true })
    if (
      !isAuthoritativeCurrentUserSummary(result.user) ||
      !(
        result.user.customer_management_name?.trim() ||
        result.user.full_name?.trim() ||
        result.user.account_name?.trim()
      )
    ) {
      identityState.value = 'error'
      return
    }
    identityState.value = result.state === 'stale' ? 'stale' : 'ready'
  } catch {
    identityState.value = hasIdentity.value ? 'stale' : 'error'
  } finally {
    identityBusy.value = false
  }
}

onMounted(() => {
  void refreshIdentity()
  void refreshStorageSize()
  void refreshPushState()
})

</script>

<template>
  <div class="ds-page account-hub-page">
    <AppPage>
      <AppTopBar class="account-top-bar" title="حساب" :sticky="false" />

      <AppLoadingState
        v-if="identityState === 'loading' && !hasIdentity"
        class="account-identity-loading"
        label="در حال دریافت اطلاعات حساب"
      />
      <AppErrorState
        v-else-if="identityState === 'error' && !hasIdentity"
        class="account-identity-error"
        title="حساب بارگذاری نشد"
        message="وضعیت و دسترسی‌های حساب تا پاسخ معتبر دریافت نشود نمایش داده نمی‌شود."
      >
        <template #actions>
          <AppButton
            type="button"
            class="account-identity-retry"
            :loading="identityBusy"
            @click="refreshIdentity"
            >تلاش دوباره</AppButton
          >
        </template>
      </AppErrorState>
      <template v-else-if="hasIdentity && user">
        <WorkspaceNotice
          v-if="identityState === 'stale'"
          class="account-identity-stale"
          tone="warning"
          title="اطلاعات حساب به‌روز نشد"
          message="نسخه ذخیره‌شده قبلی نمایش داده شده است."
        >
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            :loading="identityBusy"
            @click="refreshIdentity"
            >به‌روزرسانی</AppButton
          >
        </WorkspaceNotice>

        <AppInsetGroup class="account-section-card" title="پروفایل">
          <button
            v-ripple
            type="button"
            class="hub-action account-profile-row"
            :aria-label="`مشاهده پروفایل ${displayName}`"
            @click="router.push({ name: 'profile' })"
          >
            <span class="account-profile-row__avatar" aria-hidden="true">{{ userInitial }}</span>
            <span class="account-profile-row__copy">
              <strong>{{ displayName }}</strong>
              <AppStatusBadge
                v-if="accountRestriction"
                class="account-status-badge"
                :tone="accountRestriction.tone"
              >
                {{ accountRestriction.label }}
              </AppStatusBadge>
            </span>
            <ChevronLeft :size="18" aria-hidden="true" />
          </button>
        </AppInsetGroup>

        <AppInsetGroup class="account-section-card" title="معاملات و اتصالات">
          <AppListItem
            v-if="showOvertimeRow"
            class="hub-action"
            interactive
            title="وقت اضافه لفظ‌ها"
            :description="overtimeSubtitle"
            @select="router.push({ name: 'settings' })"
          >
            <template #leading>
              <Settings :size="20" />
            </template>
            <template #trailing>
              <ChevronLeft :size="18" aria-hidden="true" />
            </template>
          </AppListItem>

          <TelegramConnectPanel
            v-if="showTelegramConnectPanel"
            class="account-telegram-panel"
            :connected="telegramConnected"
            :loading="telegramLinkBusy"
            :error="telegramLinkError"
            @connect="connectTelegram"
          />

          <div class="account-theme-row">
            <span class="account-theme-row__label">
              <Palette :size="20" aria-hidden="true" />
              ظاهر برنامه
            </span>
            <AppSegmentedButton
              :model-value="themePreference"
              :options="THEME_OPTIONS"
              label="ظاهر برنامه"
              @update:model-value="onThemeSelect"
            />
          </div>

          <AppListItem
            v-if="canInstallApp"
            class="hub-action account-install-row"
            interactive
            title="نصب اپلیکیشن"
            :description="installRowDescription"
            @select="onInstallSelect"
          >
            <template #leading>
              <Download :size="20" />
            </template>
            <template #trailing>
              <ChevronLeft :size="18" aria-hidden="true" />
            </template>
          </AppListItem>
        </AppInsetGroup>

        <AppInsetGroup class="account-section-card" title="اعلان‌ها">
          <AppListItem
            class="hub-action"
            interactive
            title="اعلان‌ها"
            @select="router.push({ name: 'account-notifications' })"
          >
            <template #leading>
              <Bell :size="20" />
            </template>
            <template #trailing>
              <AppStatusBadge v-if="unreadCount > 0" class="account-unread-badge" tone="danger">
                {{ unreadBadgeLabel }}
              </AppStatusBadge>
              <ChevronLeft :size="18" aria-hidden="true" />
            </template>
          </AppListItem>

          <div class="account-push-row">
            <AppSwitch
              class="account-push-switch"
              :model-value="pushState === 'subscribed'"
              :disabled="pushSwitchDisabled"
              label="اعلان مرورگر"
              :description="pushStateDescription"
              @update:model-value="onPushToggle"
            />
            <div class="account-push-row__meta">
              <AppStatusBadge :tone="pushStatusTone">{{ pushStatusLabel }}</AppStatusBadge>
              <span class="account-push-row__device">فقط برای همین مرورگر.</span>
            </div>
            <AppButton
              v-if="pushState === 'error'"
              type="button"
              size="sm"
              variant="secondary"
              class="account-push-retry"
              :loading="isPushBusy"
              @click="refreshPushState"
            >
              <template #icon>
                <RefreshCw :size="16" />
              </template>
              بررسی دوباره
            </AppButton>
            <p
              v-if="pushActionMessage"
              class="account-push-row__message"
              role="status"
              aria-live="polite"
            >
              {{ pushActionMessage }}
            </p>
          </div>
        </AppInsetGroup>

        <AppInsetGroup class="account-section-card" title="امنیت و حافظه">
          <AppListItem
            v-if="!isAccountant"
            class="hub-action"
            interactive
            title="نشست‌های فعال"
            @select="router.push({ name: 'account-security' })"
          >
            <template #leading>
              <Smartphone :size="20" />
            </template>
            <template #trailing>
              <ChevronLeft :size="18" aria-hidden="true" />
            </template>
          </AppListItem>

          <AppListItem
            class="hub-action"
            interactive
            title="حافظه و داده‌ها"
            :description="storageSubtitle"
            @select="router.push({ name: 'account-storage' })"
          >
            <template #leading>
              <Database :size="20" />
            </template>
            <template #trailing>
              <ChevronLeft :size="18" aria-hidden="true" />
            </template>
          </AppListItem>

          <button
            v-if="!isAccountant"
            v-ripple
            type="button"
            class="hub-action account-logout-row"
            :disabled="logoutBusy"
            @click="requestLogout"
          >
            <LogOut :size="20" aria-hidden="true" />
            <span>خروج از این دستگاه</span>
          </button>
        </AppInsetGroup>
      </template>
    </AppPage>

    <AppConfirmDialog
      v-if="logoutDialogOpen"
      :open="logoutDialogOpen"
      title="خروج از حساب"
      message="از حساب روی این دستگاه خارج می‌شوید. نشست‌های دیگر تغییر نمی‌کنند."
      confirm-label="تأیید خروج"
      cancel-label="انصراف"
      tone="danger"
      :busy="logoutBusy"
      :error="logoutError || undefined"
      :confirm-disabled="logoutBusy"
      @cancel="cancelLogout"
      @confirm="confirmLogout"
    />

    <AppBottomSheet
      :open="iosInstallGuideOpen"
      title="نصب اپلیکیشن"
      close-label="بستن"
      panel-class="account-install-sheet"
      @close="iosInstallGuideOpen = false"
    >
      <p v-if="!isIOSSafari" class="account-install-notice" role="note">
        {{ IOS_SAFARI_NON_SAFARI_NOTICE }}
      </p>
      <ol class="account-install-steps">
        <li v-for="step in IOS_SAFARI_INSTALL_STEPS" :key="step.id">
          {{ step.text }}
        </li>
      </ol>
    </AppBottomSheet>

    <AppBottomSheet
      :open="chromeInstallGuideOpen"
      :title="ANDROID_OPEN_CHROME_TITLE"
      close-label="بستن"
      panel-class="account-install-chrome-sheet"
      @close="chromeInstallGuideOpen = false"
    >
      <p class="account-install-guide">
        {{ ANDROID_OPEN_CHROME_DESCRIPTION }}
      </p>
      <a
        v-if="chromeIntentUrl"
        :href="chromeIntentUrl"
        class="account-install-chrome-btn"
        data-test="account-pwa-open-chrome-btn"
      >
        باز کردن در Chrome
      </a>
    </AppBottomSheet>
  </div>
</template>


<style scoped>
.account-hub-page {
  /* Bottom navigation / desktop rail clearance is owned by `App.vue`. */
  min-width: 0;
}

.account-top-bar {
  margin-block-end: var(--ds-page-padding);
}

.account-identity-stale {
  margin-block-end: var(--ds-page-padding);
}

.account-section-card + .account-section-card {
  margin-top: var(--ds-page-padding);
}

.account-section-card :deep(.ui-list-item) {
  padding-inline: 0.25rem;
}

.account-section-card :deep(.ui-list-item__trailing) {
  color: var(--md-sys-color-on-surface-variant);
}

.account-profile-row {
  display: flex;
  width: 100%;
  min-height: var(--ds-native-row-min-height);
  align-items: center;
  gap: 0.75rem;
  padding: 0.6rem 0.85rem;
  border: 0;
  background: transparent;
  color: var(--md-sys-color-on-surface);
  font: inherit;
  text-align: start;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.account-profile-row__avatar {
  display: inline-flex;
  width: 44px;
  height: 44px;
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

.account-profile-row__copy {
  display: grid;
  flex: 1;
  gap: 0.25rem;
  min-width: 0;
}

.account-profile-row__copy strong {
  min-width: 0;
  overflow-wrap: anywhere;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
  line-height: 1.4;
}

.account-profile-row > svg {
  flex: 0 0 auto;
  color: var(--md-sys-color-on-surface-variant);
}

.account-status-badge {
  justify-self: start;
  font-size: var(--md-sys-typescale-label-small-size);
  line-height: 1.2;
}

.account-theme-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  padding: 0.7rem 0.85rem;
}

.account-theme-row:not(:last-child) {
  box-shadow: inset 0 -1px 0 var(--md-sys-color-outline-variant);
}

.account-theme-row__label {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
  font-weight: 600;
}

.account-theme-row__label svg {
  color: var(--md-sys-color-primary);
}

.account-push-row {
  display: grid;
  gap: 0.55rem;
  padding: 0.8rem 0.85rem;
}

.account-push-row__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.account-push-row__device {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
  line-height: 1.7;
}

.account-push-row__message {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-medium-size);
  line-height: 1.7;
}

.account-push-retry {
  justify-self: start;
}

.account-unread-badge {
  font-size: var(--md-sys-typescale-label-small-size);
}

.account-logout-row {
  display: flex;
  width: 100%;
  min-height: var(--ds-native-row-min-height);
  align-items: center;
  gap: 0.6rem;
  padding: 0.7rem 0.85rem;
  border: 0;
  background: transparent;
  color: var(--md-sys-color-error);
  font: inherit;
  font-weight: 700;
  text-align: start;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.account-logout-row:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.account-install-guide {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
  line-height: 1.9;
}

.account-install-notice {
  margin: 0 0 0.75rem;
  padding: 0.6rem 0.75rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: 1.7;
}

.account-install-steps {
  display: grid;
  gap: 0.6rem;
  margin: 0;
  padding-inline-start: 1.2rem;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
  line-height: 1.85;
}

.account-install-chrome-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  min-height: 48px;
  margin-top: 0.9rem;
  padding: 0.65rem 1rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  font-size: var(--md-sys-typescale-label-large-size);
  font-weight: 700;
  text-decoration: none;
}

.account-install-chrome-btn:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

@media (prefers-reduced-motion: reduce) {
  .account-profile-row,
  .account-logout-row {
    transition: none;
  }
}
</style>
