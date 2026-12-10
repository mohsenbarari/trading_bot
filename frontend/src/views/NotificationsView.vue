<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Bell, ChevronLeft, RefreshCw } from 'lucide-vue-next'
import {
  AppBackButton,
  AppButton,
  AppEmptyState,
  AppFilterChips,
  AppLoadingState,
  AppPage,
  AppTopBar,
} from '../components/ui'
import { useNotificationStore } from '../stores/notifications'
import {
  isForbiddenNotificationMetadataLabel,
  notificationMetadataSeparatorIndex,
  type NormalizedAppNotification,
} from '../types/notifications'
import { formatIranTime } from '../utils/iranTime'
import { getNotificationIconComponent } from '../utils/notificationUi'
import { validateIntendedRoute } from '../utils/authNavigation'
import { assertSuccessfulNavigation } from '../utils/navigationResult'
import { usePullToRefresh } from '../composables/usePullToRefresh'
import { useSafeBack } from '../composables/useSafeBack'
import { vRipple } from '../directives/ripple'

const router = useRouter()
const notificationStore = useNotificationStore()
const notificationsRoot = ref<InstanceType<typeof AppPage> | null>(null)
const pullScrollTarget = ref<HTMLElement | null>(null)
const activeCategory = ref<'trade' | 'management'>('trade')
const { goBack } = useSafeBack({ name: 'account' })

const tradeNotifications = computed(() => notificationStore.appNotifications.filter((notification) => notification.category === 'trade'))
const managementNotifications = computed(() => notificationStore.appNotifications.filter((notification) => notification.category !== 'trade'))
const activeCategoryNotifications = computed(() => (
  activeCategory.value === 'trade' ? tradeNotifications.value : managementNotifications.value
))
const hasNotifications = computed(() => notificationStore.appNotifications.length > 0)
const categoryOptions = computed(() => [
  {
    key: 'trade' as const,
    label: 'معاملات',
  },
  {
    key: 'management' as const,
    label: 'سایر',
  },
])
const filteredNotifications = computed(() => activeCategoryNotifications.value)
const hasInitialHistoryError = computed(() => (
  notificationStore.historyStatus === 'error' && !hasNotifications.value
))
const hasRetainedHistoryError = computed(() => (
  notificationStore.historyStatus === 'error' && hasNotifications.value
))
const hasConfirmedEmptyHistory = computed(() => (
  notificationStore.hasLoadedHistory
  && notificationStore.historyStatus === 'success'
  && !hasNotifications.value
))
const isHistoryBusy = computed(() => (
  notificationStore.isLoadingHistory || notificationStore.isRefreshingHistory
))
const { pullProgress, isPulling, isRefreshing } = usePullToRefresh({
  scrollElementRef: pullScrollTarget,
  disabled: isHistoryBusy,
  onRefresh: async () => {
    await notificationStore.openNotificationCenter()
  },
})

const formatTime = (ts: unknown) => {
  if (typeof ts === 'string' || typeof ts === 'number' || ts instanceof Date || ts == null) {
    return formatIranTime(ts)
  }
  return ''
}

type ParsedNotificationLine = {
  icon: string
  text: string
  label: string
  value: string
  isField: boolean
  isWide: boolean
}

const parseNotificationLine = (rawLine: string): ParsedNotificationLine | null => {
  const trimmed = rawLine.trim()
  if (!trimmed) return null

  // Filter implementation metadata before attempting to interpret a leading
  // token as an icon. Otherwise a line such as `route: /market` would treat
  // `route:` as the icon and expose the raw value as plain text.
  const rawColonIndex = notificationMetadataSeparatorIndex(trimmed)
  if (
    rawColonIndex !== -1 &&
    isForbiddenNotificationMetadataLabel(trimmed.slice(0, rawColonIndex))
  ) {
    return null
  }

  const iconMatch = trimmed.match(
    /^([\p{Extended_Pictographic}\p{Emoji_Presentation}\u200d\ufe0f]+)\s+(.*)$/u,
  )
  const icon = iconMatch?.[1] || ''
  const remainder = (iconMatch?.[2] || trimmed).trim()
  const colonIndex = notificationMetadataSeparatorIndex(remainder)

  if (colonIndex === -1) {
    return {
      icon,
      text: remainder,
      label: '',
      value: '',
      isField: false,
      isWide: true,
    }
  }

  const label = remainder.slice(0, colonIndex).trim()
  const value = remainder.slice(colonIndex + 1).trim()
  if (isForbiddenNotificationMetadataLabel(label)) return null
  const isWide = label === 'زمان معامله' || label === 'مسیر' || label === 'توضیحات'

  return {
    icon,
    text: '',
    label,
    value,
    isField: true,
    isWide,
  }
}

