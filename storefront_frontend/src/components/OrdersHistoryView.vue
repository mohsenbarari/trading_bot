<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { MessageSquare, RefreshCw } from 'lucide-vue-next'
import {
  formatCountdown,
  formatDateTime,
  formatQuantity,
  formatToman,
  type CountdownResult,
} from '../utils/format'
import { orderStatusLabel, orderStatusTone, sideLabel } from '../utils/labels'
import type { StorefrontOrder } from '../services/storefrontApi'

const props = defineProps<{
  orders: StorefrontOrder[]
  loading: boolean
  hasMore: boolean
  error: string
  activeStatus: string
}>()

const emit = defineEmits<{
  (event: 'refresh'): void
  (event: 'load-more'): void
  (event: 'filter-change', status: string): void
  (event: 'open-chat', orderId: number): void
}>()

const filters = [
  { value: '', label: 'همه' },
  { value: 'pending', label: 'در انتظار' },
  { value: 'approved', label: 'تأیید شده' },
  { value: 'rejected', label: 'رد شده' },
  { value: 'expired', label: 'منقضی' },
]

const nowMs = ref(Date.now())
let clockTimer: ReturnType<typeof setInterval> | null = null

function statusPillClass(status: string): string {
  const tone = orderStatusTone(status)
  if (tone === 'success') return 'sf-pill--open'
  if (tone === 'warning') return 'sf-pill--warning'
  if (tone === 'danger') return 'sf-pill--sell'
  return 'sf-pill--closed'
}

function settlementLabel(order: StorefrontOrder): string {
  if (order.settlement_label_snapshot) return order.settlement_label_snapshot
  if (order.settlement_type === 'tomorrow') return 'فردا'
  if (order.settlement_type === 'day_after') return 'پس‌فردا'
  return 'نقد'
}

const countdownByOrderId = computed(() => {
  const map = new Map<number, CountdownResult>()
  for (const order of props.orders) {
    if (order.status === 'pending') {
      map.set(order.id, formatCountdown(order.expires_at, nowMs.value))
    }
  }
  return map
})

function selectFilter(status: string): void {
  if (status === props.activeStatus) return
  emit('filter-change', status)
}

onMounted(() => {
  clockTimer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
})

onBeforeUnmount(() => {
  if (clockTimer !== null) {
    clearInterval(clockTimer)
    clockTimer = null
  }
})
</script>

<template>
  <section dir="rtl" lang="fa">
    <div class="sf-card">
      <div class="sf-card-head">
        <div class="sf-commodity-name">تاریخچه سفارش‌ها</div>
        <button
          type="button"
          class="sf-icon-btn"
          aria-label="به‌روزرسانی سفارش‌ها"
          :disabled="loading"
          @click="emit('refresh')"
        >
          <RefreshCw :size="16" :class="{ 'sf-spin-icon': loading }" />
        </button>
      </div>
      <div class="sf-chips" style="margin-top: 12px" role="group" aria-label="فیلتر وضعیت">
        <button
          v-for="filter in filters"
          :key="filter.value || 'all'"
          type="button"
          class="sf-chip"
          :class="{ 'sf-chip--active': activeStatus === filter.value }"
          @click="selectFilter(filter.value)"
        >
          {{ filter.label }}
        </button>
      </div>
      <div v-if="error" class="sf-banner sf-banner--error" role="alert" style="margin-top: 12px">
        {{ error }}
      </div>
    </div>

    <div v-if="loading && orders.length === 0" class="sf-loading">
      <span class="sf-spinner" aria-hidden="true"></span>
      در حال دریافت سفارش‌ها…
    </div>

    <div v-else-if="orders.length === 0" class="sf-card" style="margin-top: 14px">
      <div class="sf-empty">هنوز سفارشی با این وضعیت ثبت نشده است.</div>
    </div>

    <div v-else class="sf-list" style="margin-top: 14px">
      <article v-for="order in orders" :key="order.id" class="sf-card">
        <div class="sf-order-head">
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
            <span class="sf-order-id" dir="ltr">{{ order.order_public_id }}</span>
            <span class="sf-pill" :class="order.side === 'buy' ? 'sf-pill--buy' : 'sf-pill--sell'">
              {{ sideLabel(order.side) }}
            </span>
            <span class="sf-pill sf-pill--warning" data-testid="order-settlement-pill">
              {{ settlementLabel(order) }}
            </span>
          </div>
          <span class="sf-pill" :class="statusPillClass(order.status)">
            {{ orderStatusLabel(order.status) }}
          </span>
        </div>

        <dl class="sf-order-meta">
          <div>
            <dt>کالا</dt>
            <dd>{{ order.commodity_name_snapshot }}</dd>
          </div>
          <div>
            <dt>مقدار</dt>
            <dd class="tabular-nums">{{ formatQuantity(order.quantity) }}</dd>
          </div>
          <div>
            <dt>قیمت واحد</dt>
            <dd class="tabular-nums">{{ formatToman(order.quoted_price_toman) }}</dd>
          </div>
          <div>
            <dt>مبلغ کل</dt>
            <dd class="tabular-nums">{{ formatToman(order.total_amount_toman) }}</dd>
          </div>
          <div>
            <dt>زمان ثبت</dt>
            <dd>{{ formatDateTime(order.created_at) }}</dd>
          </div>
        </dl>

        <div
          v-if="countdownByOrderId.has(order.id)"
          class="sf-banner sf-banner--warning"
          role="status"
          style="margin-top: 10px; font-size: 0.8rem"
        >
          <template v-if="!countdownByOrderId.get(order.id)?.expired">
            زمان باقی‌ماندهٔ بررسی:
            <strong class="sf-countdown">{{ countdownByOrderId.get(order.id)?.label }}</strong>
          </template>
          <template v-else>در انتظار بررسی توسط مدیر مجموعه</template>
        </div>

        <div v-if="order.rejection_reason" class="sf-order-note" style="color: var(--sf-danger)">
          دلیل رد سفارش: {{ order.rejection_reason }}
        </div>
        <div v-if="order.customer_note" class="sf-order-note">
          یادداشت شما: {{ order.customer_note }}
        </div>

        <div class="sf-order-actions">
          <button type="button" class="sf-btn sf-btn--ghost" @click="emit('open-chat', order.id)">
            <MessageSquare :size="16" />
            ارسال فیش / پیام درباره این سفارش
          </button>
        </div>
      </article>
    </div>

    <div v-if="hasMore" style="margin-top: 14px">
      <button
        type="button"
        class="sf-btn sf-btn--block"
        :disabled="loading"
        @click="emit('load-more')"
      >
        {{ loading ? 'در حال بارگذاری…' : 'بارگذاری موارد بیشتر' }}
      </button>
    </div>
  </section>
</template>
