<script setup lang="ts">
import { computed } from 'vue'
import {
  ClipboardList,
  Coins,
  Copy,
  MessageSquareText,
  Settings,
  Users,
} from 'lucide-vue-next'
import { AppButton, AppStatusBadge } from '../ui'
import type { BrokerStorefront } from '../../services/brokerStorefrontApi'

const props = defineProps<{
  storefront: BrokerStorefront
  baseDomain: string
  pendingOrdersCount: number
  commoditiesTotal: number
  commoditiesEnabled: number
  chatUnreadCount: number
  tradingBusy: boolean
}>()

const emit = defineEmits<{
  navigate: [tab: string, options?: { filter?: string; openCreate?: boolean }]
  'open-invite': []
  'toggle-trading': [value: boolean]
  'copy-link': []
}>()

const completedSteps = computed(
  () =>
    1 +
    (props.commoditiesTotal > 0 ? 1 : 0) +
    (props.storefront.active_customer_count > 0 ? 1 : 0) +
    (props.storefront.is_trading_open ? 1 : 0),
)

const percentComplete = computed(() =>
  Math.max(0, Math.min(100, Math.round((completedSteps.value / 4) * 100))),
)

const WEEKDAY_LABELS: Record<string, string> = {
  sat: 'شنبه',
  sun: 'یکشنبه',
  mon: 'دوشنبه',
  tue: 'سه‌شنبه',
  wed: 'چهارشنبه',
  thu: 'پنج‌شنبه',
  fri: 'جمعه',
}

const scheduleDaysLabel = computed(() => {
  const tokens = (props.storefront.trading_days || '')
    .split(',')
    .map((token) => token.trim().toLowerCase())
    .filter(Boolean)
  return tokens.map((token) => WEEKDAY_LABELS[token] ?? token).join('، ')
})

const scheduleHoursLabel = computed(() => {
  const open = props.storefront.trading_open_time
  const close = props.storefront.trading_close_time
  if (!open || !close) return ''
  return `${open} تا ${close}`
})

const settlementCalendar = computed(() => props.storefront.settlement_calendar ?? null)
const cashCutoffLabel = computed(
  () => props.storefront.cash_cutoff_time || settlementCalendar.value?.cash_cutoff_time || '',
)

const scheduleStatusLabel = computed(() => {
  if (!props.storefront.trading_schedule_enabled) return ''
  if (props.storefront.is_trading_open && !props.storefront.effective_trading_open) {
    return props.storefront.trading_status?.reason_label_fa || 'خارج از برنامه'
  }
  return ''
})

const showChecklist = computed(
  () =>
    props.commoditiesTotal === 0 ||
    props.storefront.active_customer_count === 0 ||
    !props.storefront.is_trading_open,
)

const approvalLabel = computed(() =>
  props.storefront.order_approval_mode === 'manual_approval' ? 'تأیید دستی بنکدار' : 'تأیید خودکار',
)

const lockLabel = computed(() =>
  props.storefront.subdomain_locked ? 'قفل به‌دلیل وجود مشتری' : 'قابل تغییر',
)

function goToOrders() {
  emit('navigate', 'orders', {
    filter: props.pendingOrdersCount > 0 ? 'pending' : 'all',
  })
}
</script>