const getNotificationLines = (notification: NormalizedAppNotification): ParsedNotificationLine[] => {
  const body = notification.content || notification.body || ''
  return body
    .split(/[\r\n\u2028\u2029]+/u)
    .map(parseNotificationLine)
    .filter((line): line is ParsedNotificationLine => line !== null)
}

const shouldUseStructuredLines = (notification: NormalizedAppNotification): boolean => {
  const body = notification.content || notification.body || ''
  return /[\r\n\u2028\u2029]/u.test(body) || notification.category === 'trade'
}

async function retryHistory() {
  if (isHistoryBusy.value) return
  await notificationStore.openNotificationCenter()
}

function resolveNotificationRoute(notification: NormalizedAppNotification): string | null {
  const routePath = typeof notification.route === 'string' ? notification.route.trim() : ''
  const safePath = validateIntendedRoute({ fullPath: routePath })
  if (!safePath) return null

  try {
    const resolved = router.resolve(safePath)
    if (!resolved.matched.length || resolved.name === 'system-recovery') return null
    return validateIntendedRoute({ fullPath: resolved.fullPath })
  } catch {
    return null
  }
}

function canOpenNotificationRoute(notification: NormalizedAppNotification): boolean {
  return resolveNotificationRoute(notification) !== null
}

const openNotificationRoute = async (notification: NormalizedAppNotification) => {
  const routePath = resolveNotificationRoute(notification)
  if (!routePath) return
  try {
    assertSuccessfulNavigation(await router.push(routePath))
    if (router.currentRoute.value.name === 'system-recovery') {
      assertSuccessfulNavigation(await router.replace({ name: 'account-notifications' }))
    }
  } catch {
    // Keep the notification and its context visible when navigation fails.
  }
}

onMounted(async () => {
  pullScrollTarget.value =
    (notificationsRoot.value?.$el as HTMLElement | undefined)?.closest<HTMLElement>(
      '.app-route-scroll',
    ) ?? null
  await notificationStore.openNotificationCenter()
})
</script>

