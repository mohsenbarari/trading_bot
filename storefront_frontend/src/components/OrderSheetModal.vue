<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckCircle2, Clock3, X } from 'lucide-vue-next'
import {
  formatCountdown,
  formatQuantity,
  formatToman,
  hasExcessQuantityDecimals,
  isValidCustomerNote,
  MAX_CUSTOMER_NOTE_LENGTH,
  parseQuantityInput,
} from '../utils/format'
import { approvalModeLabel, orderStatusLabel, orderStatusTone, sideLabel } from '../utils/labels'
import {
  createOrder,
  getPrices,
  isPriceChangedError,
  StorefrontApiError,
  type OrderSide,
  type PriceBoardItem,
  type PriceBoardResponse,
  type SettlementType,
  type StorefrontCustomer,
  type StorefrontOrder,
} from '../services/storefrontApi'

const props = withDefaults(
  defineProps<{
    open: boolean
    item: PriceBoardItem | null
    side: OrderSide
    customer: StorefrontCustomer | null
    isTradingOpen: boolean
    settlementType?: SettlementType
    settlementLabel?: string
  }>(),
  {
    settlementType: 'cash',
    settlementLabel: 'نقد',
  },
)

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'submitted', order: StorefrontOrder): void
  (event: 'prices-updated', board: PriceBoardResponse): void
  (event: 'view-orders'): void
}>()

const quantityInput = ref('')
const noteInput = ref('')
const submitting = ref(false)
const errorMessage = ref('')
const conflict = ref<{ message: string; newPrice: number | null } | null>(null)
const confirmedPrice = ref<number | null>(null)
const result = ref<StorefrontOrder | null>(null)
const idempotencyKey = ref('')
const lastIntent = ref('')
const nowMs = ref(Date.now())
let clockTimer: ReturnType<typeof setInterval> | null = null

const commodityName = computed(() => props.item?.display_name ?? '')
const quantity = computed(() => parseQuantityInput(quantityInput.value))
const settlementRow = computed(() => {
  const rows = props.item?.rows
  if (!Array.isArray(rows) || rows.length === 0) return null
  return rows.find((row) => row.settlement_type === props.settlementType) ?? null
})
const quotedUnitPrice = computed<number | null>(() => {
  if (!props.item) return null
  if (confirmedPrice.value !== null) return confirmedPrice.value
  if (settlementRow.value) {
    return props.side === 'buy'
      ? settlementRow.value.buy_price_toman
      : settlementRow.value.sell_price_toman
  }
  return props.side === 'buy' ? props.item.buy_price_toman : props.item.sell_price_toman
})
const totalAmount = computed(() => {
  if (quantity.value === null || quotedUnitPrice.value === null) return null
  return Math.round(quotedUnitPrice.value * quantity.value)
})
const noteInvalid = computed(
  () => noteInput.value.trim().length > 0 && !isValidCustomerNote(noteInput.value),
)
const boundsError = computed(() => {
  if (quantity.value === null) return 'مقدار سفارش را وارد کنید.'
  if (hasExcessQuantityDecimals(quantityInput.value)) {
    return 'حداکثر ۳ رقم اعشار مجاز است.'
  }
  const min = props.item?.min_quantity ?? null
  const max = props.item?.max_quantity ?? null
  if (min !== null && quantity.value < min) {
    return `حداقل مقدار سفارش ${formatQuantity(min)} است.`
  }
  if (max !== null && quantity.value > max) {
    return `حداکثر مقدار سفارش ${formatQuantity(max)} است.`
  }
  return ''
})
const canSubmit = computed(
  () =>
    Boolean(props.item) &&
    props.isTradingOpen &&
    !submitting.value &&
    !conflict.value &&
    quantity.value !== null &&
    !boundsError.value &&
    !noteInvalid.value,
)
const countdown = computed(() =>
  result.value && result.value.status === 'pending'
    ? formatCountdown(result.value.expires_at, nowMs.value)
    : null,
)
const isManualApproval = computed(
  () => Boolean(result.value) && result.value?.status === 'pending',
)

