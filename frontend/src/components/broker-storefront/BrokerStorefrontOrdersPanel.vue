<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Bell, BellOff, CheckCircle2, Clock, RefreshCw, XCircle } from 'lucide-vue-next'
import {
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppFilterChips,
  AppFormField,
  AppLoadingState,
  AppResponsiveDialog,
  AppStatusBadge,
  AppTextarea,
} from '../ui'
import {
  BrokerConsoleApiError,
  approveBrokerOrder,
  rejectBrokerOrder,
  type BrokerOrder,
  type BrokerOrderStatus,
} from '../../services/brokerStorefrontApi'
import { unlockAudioContext } from '../../utils/audio'

const props = defineProps<{
  orders: BrokerOrder[]
  loading: boolean
  error: string | null
  soundEnabled: boolean
  activeFilter: string
  customersCount?: number
  commoditiesCount?: number
}>()

const emit = defineEmits<{
  refresh: []
  'filter-change': [filter: string]
  'toggle-sound': []
  'order-updated': [order: BrokerOrder]
  'open-invite': []
  'open-commodities': []
}>()

const FILTER_OPTIONS = [
  { key: 'all', label: 'همه' },
  { key: 'pending', label: 'در انتظار' },
  { key: 'approved', label: 'تأیید شده' },
  { key: 'rejected', label: 'رد شده' },
  { key: 'expired', label: 'منقضی' },
] as const

const STATUS_LABELS: Record<BrokerOrderStatus, string> = {
  pending: 'در انتظار تأیید',
  approved: 'تأیید شده',
  rejected: 'رد شده',
  expired: 'منقضی شده',
}

const STATUS_TONES: Record<BrokerOrderStatus, 'warning' | 'success' | 'danger' | 'neutral'> = {
  pending: 'warning',
  approved: 'success',
  rejected: 'danger',
  expired: 'neutral',
}

const nowMs = ref(Date.now())
const processingId = ref<number | null>(null)
const actionErrors = ref<Record<number, string>>({})

const rejectDialogOpen = ref(false)
const rejectTarget = ref<BrokerOrder | null>(null)
const rejectReason = ref('')
const rejectError = ref<string | null>(null)

let countdownTimer: ReturnType<typeof setInterval> | null = setInterval(() => {
  nowMs.value = Date.now()
}, 1000)

onBeforeUnmount(() => {
  if (countdownTimer !== null) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
})

const pendingCount = computed(
  () => props.orders.filter((order) => order.status === 'pending').length,
)

const filterOptions = computed(() =>
  FILTER_OPTIONS.map((option) => ({
    key: option.key,
    label:
      option.key === 'pending' && pendingCount.value > 0
        ? `در انتظار (${pendingCount.value.toLocaleString('fa-IR')})`
        : option.label,
  })),
)

const showEmptySetupActions = computed(
  () => props.customersCount === 0 || props.commoditiesCount === 0,
)

const filteredOrders = computed(() => {
  if (!props.activeFilter || props.activeFilter === 'all') return props.orders
  return props.orders.filter((order) => order.status === props.activeFilter)
})

function toPersianDigits(value: string): string {
  const persian = '۰۱۲۳۴۵۶۷۸۹'
  return value.replace(/[0-9]/g, (digit) => persian[Number(digit)] ?? digit)
}

function formatToman(value: number): string {
  return `${value.toLocaleString('fa-IR')} تومان`
}

function formatQuantity(value: number): string {
  return value.toLocaleString('fa-IR', { maximumFractionDigits: 4 })
}

function formatPercent(value: number): string {
  return `${value.toLocaleString('fa-IR', { maximumFractionDigits: 2 })}٪`
}

function commissionLabel(order: BrokerOrder): string {
  const toman = order.commission_amount_toman_snapshot ?? 0
  const rate = order.commission_rate_snapshot ?? 0
  if (toman > 0 || rate === 0) {
    return `${toman.toLocaleString('fa-IR')} تومان`
  }
  return formatPercent(rate)
}