<template>
  <div class="broker-overview" data-testid="storefront-overview">
    <section
      v-if="showChecklist"
      class="broker-overview__card broker-overview__checklist"
      data-testid="storefront-checklist"
    >
      <header class="broker-overview__card-head">
        <h3>چک‌لیست شروع سریع ({{ completedSteps.toLocaleString('fa-IR') }} از ۴)</h3>
        <span class="broker-overview__pct">
          {{ percentComplete.toLocaleString('fa-IR') }}٪
        </span>
      </header>

      <ol class="broker-overview__steps">
        <li>
          <div class="broker-overview__step is-done">
            <span class="broker-overview__step-title">
              ✓ ثبت ساب‌دامنه {{ storefront.subdomain }}.{{ baseDomain }}
            </span>
            <span class="broker-overview__step-status">تکمیل شد</span>
          </div>
        </li>

        <li>
          <button
            v-if="commoditiesTotal === 0"
            type="button"
            class="broker-overview__step is-action"
            data-testid="checklist-add-commodity"
            @click="emit('navigate', 'commodities', { openCreate: true })"
          >
            <span class="broker-overview__step-title">۲. افزودن کالا و قیمت‌گذاری</span>
            <span class="broker-overview__step-action">افزودن کالا ←</span>
          </button>
          <div v-else class="broker-overview__step is-done">
            <span class="broker-overview__step-title">✓ افزودن کالا و قیمت‌گذاری</span>
            <span class="broker-overview__step-status">تکمیل شد</span>
          </div>
        </li>

        <li>
          <button
            v-if="storefront.active_customer_count === 0"
            type="button"
            class="broker-overview__step is-action"
            data-testid="checklist-invite-customer"
            @click="emit('open-invite')"
          >
            <span class="broker-overview__step-title">۳. دعوت نخستین مشتری</span>
            <span class="broker-overview__step-action">+ دعوت مشتری ←</span>
          </button>
          <div v-else class="broker-overview__step is-done">
            <span class="broker-overview__step-title">✓ دعوت نخستین مشتری</span>
            <span class="broker-overview__step-status">تکمیل شد</span>
          </div>
        </li>

        <li>
          <button
            v-if="!storefront.is_trading_open"
            type="button"
            class="broker-overview__step is-action"
            :disabled="tradingBusy"
            data-testid="checklist-open-trading"
            @click="emit('toggle-trading', true)"
          >
            <span class="broker-overview__step-title">۴. باز کردن معاملات و ارسال لینک</span>
            <span class="broker-overview__step-action">باز کردن ←</span>
          </button>
          <div v-else class="broker-overview__step is-done">
            <span class="broker-overview__step-title">✓ باز کردن معاملات و ارسال لینک</span>
            <span class="broker-overview__step-status">تکمیل شد</span>
          </div>
        </li>
      </ol>
    </section>

    <div class="broker-overview__kpis">
      <button
        type="button"
        class="broker-overview__kpi"
        :class="{ 'broker-overview__kpi--alert': pendingOrdersCount > 0 }"
        data-testid="overview-kpi-orders"
        @click="goToOrders"
      >
        <span class="broker-overview__kpi-head">
          <span class="broker-overview__kpi-label">سفارش در انتظار</span>
          <ClipboardList :size="16" aria-hidden="true" />
        </span>
        <strong class="broker-overview__kpi-value">
          {{ pendingOrdersCount.toLocaleString('fa-IR') }}
        </strong>
      </button>
      <button
        type="button"
        class="broker-overview__kpi"
        data-testid="overview-kpi-customers"
        @click="emit('navigate', 'customers')"
      >
        <span class="broker-overview__kpi-head">
          <span class="broker-overview__kpi-label">مشتریان فعال</span>
          <Users :size="16" aria-hidden="true" />
        </span>
        <strong class="broker-overview__kpi-value">
          {{ storefront.active_customer_count.toLocaleString('fa-IR') }}
        </strong>
      </button>
      <button
        type="button"
        class="broker-overview__kpi"
        data-testid="overview-kpi-commodities"
        @click="emit('navigate', 'commodities')"
      >
        <span class="broker-overview__kpi-head">
          <span class="broker-overview__kpi-label">کالاهای روی تابلو</span>
          <Coins :size="16" aria-hidden="true" />
        </span>
        <strong class="broker-overview__kpi-value">
          {{ commoditiesEnabled.toLocaleString('fa-IR') }} از
          {{ commoditiesTotal.toLocaleString('fa-IR') }}
        </strong>
      </button>
      <button
        type="button"
        class="broker-overview__kpi"
        :class="{ 'broker-overview__kpi--info': chatUnreadCount > 0 }"
        data-testid="overview-kpi-chat"
        @click="emit('navigate', 'chat')"
      >
        <span class="broker-overview__kpi-head">
          <span class="broker-overview__kpi-label">فیش و پیام جدید</span>
          <MessageSquareText :size="16" aria-hidden="true" />
        </span>
        <strong class="broker-overview__kpi-value">
          {{ chatUnreadCount.toLocaleString('fa-IR') }}
        </strong>
      </button>
    </div>

    <section class="broker-overview__card broker-overview__identity">
      <header class="broker-overview__card-head">
        <h3>وب‌اپ اختصاصی</h3>
        <AppStatusBadge :tone="storefront.subdomain_locked ? 'warning' : 'neutral'">
          {{ lockLabel }}
        </AppStatusBadge>
      </header>

      <a
        class="broker-overview__url"
        :href="storefront.full_url"
        target="_blank"
        rel="noopener noreferrer"
        dir="ltr"
      >
        {{ storefront.full_url }}
      </a>

      <dl class="broker-overview__rules">
        <div>
          <dt>حالت تأیید سفارش</dt>
          <dd>{{ approvalLabel }}</dd>
        </div>
        <div>
          <dt>مهلت تأیید سفارش</dt>
          <dd>{{ storefront.order_timeout_seconds.toLocaleString('fa-IR') }} ثانیه</dd>
        </div>
        <div v-if="storefront.trading_schedule_enabled && scheduleHoursLabel">
          <dt>ساعت معاملات</dt>
          <dd dir="ltr">{{ scheduleHoursLabel }}</dd>
        </div>
        <div v-if="storefront.trading_schedule_enabled && scheduleDaysLabel">
          <dt>روزهای معاملات</dt>
          <dd>{{ scheduleDaysLabel }}</dd>
        </div>
        <div v-if="scheduleStatusLabel">
          <dt>وضعیت زمان‌بندی</dt>
          <dd>{{ scheduleStatusLabel }}</dd>
        </div>
        <div v-if="settlementCalendar?.effective_tomorrow?.label">
          <dt>تسویه فردا</dt>
          <dd>{{ settlementCalendar.effective_tomorrow.label }}</dd>
        </div>
        <div v-if="settlementCalendar?.effective_day_after?.label">
          <dt>تسویه پس‌فردا</dt>
          <dd>{{ settlementCalendar.effective_day_after.label }}</dd>
        </div>
        <div v-if="cashCutoffLabel">
          <dt>پایان ردیف نقد</dt>
          <dd dir="ltr">{{ cashCutoffLabel }}</dd>
        </div>
      </dl>

      <div class="broker-overview__actions">
        <AppButton type="button" variant="secondary" @click="emit('copy-link')">
          <template #icon><Copy :size="16" /></template>
          کپی لینک
        </AppButton>
        <AppButton
          type="button"
          variant="tonal"
          data-testid="overview-open-branding"
          @click="emit('navigate', 'branding')"
        >
          <template #icon><Settings :size="16" /></template>
          ویرایش برند و تنظیمات
        </AppButton>
      </div>
    </section>
  </div>