function newIdempotencyKey(): string {
  const cryptoRef = typeof crypto !== 'undefined' ? crypto : null
  if (cryptoRef && typeof cryptoRef.randomUUID === 'function') {
    return cryptoRef.randomUUID()
  }
  return `sf-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function resetState(): void {
  quantityInput.value = ''
  noteInput.value = ''
  submitting.value = false
  errorMessage.value = ''
  conflict.value = null
  confirmedPrice.value = null
  result.value = null
  idempotencyKey.value = ''
  lastIntent.value = ''
  nowMs.value = Date.now()
}

watch(
  [() => props.open, () => props.item?.commodity_id, () => props.side, () => props.settlementType],
  ([open]) => {
    if (open) resetState()
  },
)

watch([quantityInput, noteInput], () => {
  if (conflict.value !== null || confirmedPrice.value !== null) {
    conflict.value = null
    confirmedPrice.value = null
  }
  errorMessage.value = ''
})

function intentSignature(): string {
  return [
    props.item?.commodity_id ?? 0,
    props.side,
    props.settlementType,
    quantity.value ?? '',
    noteInput.value.trim(),
    confirmedPrice.value ?? quotedUnitPrice.value ?? '',
  ].join('|')
}
async function refreshLiveQuote(): Promise<void> {
  try {
    const board = await getPrices()
    emit('prices-updated', board)
    const match = board.items.find((entry) => entry.commodity_id === props.item?.commodity_id)
    if (match) {
      const row = Array.isArray(match.rows)
        ? match.rows.find((entry) => entry.settlement_type === props.settlementType)
        : undefined
      conflict.value = {
        message: conflict.value?.message ?? 'قیمت لحظه‌ای به‌روزرسانی شد.',
        newPrice: row
          ? props.side === 'buy'
            ? row.buy_price_toman
            : row.sell_price_toman
          : props.side === 'buy'
            ? match.buy_price_toman
            : match.sell_price_toman,
      }
    }
  } catch {
    // The conflict banner still lets the customer retry manually.
  }
}

async function submit(): Promise<void> {
  if (!props.item || submitting.value || result.value) return
  errorMessage.value = ''
  if (quantity.value === null || boundsError.value) {
    errorMessage.value = boundsError.value || 'مقدار سفارش نامعتبر است.'
    return
  }
  if (noteInvalid.value) {
    errorMessage.value = 'یادداشت سفارش شامل کاراکتر غیرمجاز است یا بیش از حد طولانی است.'
    return
  }
  const signature = intentSignature()
  if (!idempotencyKey.value || lastIntent.value !== signature) {
    idempotencyKey.value = newIdempotencyKey()
    lastIntent.value = signature
  }
  submitting.value = true
  try {
    const expected = confirmedPrice.value ?? quotedUnitPrice.value
    const order = await createOrder({
      commodity_id: props.item.commodity_id,
      side: props.side,
      settlement_type: props.settlementType,
      quantity: quantity.value,
      expected_price_toman: expected === null ? undefined : Math.round(expected),
      idempotency_key: idempotencyKey.value,
      customer_note: noteInput.value.trim() || undefined,
    })
    result.value = order
    conflict.value = null
    emit('submitted', order)
  } catch (error) {
    if (isPriceChangedError(error)) {
      conflict.value = {
        message:
          error instanceof StorefrontApiError
            ? error.detail
            : 'قیمت تغییر کرده است؛ لطفاً قیمت جدید را تأیید کنید.',
        newPrice: null,
      }
      await refreshLiveQuote()
    } else if (error instanceof StorefrontApiError) {
      errorMessage.value = error.detail
    } else {
      errorMessage.value = 'ثبت سفارش انجام نشد؛ لطفاً دوباره تلاش کنید.'
    }
  } finally {
    submitting.value = false
  }
}

async function acceptNewQuote(): Promise<void> {
  if (conflict.value?.newPrice === null || conflict.value?.newPrice === undefined) return
  confirmedPrice.value = conflict.value.newPrice
  conflict.value = null
  // Accepting a refreshed quote is a new intent: it must get a new key.
  idempotencyKey.value = newIdempotencyKey()
  lastIntent.value = ''
  await submit()
}

function applyOrderUpdate(order: StorefrontOrder): void {
  if (!result.value) return
  if (result.value.id === order.id || result.value.order_public_id === order.order_public_id) {
    result.value = order
  }
}

function applyOrderExpired(
  orderId: number | null,
  orderPublicId: string | null,
  decidedAt: string | null,
): void {
  if (!result.value) return
  const idMatch = orderId !== null && result.value.id === orderId
  const publicIdMatch = Boolean(orderPublicId) && result.value.order_public_id === orderPublicId
  if (!idMatch && !publicIdMatch) return
  result.value = {
    ...result.value,
    status: 'expired',
    decided_at: decidedAt ?? result.value.decided_at,
  }
}

function close(): void {
  if (submitting.value) return
  emit('close')
}

function stopClock(): void {
  if (clockTimer !== null) {
    clearInterval(clockTimer)
    clockTimer = null
  }
}

watch(
  () => props.open && result.value?.status === 'pending',
  (active) => {
    stopClock()
    if (!active) return
    nowMs.value = Date.now()
    clockTimer = setInterval(() => {
      nowMs.value = Date.now()
    }, 1000)
  },
  { immediate: true },
)

onBeforeUnmount(stopClock)

defineExpose({ applyOrderUpdate, applyOrderExpired })
</script>

<template>
  <div v-if="open" class="sf-modal-backdrop" dir="rtl" lang="fa" @click.self="close">
    <section
      class="sf-modal"
      role="dialog"
      aria-modal="true"
      :aria-label="`ثبت سفارش ${sideLabel(side)} ${commodityName}`"
    >
      <div class="sf-modal-head">
        <div class="sf-modal-title">
          {{ sideLabel(side) }} {{ commodityName }}
          <span class="sf-pill" :class="side === 'buy' ? 'sf-pill--buy' : 'sf-pill--sell'">
            {{ sideLabel(side) }}
          </span>
          <span class="sf-pill sf-pill--warning" data-testid="sheet-settlement-pill">
            تسویه: {{ settlementLabel }}
          </span>
        </div>
        <button type="button" class="sf-icon-btn" aria-label="بستن" @click="close">
          <X :size="18" />
        </button>
      </div>

      <template v-if="result">
        <div
          class="sf-banner"
          :class="{
            'sf-banner--error': result.status === 'rejected',
            'sf-banner--warning': result.status === 'expired',
            'sf-banner--success': result.status !== 'rejected' && result.status !== 'expired',
          }"
          role="status"
        >
          <CheckCircle2
            v-if="result.status !== 'rejected' && result.status !== 'expired'"
            :size="16"
            style="vertical-align: -3px"
          />
          <template v-if="result.status === 'rejected'">
            سفارش با شمارهٔ <strong dir="ltr">{{ result.order_public_id }}</strong> رد شد.
          </template>
          <template v-else-if="result.status === 'expired'">
            سفارش با شمارهٔ <strong dir="ltr">{{ result.order_public_id }}</strong> منقضی شد.
          </template>
          <template v-else-if="result.status === 'approved'">
            سفارش شما با شمارهٔ <strong dir="ltr">{{ result.order_public_id }}</strong> تأیید شد.
          </template>
          <template v-else>
            سفارش شما با شمارهٔ <strong dir="ltr">{{ result.order_public_id }}</strong> ثبت شد.
          </template>
        </div>
        <div class="sf-summary">
          <div class="sf-summary__row">
            <span class="sf-muted">وضعیت</span>
            <span
              class="sf-pill"
              :class="{
                'sf-pill--open': orderStatusTone(result.status) === 'success',
                'sf-pill--warning': orderStatusTone(result.status) === 'warning',
                'sf-pill--sell': orderStatusTone(result.status) === 'danger',
                'sf-pill--closed': orderStatusTone(result.status) === 'neutral',
              }"
            >
              {{ orderStatusLabel(result.status) }}
            </span>
          </div>
          <div v-if="isManualApproval" class="sf-summary__row">
            <span class="sf-muted">
              <Clock3 :size="14" style="vertical-align: -2px" />
              زمان باقی‌ماندهٔ تأیید
            </span>
            <span class="sf-countdown">
              {{ countdown && !countdown.expired ? countdown.label : 'در حال بررسی توسط مدیر' }}
            </span>
          </div>
          <div class="sf-summary__row">
            <span class="sf-muted">مقدار</span>
            <span class="tabular-nums">{{ formatQuantity(result.quantity) }}</span>
          </div>
          <div class="sf-summary__row">
            <span class="sf-muted">قیمت واحد</span>
            <span class="tabular-nums">{{ formatToman(result.quoted_price_toman) }}</span>
          </div>
          <div class="sf-summary__row">
            <span class="sf-muted">تسویه</span>
            <span>{{ result.settlement_label_snapshot || settlementLabel }}</span>
          </div>
          <div class="sf-summary__row sf-summary__total">
            <span>مبلغ کل</span>
            <span class="tabular-nums">{{ formatToman(result.total_amount_toman) }}</span>
          </div>
        </div>
        <div v-if="result.rejection_reason" class="sf-order-note" style="color: var(--sf-danger)">
          دلیل رد سفارش: {{ result.rejection_reason }}
        </div>
        <p
          v-if="result.status === 'pending' || result.status === 'approved'"
          class="sf-muted"
          style="font-size: 0.78rem; margin-top: 8px"
        >
          {{ approvalModeLabel(result.status === 'pending' ? 'manual_approval' : 'auto_approve') }}
        </p>
        <div class="sf-order-actions">
          <button type="button" class="sf-btn sf-btn--primary" @click="emit('view-orders')">
            مشاهده تاریخچه سفارش‌ها
          </button>
          <button type="button" class="sf-btn" @click="close">بستن</button>
        </div>
      </template>


      <template v-else>
        <div
          v-if="!isTradingOpen"
          class="sf-banner sf-banner--warning"
          role="status"
          style="margin-bottom: 12px"
        >
          معاملات این مجموعه در حال حاضر بسته است.
        </div>

        <div class="sf-bounds">
          <span>تسویه: {{ settlementLabel }}</span>
          <span v-if="quotedUnitPrice !== null">
            قیمت واحد: <strong class="tabular-nums">{{ formatToman(quotedUnitPrice) }}</strong>
          </span>
          <span v-if="item && item.min_quantity !== null">
            حداقل: {{ formatQuantity(item.min_quantity) }}
          </span>
          <span v-if="item && item.max_quantity !== null">
            حداکثر: {{ formatQuantity(item.max_quantity) }}
          </span>
        </div>

        <form @submit.prevent="submit">
          <div class="sf-field">
            <label class="sf-field__label" for="sf-order-quantity">مقدار سفارش</label>
            <input
              id="sf-order-quantity"
              v-model="quantityInput"
              class="sf-input tabular-nums"
              type="text"
              inputmode="decimal"
              dir="ltr"
              placeholder="۱٫۲۵۰"
              :aria-invalid="quantityInput.length > 0 && Boolean(boundsError)"
            />
            <span
              v-if="quantityInput.length > 0 && boundsError"
              class="sf-muted"
              style="font-size: 0.76rem"
            >
              {{ boundsError }}
            </span>
          </div>

          <div class="sf-field">
            <label class="sf-field__label" for="sf-order-note">
              یادداشت (اختیاری) — {{ noteInput.length }}/{{ MAX_CUSTOMER_NOTE_LENGTH }}
            </label>
            <textarea
              id="sf-order-note"
              v-model="noteInput"
              class="sf-textarea"
              :maxlength="MAX_CUSTOMER_NOTE_LENGTH"
              :aria-invalid="noteInvalid"
              placeholder="توضیح کوتاه برای مدیر مجموعه"
            ></textarea>
            <span v-if="noteInvalid" class="sf-muted" style="font-size: 0.76rem">
              استفاده از کاراکترهای &lt; و &gt; مجاز نیست.
            </span>
          </div>

          <div
            v-if="conflict"
            class="sf-banner sf-banner--warning"
            role="alert"
            style="margin-top: 14px"
          >
            <strong>قیمت تغییر کرده است.</strong>
            <p style="margin: 6px 0 0">{{ conflict.message }}</p>
            <p v-if="conflict.newPrice !== null" style="margin: 6px 0 0">
              قیمت واحد جدید:
              <strong class="tabular-nums">{{ formatToman(conflict.newPrice) }}</strong>
            </p>
            <p v-if="conflict.newPrice !== null && quantity !== null" style="margin: 6px 0 0">
              مبلغ کل جدید:
              <strong class="tabular-nums">
                {{ formatToman(Math.round(conflict.newPrice * quantity)) }}
              </strong>
            </p>
            <button
              type="button"
              class="sf-btn sf-btn--primary"
              style="margin-top: 10px"
              :disabled="conflict.newPrice === null || submitting"
              @click="acceptNewQuote"
            >
              تأیید قیمت جدید و ارسال
            </button>
          </div>

          <div
            v-if="errorMessage"
            class="sf-banner sf-banner--error"
            role="alert"
            style="margin-top: 14px"
          >
            {{ errorMessage }}
          </div>

          <div class="sf-summary">
            <div class="sf-summary__row">
              <span class="sf-muted">مبلغ تقریبی کل</span>
              <span class="sf-summary__total tabular-nums">
                {{ totalAmount === null ? '—' : formatToman(totalAmount) }}
              </span>
            </div>
          </div>
          <p class="sf-muted" style="font-size: 0.74rem; margin-top: 6px">
            مبلغ نهایی توسط سرور محاسبه و تأیید می‌شود.
          </p>

          <button
            type="submit"
            class="sf-btn sf-btn--block"
            :class="side === 'buy' ? 'sf-btn--buy' : 'sf-btn--sell'"
            style="margin-top: 12px"
            :disabled="!canSubmit"
          >
            {{ submitting ? 'در حال ثبت سفارش…' : `ثبت سفارش ${sideLabel(side)}` }}
          </button>
        </form>
      </template>
    </section>
  </div>
</template>