function formatDateTime(value: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  try {
    return new Intl.DateTimeFormat('fa-IR', {
      dateStyle: 'short',
      timeStyle: 'short',
    }).format(date)
  } catch {
    return ''
  }
}

function remainingSeconds(order: BrokerOrder): number | null {
  if (order.status !== 'pending' || !order.expires_at) return null
  const expires = new Date(order.expires_at).getTime()
  if (Number.isNaN(expires)) return null
  return Math.max(0, Math.ceil((expires - nowMs.value) / 1000))
}

function countdownLabel(order: BrokerOrder): string {
  const remaining = remainingSeconds(order)
  if (remaining === null) return ''
  const minutes = Math.floor(remaining / 60)
  const seconds = remaining % 60
  return `${toPersianDigits(String(minutes).padStart(2, '0'))}:${toPersianDigits(
    String(seconds).padStart(2, '0'),
  )}`
}

function sideLabel(order: BrokerOrder): string {
  return order.side === 'buy' ? 'خرید از شما' : 'فروش به شما'
}

function settlementLabel(order: BrokerOrder): string {
  if (order.settlement_label_snapshot) return order.settlement_label_snapshot
  if (order.settlement_type === 'tomorrow') return 'فردا'
  if (order.settlement_type === 'day_after') return 'پس‌فردا'
  return 'نقد'
}

function setActionError(orderId: number, message: string | null) {
  const next = { ...actionErrors.value }
  if (message) next[orderId] = message
  else delete next[orderId]
  actionErrors.value = next
}

function markExpired(order: BrokerOrder) {
  setActionError(order.id, 'مهلت تأیید این سفارش به پایان رسیده است.')
  emit('order-updated', {
    ...order,
    status: 'expired',
    decided_at: new Date().toISOString(),
  })
}

function isOrderExpiredError(caught: unknown): boolean {
  return (
    caught instanceof BrokerConsoleApiError &&
    caught.status === 409 &&
    caught.code === 'order_expired'
  )
}

function errorMessage(caught: unknown, fallback: string): string {
  return caught instanceof Error && caught.message ? caught.message : fallback
}

async function approveOrder(order: BrokerOrder) {
  if (processingId.value !== null) return
  processingId.value = order.id
  setActionError(order.id, null)
  try {
    const updated = await approveBrokerOrder(order.id)
    emit('order-updated', updated)
  } catch (caught) {
    if (isOrderExpiredError(caught)) markExpired(order)
    else setActionError(order.id, errorMessage(caught, 'تأیید سفارش ممکن نشد.'))
  } finally {
    processingId.value = null
  }
}

function openReject(order: BrokerOrder) {
  rejectTarget.value = order
  rejectReason.value = ''
  rejectError.value = null
  rejectDialogOpen.value = true
}

function closeReject() {
  if (processingId.value !== null) return
  rejectDialogOpen.value = false
  rejectTarget.value = null
}

async function confirmReject() {
  const order = rejectTarget.value
  if (!order || processingId.value !== null) return
  const reason = rejectReason.value.trim()
  if (reason.length > 300) {
    rejectError.value = 'دلیل رد سفارش حداکثر ۳۰۰ کاراکتر است.'
    return
  }
  processingId.value = order.id
  rejectError.value = null
  try {
    const updated = await rejectBrokerOrder(order.id, reason || null)
    emit('order-updated', updated)
    rejectDialogOpen.value = false
    rejectTarget.value = null
  } catch (caught) {
    if (isOrderExpiredError(caught)) {
      markExpired(order)
      rejectDialogOpen.value = false
      rejectTarget.value = null
    } else {
      rejectError.value = errorMessage(caught, 'رد سفارش ممکن نشد.')
    }
  } finally {
    processingId.value = null
  }
}

function handleFilterChange(filter: string) {
  emit('filter-change', filter)
}

function handleSoundToggle() {
  if (!props.soundEnabled) {
    void unlockAudioContext()
  }
  emit('toggle-sound')
}
</script>