<template>
  <AppPage ref="notificationsRoot" narrow class="notifications-page">
    <div class="notifications-view">
      <AppTopBar class="notifications-top-bar" title="اعلان‌ها" subtitle="حساب">
        <template #leading>
          <AppBackButton
            class="notifications-return"
            label="بازگشت به حساب"
            text="حساب"
            @click="goBack"
          />
        </template>
      </AppTopBar>

      <div
        v-if="isPulling || isRefreshing"
        class="notifications-pull-indicator"
        :class="{ 'is-ready': !isRefreshing && pullProgress >= 1 }"
        role="status"
        aria-live="polite"
        :style="{ '--pull-progress': pullProgress }"
      >
        <RefreshCw :size="16" :class="{ 'is-spinning': isRefreshing }" aria-hidden="true" />
        <span>{{
          isRefreshing
            ? 'در حال به‌روزرسانی اعلان‌ها'
            : pullProgress >= 1
              ? 'برای به‌روزرسانی رها کنید'
              : 'برای به‌روزرسانی به پایین بکشید'
        }}</span>
      </div>

      <div class="notifications-topbar" aria-label="دسته‌بندی مرکز اعلان‌ها">
        <AppFilterChips
          v-model="activeCategory"
          class="notification-category-tabs"
          label="دسته‌بندی اعلان‌ها"
          id-prefix="notifications-category"
          focus-selection-on-keyboard
          :options="categoryOptions"
        />
      </div>

      <div class="content">
        <div
          :id="`notifications-category-${activeCategory}-panel`"
          class="notification-category-panel"
          role="tabpanel"
          :aria-labelledby="`notifications-category-${activeCategory}-tab`"
        >
          <AppLoadingState
            v-if="notificationStore.isLoadingHistory && !hasNotifications"
            class="ds-loading-state"
            label="در حال دریافت اعلان‌ها"
          />

          <AppEmptyState
            v-else-if="hasInitialHistoryError"
            class="notification-history-error"
            title="اعلان‌ها دریافت نشدند"
            message="دریافت اعلان‌ها انجام نشد. دوباره تلاش کنید."
            tone="danger"
            role="alert"
          >
            <template #icon>
              <Bell :size="48" />
            </template>
            <template #actions>
              <AppButton
                class="notification-history-retry"
                size="sm"
                :loading="isHistoryBusy"
                @click="retryHistory"
              >
                <template #icon>
                  <RefreshCw :size="16" />
                </template>
                تلاش دوباره
              </AppButton>
            </template>
          </AppEmptyState>

          <AppEmptyState
            v-else-if="hasConfirmedEmptyHistory"
            title="هیچ اعلانی یافت نشد"
            message="در آخرین اعلان‌های دریافت‌شده موردی برای نمایش وجود ندارد."
            tone="info"
            role="status"
          >
            <template #icon>
              <Bell :size="48" />
            </template>
          </AppEmptyState>

          <section
            v-else-if="hasNotifications"
            class="notifications-section"
          >
            <div
              v-if="notificationStore.isRefreshingHistory"
              class="notification-history-feedback is-refreshing"
              role="status"
              aria-live="polite"
            >
              <span>در حال به‌روزرسانی اعلان‌ها</span>
            </div>

            <div
              v-else-if="hasRetainedHistoryError"
              class="notification-history-feedback is-error"
              role="alert"
            >
              <span>به‌روزرسانی اعلان‌ها انجام نشد؛ موارد قبلی همچنان نمایش داده می‌شوند.</span>
              <AppButton
                class="notification-history-retry"
                variant="ghost"
                size="sm"
                :loading="isHistoryBusy"
                @click="retryHistory"
              >
                <template #icon>
                  <RefreshCw :size="16" />
                </template>
                تلاش دوباره
              </AppButton>
            </div>

            <AppEmptyState
              v-if="filteredNotifications.length === 0"
              class="notification-filter-empty"
              title="اعلانی در این فیلتر وجود ندارد"
              :message="activeCategory === 'trade' ? 'اعلان معاملاتی برای نمایش وجود ندارد.' : 'اعلانی در دسته سایر برای نمایش وجود ندارد.'"
              tone="neutral"
              role="status"
            >
              <template #icon>
                <Bell :size="40" />
              </template>
            </AppEmptyState>

            <div v-else class="notifications-list">
              <template v-for="notif in filteredNotifications" :key="notif.id">
                <button
                  v-if="canOpenNotificationRoute(notif)"
                  v-ripple
                  type="button"
                  class="notif-item"
                  :class="[
                    `type-${notif.level || 'info'}`,
                    `category-${notif.category || 'system'}`,
                    { 'is-unread': !notif.is_read },
                  ]"
                  :aria-label="`باز کردن اعلان ${notif.title || 'اعلان جدید'}`"
                  @click="openNotificationRoute(notif)"
                >
              <div class="notif-main">
                <div class="notif-icon">
                  <component :is="getNotificationIconComponent(notif)" :size="20" />
                  <div v-if="!notif.is_read" class="unread-dot"></div>
                </div>

                <div class="notif-body">
                  <div v-if="notif.category !== 'trade'" class="notif-meta-row">
                    <h3 class="notif-title">{{ notif.title || 'اعلان جدید' }}</h3>
                  </div>

                  <div
                    v-if="shouldUseStructuredLines(notif)"
                    class="notif-lines"
                    :class="{ 'is-trade-lines': notif.category === 'trade' }"
                  >
                    <div
                      v-for="(line, lineIndex) in getNotificationLines(notif)"
                      :key="`${notif.id}-line-${lineIndex}`"
                      class="notif-line"
                      :class="[
                        line.isField ? 'notif-line-field' : 'notif-line-plain',
                        { 'notif-line-wide': line.isWide },
                      ]"
                    >
                      <span v-if="line.icon" class="notif-line-icon" aria-hidden="true">{{ line.icon }}</span>
                      <template v-if="line.isField">
                        <span class="notif-line-label">{{ line.label }}</span>
                        <span class="notif-line-separator">:</span>
                        <bdi class="notif-line-value">{{ line.value }}</bdi>
                      </template>
                      <bdi v-else class="notif-line-text">{{ line.text }}</bdi>
                    </div>
                  </div>

                  <p v-else class="notif-text">{{ notif.content || notif.body }}</p>
                  <span class="notif-time">{{ formatTime(notif.created_at || notif.client_received_at) }}</span>
                </div>

                  <span class="notif-route-affordance" aria-hidden="true">
                    <ChevronLeft :size="20" />
                  </span>
                </div>
                </button>

                <article
                  v-else
                  class="notif-item"
                  :class="[
                    `type-${notif.level || 'info'}`,
                    `category-${notif.category || 'system'}`,
                    { 'is-unread': !notif.is_read },
                  ]"
                >
              <div class="notif-main">
                <div class="notif-icon">
                  <component :is="getNotificationIconComponent(notif)" :size="20" />
                  <div v-if="!notif.is_read" class="unread-dot"></div>
                </div>

                <div class="notif-body">
                  <div v-if="notif.category !== 'trade'" class="notif-meta-row">
                    <h3 class="notif-title">{{ notif.title || 'اعلان جدید' }}</h3>
                  </div>

                  <div
                    v-if="shouldUseStructuredLines(notif)"
                    class="notif-lines"
                    :class="{ 'is-trade-lines': notif.category === 'trade' }"
                  >
                    <div
                      v-for="(line, lineIndex) in getNotificationLines(notif)"
                      :key="`${notif.id}-line-${lineIndex}`"
                      class="notif-line"
                      :class="[
                        line.isField ? 'notif-line-field' : 'notif-line-plain',
                        { 'notif-line-wide': line.isWide },
                      ]"
                    >
                      <span v-if="line.icon" class="notif-line-icon" aria-hidden="true">{{ line.icon }}</span>
                      <template v-if="line.isField">
                        <span class="notif-line-label">{{ line.label }}</span>
                        <span class="notif-line-separator">:</span>
                        <bdi class="notif-line-value">{{ line.value }}</bdi>
                      </template>
                      <bdi v-else class="notif-line-text">{{ line.text }}</bdi>
                    </div>
                  </div>

                  <p v-else class="notif-text">{{ notif.content || notif.body }}</p>
                  <span class="notif-time">{{ formatTime(notif.created_at || notif.client_received_at) }}</span>
                </div>

                </div>
                </article>
              </template>
            </div>
          </section>
        </div>
      </div>
    </div>
  </AppPage>