</template>

<style scoped>
.broker-overview {
  display: flex;
  flex-direction: column;
  gap: 0.7rem;
  min-inline-size: 0;
}

.broker-overview__card {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  padding: 0.8rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-overview__checklist {
  gap: 0.5rem;
  padding: 0.75rem;
  background: var(--md-sys-color-surface-container-low);
}

.broker-overview__card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.broker-overview__card-head h3 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
  line-height: var(--md-sys-typescale-title-small-line);
}

.broker-overview__pct {
  display: inline-flex;
  align-items: center;
  padding: 0.1rem 0.55rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 700;
  white-space: nowrap;
}

.broker-overview__steps {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-overview__step {
  display: flex;
  inline-size: 100%;
  min-inline-size: 0;
  min-block-size: 42px;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  padding: 0.5rem 0.7rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-on-surface);
  font-family: inherit;
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  text-align: start;
}

.broker-overview__step.is-action {
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.broker-overview__step.is-action:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 1px;
}

.broker-overview__step.is-action:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.broker-overview__step.is-done {
  opacity: 0.72;
}

.broker-overview__step-title {
  min-inline-size: 0;
  overflow: hidden;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.broker-overview__step.is-done .broker-overview__step-title {
  font-weight: 500;
  text-decoration: line-through;
}

.broker-overview__step-status {
  flex: 0 0 auto;
  color: var(--md-ext-color-success);
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 600;
  white-space: nowrap;
}

.broker-overview__step-action {
  flex: 0 0 auto;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 700;
  white-space: nowrap;
}

.broker-overview__kpis {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.5rem;
}

.broker-overview__kpi {
  display: flex;
  min-inline-size: 0;
  min-block-size: 74px;
  flex-direction: column;
  align-items: stretch;
  justify-content: space-between;
  gap: 0.3rem;
  padding: 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-on-surface);
  font-family: inherit;
  text-align: start;
  cursor: pointer;
  touch-action: manipulation;
}

.broker-overview__kpi:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 1px;
}

.broker-overview__kpi-head {
  display: flex;
  min-inline-size: 0;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  color: var(--md-sys-color-on-surface-variant);
}

.broker-overview__kpi-label {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
}

.broker-overview__kpi-value {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-large-size);
  line-height: 1.2;
  font-weight: 700;
}

.broker-overview__kpi--alert {
  border-color: var(--md-sys-color-error);
  background: var(--md-sys-color-error-container);
}

.broker-overview__kpi--alert .broker-overview__kpi-head,
.broker-overview__kpi--alert .broker-overview__kpi-label,
.broker-overview__kpi--alert .broker-overview__kpi-value {
  color: var(--md-sys-color-on-error-container);
}

.broker-overview__kpi--info {
  border-color: var(--md-ext-color-info);
  background: var(--md-ext-color-info-container);
}

.broker-overview__kpi--info .broker-overview__kpi-head,
.broker-overview__kpi--info .broker-overview__kpi-label,
.broker-overview__kpi--info .broker-overview__kpi-value {
  color: var(--md-ext-color-on-info-container);
}

.broker-overview__url {
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-medium-size);
  overflow-wrap: anywhere;
  min-block-size: 44px;
  display: inline-flex;
  align-items: center;
}

.broker-overview__rules {
  display: flex;
  flex-wrap: wrap;
  gap: 0.65rem 1.5rem;
  margin: 0;
}

.broker-overview__rules div {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-overview__rules dt {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__rules dd {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-overview__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

@media (min-width: 960px) {
  .broker-overview__kpis {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
</style>