<template>
  <section class="broker-orders" data-testid="orders-panel">
    <p
      v-if="pendingCount > 0"
      class="broker-orders__alert"
      role="status"
      data-testid="orders-alert"
    >
      <Bell :size="18" aria-hidden="true" />
      {{ pendingCount.toLocaleString('fa-IR') }} سفارش در انتظار تأیید
    </p>

    <header class="broker-orders__toolbar">
      <AppFilterChips
        :model-value="activeFilter"
        :options="filterOptions"
        label="فیلتر سفارش‌ها"
        data-testid="orders-filter-chips"
        @update:model-value="handleFilterChange"
      />
      <div class="broker-orders__toolbar-actions">
        <AppButton
          type="button"
          size="sm"
          :variant="soundEnabled ? 'tonal' : 'outlined'"
          data-testid="sound-toggle"
          @click="handleSoundToggle"
        >
          <template #icon>
            <Bell v-if="soundEnabled" :size="16" />
            <BellOff v-else :size="16" />
          </template>
          {{ soundEnabled ? 'هشدار صوتی: فعال' : 'هشدار صوتی: خاموش' }}
        </AppButton>
        <AppButton
          type="button"
          size="sm"
          variant="secondary"
          :loading="loading"
          data-testid="orders-refresh"
          @click="emit('refresh')"
        >
          <template #icon><RefreshCw :size="16" /></template>
          به‌روزرسانی
        </AppButton>
      </div>
    </header>

    <AppLoadingState v-if="loading && !orders.length" label="در حال دریافت سفارش‌ها" />
    <AppErrorState v-else-if="error" title="دریافت سفارش‌ها ممکن نشد" :message="error">
      <template #actions>
        <AppButton type="button" @click="emit('refresh')">تلاش دوباره</AppButton>
      </template>
    </AppErrorState>
    <AppEmptyState
      v-else-if="!filteredOrders.length"
      title="سفارشی با این وضعیت وجود ندارد"
      message="با ثبت سفارش مشتریان، سفارش‌های در انتظار در همین بخش نمایش داده می‌شوند."
      tone="info"
      data-testid="orders-empty"
    >
      <template v-if="showEmptySetupActions" #actions>
        <AppButton
          v-if="customersCount === 0"
          type="button"
          data-testid="orders-empty-invite"
          @click="emit('open-invite')"
        >
          دعوت مشتری
        </AppButton>
        <AppButton
          v-if="commoditiesCount === 0"
          type="button"
          variant="secondary"
          data-testid="orders-empty-add-commodity"
          @click="emit('open-commodities')"
        >
          افزودن کالا
        </AppButton>
      </template>
    </AppEmptyState>

    <ul v-else class="broker-orders__list" data-testid="orders-list">
      <li
        v-for="order in filteredOrders"
        :key="order.id"
        class="broker-orders__card"
        data-testid="order-card"
        :data-order-id="order.id"
      >
        <div class="broker-orders__card-head">
          <div class="broker-orders__identity">
            <strong dir="ltr">{{ order.order_public_id }}</strong>
            <span v-if="order.customer_name">{{ order.customer_name }}</span>
            <span v-if="order.customer_mobile" dir="ltr">{{ order.customer_mobile }}</span>
          </div>
          <div class="broker-orders__badges">
            <AppStatusBadge tone="neutral" data-testid="order-settlement-badge">
              {{ settlementLabel(order) }}
            </AppStatusBadge>
            <AppStatusBadge :tone="order.side === 'buy' ? 'success' : 'danger'">
              {{ sideLabel(order) }}
            </AppStatusBadge>
            <AppStatusBadge :tone="STATUS_TONES[order.status]">
              {{ STATUS_LABELS[order.status] }}
            </AppStatusBadge>
          </div>
        </div>

        <div class="broker-orders__body">
          <dl class="broker-orders__meta">
            <div>
              <dt>کالا</dt>
              <dd>{{ order.commodity_name_snapshot }}</dd>
            </div>
            <div>
              <dt>مقدار</dt>
              <dd>{{ formatQuantity(order.quantity) }}</dd>
            </div>
            <div>
              <dt>قیمت واحد</dt>
              <dd>{{ formatToman(order.quoted_price_toman) }}</dd>
            </div>
            <div>
              <dt>مبلغ کل</dt>
              <dd>{{ formatToman(order.total_amount_toman) }}</dd>
            </div>
            <div>
              <dt>کارمزد</dt>
              <dd data-testid="order-commission">{{ commissionLabel(order) }}</dd>
            </div>
            <div v-if="formatDateTime(order.created_at)">
              <dt>ثبت سفارش</dt>
              <dd>{{ formatDateTime(order.created_at) }}</dd>
            </div>
          </dl>

          <p v-if="remainingSeconds(order) !== null" class="broker-orders__countdown">
            <Clock :size="16" aria-hidden="true" />
            <span dir="ltr">{{ countdownLabel(order) }}</span>
            <span>باقی‌مانده تا انقضا</span>
          </p>

          <p v-if="order.customer_note" class="broker-orders__note">
            یادداشت مشتری: {{ order.customer_note }}
          </p>
          <p v-if="order.rejection_reason" class="broker-orders__rejection">
            دلیل رد: {{ order.rejection_reason }}
          </p>
          <p
            v-if="actionErrors[order.id]"
            class="broker-orders__error"
            role="alert"
            :data-testid="`order-error-${order.id}`"
          >
            {{ actionErrors[order.id] }}
          </p>
        </div>


        <div v-if="order.status === 'pending'" class="broker-orders__actions">
          <AppButton
            type="button"
            :loading="processingId === order.id"
            :disabled="processingId !== null && processingId !== order.id"
            data-testid="approve-order"
            @click="approveOrder(order)"
          >
            <template #icon><CheckCircle2 :size="18" /></template>
            تأیید سفارش
          </AppButton>
          <AppButton
            type="button"
            variant="danger"
            :disabled="processingId !== null"
            data-testid="reject-order"
            @click="openReject(order)"
          >
            <template #icon><XCircle :size="18" /></template>
            رد سفارش
          </AppButton>
        </div>
      </li>
    </ul>

    <AppResponsiveDialog
      :open="rejectDialogOpen"
      title="رد سفارش"
      description="دلیل رد سفارش برای مشتری نمایش داده می‌شود."
      @close="closeReject"
    >
      <AppFormField label="دلیل رد سفارش (اختیاری)" hint="حداکثر ۳۰۰ کاراکتر.">
        <AppTextarea
          v-model="rejectReason"
          rows="3"
          maxlength="300"
          data-testid="reject-reason"
        />
      </AppFormField>
      <p v-if="rejectError" class="broker-orders__error" role="alert">{{ rejectError }}</p>
      <template #actions>
        <AppButton
          type="button"
          variant="secondary"
          :disabled="processingId !== null"
          @click="closeReject"
        >
          انصراف
        </AppButton>
        <AppButton
          type="button"
          variant="danger"
          :loading="processingId !== null"
          data-testid="confirm-reject"
          @click="confirmReject"
        >
          تأیید رد سفارش
        </AppButton>
      </template>
    </AppResponsiveDialog>
  </section>
</template>


<style scoped>
.broker-orders {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.broker-orders__alert {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin: 0;
  padding: 0.7rem 0.9rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-ext-color-warning-container);
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
  font-weight: 600;
}

.broker-orders__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.broker-orders__toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-orders__list {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-orders__card {
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
  padding: 0.9rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-orders__card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.broker-orders__identity {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-orders__identity span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-orders__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-orders__body {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.broker-orders__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.25rem;
  margin: 0;
}

.broker-orders__meta div {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
}

.broker-orders__meta dt {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
}

.broker-orders__meta dd {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-orders__countdown {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  margin: 0;
  font-size: var(--md-sys-typescale-body-medium-size);
  color: var(--md-sys-color-primary);
}

.broker-orders__note,
.broker-orders__rejection {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  white-space: pre-wrap;
}

.broker-orders__rejection {
  color: var(--md-sys-color-error);
}

.broker-orders__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-orders__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}
</style>