</template>

<style scoped>
.notifications-view {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  min-width: 0;
  min-height: 100%;
}

.notifications-top-bar {
  margin-block-end: 0.35rem;
}

.notifications-return {
  white-space: nowrap;
}

.notifications-topbar {
  display: block;
  min-width: 0;
}

.notifications-pull-indicator {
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

.notifications-pull-indicator.is-ready {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.notifications-pull-indicator svg {
  opacity: calc(0.45 + (var(--pull-progress, 0) * 0.55));
  transform: rotate(calc(var(--pull-progress, 0) * 180deg));
}

.notifications-pull-indicator .is-spinning {
  opacity: 1;
  animation: notifications-pull-spin 0.9s linear infinite;
}

@keyframes notifications-pull-spin {
  to {
    transform: rotate(360deg);
  }
}

.content {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  min-width: 0;
}

.notification-category-tabs {
  min-width: 0;
  margin-bottom: 0;
}

.notification-category-tabs :deep(.ui-filter-chips) {
  width: 100%;
}

.notification-category-tabs :deep(.ui-filter-chip) {
  min-width: 0;
  white-space: nowrap;
}

.notifications-section {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  min-width: 0;
}

.notification-history-feedback {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  min-height: var(--ds-touch-target);
  padding: 0.55rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.notification-history-feedback.is-refreshing {
  background: var(--md-sys-color-surface-container-low);
}

.notification-history-feedback.is-error {
  border-color: var(--md-sys-color-error);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
}

.notification-history-retry {
  flex: 0 0 auto;
}

.notif-item:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 34%, transparent);
  outline-offset: 3px;
}

.notifications-list {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
  background: var(--md-sys-color-surface-container-lowest);
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  overflow: hidden;
}

.notif-item {
  position: relative;
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
  min-height: var(--ds-native-row-min-height, 48px);
  padding: 0.85rem 1rem;
  background: transparent;
  border-radius: 0;
  border: 0;
  box-shadow: inset 0 -1px 0 var(--md-sys-color-outline-variant);
  color: var(--md-sys-color-on-surface);
  font: inherit;
  text-align: start;
}

.notifications-list > .notif-item:last-child {
  box-shadow: none;
}

.notif-item:is(button) {
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.notif-item.is-unread {
  background: color-mix(
    in srgb,
    var(--md-sys-color-primary-container) 32%,
    var(--md-sys-color-surface-container-lowest) 68%
  );
}

.notif-item.category-trade {
  gap: 0.55rem;
  padding: 0.8rem 0.9rem;
}

.notif-main {
  display: flex;
  gap: 0.75rem;
  min-width: 0;
}

.notif-item.category-trade .notif-main {
  gap: 0.7rem;
}

.notif-icon {
  position: relative;
  width: 40px;
  height: 40px;
  background: var(--md-sys-color-surface-container);
  border-radius: var(--md-sys-shape-corner-medium);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--md-sys-color-primary);
}

.type-info .notif-icon {
  color: var(--md-ext-color-on-info-container);
  background: var(--md-ext-color-info-container);
}

.type-success .notif-icon {
  color: var(--md-ext-color-on-success-container);
  background: var(--md-ext-color-success-container);
}

.type-warning .notif-icon {
  color: var(--md-ext-color-on-warning-container);
  background: var(--md-ext-color-warning-container);
}

.type-error .notif-icon {
  color: var(--md-sys-color-on-error-container);
  background: var(--md-sys-color-error-container);
}

.notif-item.category-trade .notif-icon {
  width: 38px;
  height: 38px;
  border-radius: var(--md-sys-shape-corner-medium);
}

.unread-dot {
  position: absolute;
  top: -4px;
  inset-inline-end: -4px;
  width: 10px;
  height: 10px;
  background: var(--md-sys-color-error);
  border-radius: var(--md-sys-shape-corner-full);
  border: 2px solid var(--md-sys-color-surface-container-lowest);
}

.notif-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  min-width: 0;
}

