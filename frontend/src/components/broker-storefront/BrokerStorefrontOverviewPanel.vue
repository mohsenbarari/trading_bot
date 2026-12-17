<script setup lang="ts">
import { computed } from 'vue'
import { Copy, Settings } from 'lucide-vue-next'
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
        <h3>راه‌اندازی سریع وب‌اپ</h3>
        <AppStatusBadge tone="info">
          {{ completedSteps.toLocaleString('fa-IR') }} از ۴ انجام شده
        </AppStatusBadge>
      </header>

      <ol class="broker-overview__steps">
        <li class="broker-overview__step is-done">
          <span class="broker-overview__step-mark" aria-hidden="true">✓</span>
          <div class="broker-overview__step-copy">
            <strong>ثبت ساب‌دامنه</strong>
            <span dir="ltr">{{ storefront.subdomain }}.{{ baseDomain }}</span>
          </div>
        </li>

        <li class="broker-overview__step" :class="{ 'is-done': commoditiesTotal > 0 }">
          <span class="broker-overview__step-mark" aria-hidden="true">
            {{ commoditiesTotal > 0 ? '✓' : '۲' }}
          </span>
          <div class="broker-overview__step-copy">
            <strong>افزودن کالا و قیمت‌گذاری</strong>
            <AppButton
              v-if="commoditiesTotal === 0"
              type="button"
              size="sm"
              data-testid="checklist-add-commodity"
              @click="emit('navigate', 'commodities', { openCreate: true })"
            >
              افزودن کالا
            </AppButton>
          </div>
        </li>

        <li
          class="broker-overview__step"
          :class="{ 'is-done': storefront.active_customer_count > 0 }"
        >
          <span class="broker-overview__step-mark" aria-hidden="true">
            {{ storefront.active_customer_count > 0 ? '✓' : '۳' }}
          </span>
          <div class="broker-overview__step-copy">
            <strong>دعوت نخستین مشتری</strong>
            <AppButton
              v-if="storefront.active_customer_count === 0"
              type="button"
              size="sm"
              data-testid="checklist-invite-customer"
              @click="emit('open-invite')"
            >
              دعوت مشتری
            </AppButton>
          </div>
        </li>

        <li class="broker-overview__step" :class="{ 'is-done': storefront.is_trading_open }">
          <span class="broker-overview__step-mark" aria-hidden="true">
            {{ storefront.is_trading_open ? '✓' : '۴' }}
          </span>
          <div class="broker-overview__step-copy">
            <strong>باز کردن معاملات و ارسال لینک</strong>
            <AppButton
              v-if="!storefront.is_trading_open"
              type="button"
              size="sm"
              :disabled="tradingBusy"
              data-testid="checklist-open-trading"
              @click="emit('toggle-trading', true)"
            >
              باز کردن معاملات
            </AppButton>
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
        <span class="broker-overview__kpi-label">سفارش در انتظار</span>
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
        <span class="broker-overview__kpi-label">مشتریان فعال</span>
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
        <span class="broker-overview__kpi-label">کالاهای روی تابلو</span>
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
        <span class="broker-overview__kpi-label">فیش و پیام جدید</span>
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
  gap: 1rem;
  min-inline-size: 0;
}

.broker-overview__card {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  padding: 1rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-overview__checklist {
  background: var(--md-sys-color-surface-container);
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
  font-size: var(--md-sys-typescale-title-medium-size);
}

.broker-overview__steps {
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-overview__step {
  display: flex;
  align-items: flex-start;
  gap: 0.65rem;
  padding: 0.65rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
  border: 1px solid var(--md-sys-color-outline-variant);
}

.broker-overview__step.is-done {
  border-color: var(--md-ext-market-open-border);
  background: var(--md-ext-market-open-bg);
  color: var(--md-ext-market-open-text);
}

.broker-overview__step-mark {
  display: inline-flex;
  inline-size: 1.75rem;
  block-size: 1.75rem;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 700;
}

.broker-overview__step.is-done .broker-overview__step-mark {
  background: var(--md-ext-market-open-text);
  color: var(--md-sys-color-surface-container-lowest);
}

.broker-overview__step-copy {
  display: flex;
  min-inline-size: 0;
  flex: 1 1 auto;
  flex-direction: column;
  align-items: flex-start;
  gap: 0.4rem;
}

.broker-overview__step-copy strong {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-overview__step-copy span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  overflow-wrap: anywhere;
}

.broker-overview__kpis {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.65rem;
}

.broker-overview__kpi {
  display: flex;
  min-inline-size: 0;
  min-block-size: 88px;
  flex-direction: column;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.4rem;
  padding: 0.85rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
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

.broker-overview__kpi-label {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__kpi-value {
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-headline-medium-size);
  line-height: 1.2;
}

.broker-overview__kpi--alert {
  border-color: var(--md-sys-color-error);
  background: var(--md-sys-color-error-container);
}

.broker-overview__kpi--alert .broker-overview__kpi-label,
.broker-overview__kpi--alert .broker-overview__kpi-value {
  color: var(--md-sys-color-on-error-container);
}

.broker-overview__kpi--info {
  border-color: var(--md-ext-color-info);
  background: var(--md-ext-color-info-container);
}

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