.notif-route-affordance {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  color: var(--md-sys-color-on-surface-variant);
  pointer-events: none;
}

.notif-item.category-trade .notif-body {
  gap: 0.25rem;
}

.notif-meta-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem;
}

.notif-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
}

.notif-title {
  margin: 0;
  font-size: var(--md-sys-typescale-title-small-size);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
  overflow-wrap: anywhere;
}

.notif-text {
  margin: 0;
  font-size: var(--md-sys-typescale-body-small-size);
  color: var(--md-sys-color-on-surface-variant);
  line-height: 1.6;
  overflow-wrap: anywhere;
  white-space: pre-line;
  unicode-bidi: plaintext;
}

.notif-lines {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
}

.notif-lines.is-trade-lines {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.35rem;
  align-items: start;
}

.notif-item.category-trade .notif-lines.is-trade-lines {
  gap: 0.28rem 0.35rem;
}

.notif-line {
  display: flex;
  align-items: flex-start;
  gap: 0.35rem;
  min-width: 0;
  unicode-bidi: plaintext;
}

.notif-line-field {
  display: grid;
  grid-template-columns: auto auto auto minmax(0, 1fr);
  align-items: baseline;
  padding: 0.32rem 0.5rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container);
  border: 1px solid var(--md-sys-color-outline-variant);
}

.notif-item.category-trade .notif-line-field {
  padding: 0.24rem 0.42rem;
  border-radius: var(--md-sys-shape-corner-small);
}

.notif-line-plain {
  font-size: var(--md-sys-typescale-body-small-size);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
}

.notif-lines.is-trade-lines .notif-line-field {
  background: color-mix(
    in srgb,
    var(--md-sys-color-surface-container) 88%,
    var(--md-sys-color-primary-container) 12%
  );
}

.notif-lines.is-trade-lines .notif-line-plain,
.notif-lines.is-trade-lines .notif-line-wide {
  grid-column: 1 / -1;
}

.notif-lines.is-trade-lines .notif-line-plain {
  padding-bottom: 0.18rem;
  margin-bottom: 0.02rem;
  border-bottom: 1px dashed var(--md-sys-color-outline-variant);
}

.notif-line-icon {
  flex: 0 0 auto;
  line-height: 1.4;
}

.notif-line-label {
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
  overflow-wrap: anywhere;
}

.notif-line-separator {
  color: var(--md-sys-color-on-surface-variant);
  font-weight: 700;
}

.notif-line-value,
.notif-line-text {
  min-width: 0;
  line-height: 1.5;
  color: var(--md-sys-color-on-surface-variant);
  overflow-wrap: anywhere;
}

.notif-line-value {
  font-size: var(--md-sys-typescale-label-small-size);
}

.notif-line-text {
  font-size: var(--md-sys-typescale-body-small-size);
  color: var(--md-sys-color-on-surface);
}

.notif-item.category-trade .notif-line-label,
.notif-item.category-trade .notif-line-value {
  font-size: var(--md-sys-typescale-label-small-size);
}

.notif-item.category-trade .notif-line-text {
  font-size: var(--md-sys-typescale-body-small-size);
}

.notif-time {
  align-self: flex-start;
  margin-top: 0.15rem;
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 500;
  color: var(--md-sys-color-on-surface-variant);
}

.notif-item.category-trade .notif-time {
  margin-top: 0;
}

@media (max-width: 640px) {
  .notif-item {
    padding: 0.8rem;
  }

  .notif-item.category-trade {
    padding: 0.72rem 0.78rem;
  }

  .notif-main {
    gap: 0.75rem;
  }

  .notif-meta-row {
    flex-direction: column;
  }

  .notif-lines.is-trade-lines {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (prefers-reduced-motion: reduce) {
  .notifications-pull-indicator {
    transition: none;
  }

  .notifications-pull-indicator .is-spinning {
    animation: none;
  }
}
</style>
