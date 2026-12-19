<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ClipboardList, Coins, MessageSquareText, Users } from 'lucide-vue-next'
import {
  AppButton,
  AppFormField,
  AppInput,
  AppSelect,
  AppSwitch,
  AppTextarea,
} from '../ui'
import {
  updateBrokerStorefront,
  type BrokerStorefront,
  type BrokerStorefrontCommodity,
} from '../../services/brokerStorefrontApi'
import {
  formatExactToman,
  parseThousandTomanInput,
  tomanToThousandInput,
} from '../../utils/brokerCommissionUnit'
import { normalizeAsciiDigits } from '../../utils/digits'

const props = withDefaults(
  defineProps<{
    storefront: BrokerStorefront
    baseDomain: string
    pendingOrdersCount: number
    commoditiesTotal: number
    commoditiesEnabled: number
    chatUnreadCount: number
    tradingBusy: boolean
    commodities?: BrokerStorefrontCommodity[]
    commoditiesLoading?: boolean
  }>(),
  {
    commodities: () => [],
    commoditiesLoading: false,
  },
)

const emit = defineEmits<{
  navigate: [tab: string, options?: { filter?: string; openCreate?: boolean }]
  'open-invite': []
  'toggle-trading': [value: boolean]
  'copy-link': []
  saved: [storefront: BrokerStorefront]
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

const WEEKDAY_DAYS = [
  { token: 'sat', label: 'شنبه' },
  { token: 'sun', label: 'یکشنبه' },
  { token: 'mon', label: 'دوشنبه' },
  { token: 'tue', label: 'سه‌شنبه' },
  { token: 'wed', label: 'چهارشنبه' },
  { token: 'thu', label: 'پنج‌شنبه' },
  { token: 'fri', label: 'جمعه' },
] as const

const DEFAULT_TRADING_DAYS = 'sat,sun,mon,tue,wed,thu'
const WEEKDAY_TOKENS = WEEKDAY_DAYS.map((day) => day.token)
const WEEKDAY_SELECT_OPTIONS = [
  { value: '', label: 'پیش‌فرض سیستم' },
  ...WEEKDAY_DAYS.map((day) => ({ value: day.label, label: day.label })),
]

function normalizeTradingDayTokens(rawValue: string | null | undefined): string[] {
  const selected = new Set(
    (rawValue || DEFAULT_TRADING_DAYS)
      .split(',')
      .map((token) => token.trim().toLowerCase())
      .filter((token): token is (typeof WEEKDAY_TOKENS)[number] =>
        (WEEKDAY_TOKENS as readonly string[]).includes(token),
      ),
  )
  if (!selected.size) selected.add('sat')
  return WEEKDAY_TOKENS.filter((token) => selected.has(token))
}

function parseHhmm(value: string): string | null {
  const cleaned = normalizeAsciiDigits(value).trim()
  const match = /^(\d{1,2}):(\d{2})$/.exec(cleaned)
  if (!match) return null
  const hour = Number(match[1])
  const minute = Number(match[2])
  if (!Number.isInteger(hour) || !Number.isInteger(minute)) return null
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}

function normalizeJalaliDate(value: string): string | null {
  const cleaned = normalizeAsciiDigits(value).trim()
  if (!cleaned) return null
  const match = /^(\d{4})[/-](\d{2})[/-](\d{2})$/.exec(cleaned)
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (year < 1300 || year > 1500 || month < 1 || month > 12 || day < 1 || day > 31) {
    return null
  }
  return `${match[1]}/${match[2]}/${match[3]}`
}

const sortedCommodities = computed(() =>
  [...(props.commodities ?? [])].sort(
    (left, right) => left.display_order - right.display_order || left.id - right.id,
  ),
)

function commodityLabel(coin: BrokerStorefrontCommodity): string {
  return coin.display_name || coin.commodity_name || `کالا #${coin.commodity_id}`
}

/* Card 1: default per-commodity commissions (thousand Toman) */
const commissionInputs = ref<Record<string, string>>({})
const commissionsSaving = ref(false)
const commissionError = ref<string | null>(null)
const commissionNotice = ref<string | null>(null)

function commissionFieldError(commodityId: number): string | null {
  return parseThousandTomanInput(commissionInputs.value[String(commodityId)] ?? '').error
}

function commissionPreview(commodityId: number): string {
  const parsed = parseThousandTomanInput(commissionInputs.value[String(commodityId)] ?? '')
  if (parsed.error) return parsed.error
  return formatExactToman(parsed.toman ?? 0)
}

function setCommissionInput(commodityId: number, value: string) {
  commissionInputs.value = {
    ...commissionInputs.value,
    [String(commodityId)]: value,
  }
  commissionError.value = null
  commissionNotice.value = null
}

function syncCommissionInputs(map: Record<string, number> | null | undefined) {
  const next: Record<string, string> = {}
  for (const coin of sortedCommodities.value) {
    next[String(coin.commodity_id)] = tomanToThousandInput(map?.[String(coin.commodity_id)])
  }
  commissionInputs.value = next
}

function ensureCommissionInputs() {
  const map = props.storefront.default_commissions_toman ?? {}
  const next = { ...commissionInputs.value }
  for (const coin of sortedCommodities.value) {
    const key = String(coin.commodity_id)
    if (key in next) continue
    next[key] = tomanToThousandInput(map[key])
  }
  commissionInputs.value = next
}

watch(
  () => sortedCommodities.value.map((coin) => `${coin.commodity_id}:${coin.id}`).join(','),
  () => {
    ensureCommissionInputs()
  },
)

async function saveCommissions() {
  if (commissionsSaving.value) return
  commissionError.value = null
  commissionNotice.value = null
  if (!sortedCommodities.value.length) {
    commissionError.value = 'ابتدا از تب «کالاها» کالا اضافه کنید.'
    return
  }
  const defaultCommissionsToman: Record<string, number> = {
    ...(props.storefront.default_commissions_toman ?? {}),
  }
  for (const coin of sortedCommodities.value) {
    const key = String(coin.commodity_id)
    const parsed = parseThousandTomanInput(commissionInputs.value[key] ?? '')
    if (parsed.error) {
      commissionError.value = parsed.error
      return
    }
    if (parsed.toman === null) delete defaultCommissionsToman[key]
    else defaultCommissionsToman[key] = parsed.toman
  }
  commissionsSaving.value = true
  try {
    const updated = await updateBrokerStorefront({
      default_commission_rate: 0,
      default_commissions_toman: defaultCommissionsToman,
    })
    syncCommissionInputs(updated.default_commissions_toman ?? defaultCommissionsToman)
    lastCommissionsSnapshot = commissionsSnapshot(updated)
    commissionNotice.value = 'کارمزد پیش‌فرض کالاها ذخیره شد.'
    emit('saved', updated)
  } catch (caught) {
    commissionError.value =
      caught instanceof Error && caught.message
        ? caught.message
        : 'ذخیره کارمزد پیش‌فرض ممکن نشد.'
  } finally {
    commissionsSaving.value = false
  }
}

/* Card 2: market schedule & settlement calendar */
const scheduleEnabled = ref(Boolean(props.storefront.trading_schedule_enabled))
const tradingDays = ref<string[]>(normalizeTradingDayTokens(props.storefront.trading_days))
const tradingOpenTime = ref(props.storefront.trading_open_time ?? '')
const tradingCloseTime = ref(props.storefront.trading_close_time ?? '')
const cashCutoffTime = ref(props.storefront.cash_cutoff_time ?? '')
const tomorrowWeekdayOverride = ref(props.storefront.tomorrow_weekday_override ?? '')
const tomorrowDateOverride = ref(props.storefront.tomorrow_date_override ?? '')
const dayAfterWeekdayOverride = ref(props.storefront.day_after_weekday_override ?? '')
const dayAfterDateOverride = ref(props.storefront.day_after_date_override ?? '')
const scheduleSaving = ref(false)
const scheduleError = ref<string | null>(null)
const scheduleNotice = ref<string | null>(null)

const tradingDaysError = computed(() =>
  tradingDays.value.length === 0 ? 'حداقل یک روز مجاز معامله باید انتخاب شود.' : null,
)

const tradingHoursError = computed(() => {
  if (!scheduleEnabled.value) return null
  if (!tradingOpenTime.value.trim() || !tradingCloseTime.value.trim()) {
    return 'در صورت فعال بودن زمان‌بندی، ساعت شروع و پایان معاملات الزامی است.'
  }
  const open = parseHhmm(tradingOpenTime.value)
  const close = parseHhmm(tradingCloseTime.value)
  if (!open || !close) return 'ساعت باید در قالب HH:MM باشد (مثلاً 09:00).'
  if (open >= close) return 'ساعت شروع معاملات باید قبل از ساعت پایان باشد.'
  return null
})

const cashCutoffError = computed(() => {
  const value = cashCutoffTime.value.trim()
  if (!value) return null
  return parseHhmm(value) ? null : 'ساعت باید در قالب HH:MM باشد (مثلاً 15:00).'
})

const tomorrowDateError = computed(() => {
  const value = tomorrowDateOverride.value.trim()
  if (!value) return null
  return normalizeJalaliDate(value) ? null : 'تاریخ باید در قالب YYYY/MM/DD باشد (مثلاً 1405/09/27).'
})

const dayAfterDateError = computed(() => {
  const value = dayAfterDateOverride.value.trim()
  if (!value) return null
  return normalizeJalaliDate(value) ? null : 'تاریخ باید در قالب YYYY/MM/DD باشد (مثلاً 1405/09/28).'
})

const suggestedTomorrowLabel = computed(
  () => props.storefront.settlement_calendar?.suggested_tomorrow?.label ?? '',
)
const suggestedDayAfterLabel = computed(
  () => props.storefront.settlement_calendar?.suggested_day_after?.label ?? '',
)

const scheduleStatusLabel = computed(() => {
  if (!props.storefront.trading_schedule_enabled) return ''
  if (props.storefront.is_trading_open && !props.storefront.effective_trading_open) {
    return props.storefront.trading_status?.reason_label_fa || 'خارج از برنامه'
  }
  return ''
})

function toggleTradingDay(token: string) {
  const current = tradingDays.value
  if (current.includes(token)) {
    if (current.length <= 1) return
    tradingDays.value = current.filter((item) => item !== token)
  } else {
    const selected = new Set([...current, token])
    tradingDays.value = WEEKDAY_TOKENS.filter((item) => selected.has(item))
  }
  scheduleError.value = null
  scheduleNotice.value = null
}

function resetSettlementOverrides() {
  tomorrowWeekdayOverride.value = ''
  tomorrowDateOverride.value = ''
  dayAfterWeekdayOverride.value = ''
  dayAfterDateOverride.value = ''
  scheduleError.value = null
  scheduleNotice.value = null
}

function syncSchedule(s: BrokerStorefront) {
  scheduleEnabled.value = Boolean(s.trading_schedule_enabled)
  tradingDays.value = normalizeTradingDayTokens(s.trading_days)
  tradingOpenTime.value = s.trading_open_time ?? ''
  tradingCloseTime.value = s.trading_close_time ?? ''
  cashCutoffTime.value = s.cash_cutoff_time ?? ''
  tomorrowWeekdayOverride.value = s.tomorrow_weekday_override ?? ''
  tomorrowDateOverride.value = s.tomorrow_date_override ?? ''
  dayAfterWeekdayOverride.value = s.day_after_weekday_override ?? ''
  dayAfterDateOverride.value = s.day_after_date_override ?? ''
}

async function saveSchedule() {
  if (scheduleSaving.value) return
  scheduleError.value = null
  scheduleNotice.value = null
  if (tradingDaysError.value) {
    scheduleError.value = tradingDaysError.value
    return
  }
  if (tradingHoursError.value) {
    scheduleError.value = tradingHoursError.value
    return
  }
  if (cashCutoffError.value) {
    scheduleError.value = cashCutoffError.value
    return
  }
  if (tomorrowDateError.value) {
    scheduleError.value = tomorrowDateError.value
    return
  }
  if (dayAfterDateError.value) {
    scheduleError.value = dayAfterDateError.value
    return
  }
  scheduleSaving.value = true
  try {
    const updated = await updateBrokerStorefront({
      trading_schedule_enabled: scheduleEnabled.value,
      trading_days: tradingDays.value.join(','),
      trading_open_time: parseHhmm(tradingOpenTime.value),
      trading_close_time: parseHhmm(tradingCloseTime.value),
      cash_cutoff_time: parseHhmm(cashCutoffTime.value),
      tomorrow_weekday_override: tomorrowWeekdayOverride.value || null,
      tomorrow_date_override: normalizeJalaliDate(tomorrowDateOverride.value),
      day_after_weekday_override: dayAfterWeekdayOverride.value || null,
      day_after_date_override: normalizeJalaliDate(dayAfterDateOverride.value),
    })
    syncSchedule(updated)
    lastScheduleSnapshot = scheduleSnapshot(updated)
    scheduleNotice.value = 'برنامه بازار ذخیره شد.'
    emit('saved', updated)
  } catch (caught) {
    scheduleError.value =
      caught instanceof Error && caught.message ? caught.message : 'ذخیره برنامه بازار ممکن نشد.'
  } finally {
    scheduleSaving.value = false
  }
}

const showChecklist = computed(
  () =>
    props.commoditiesTotal === 0 ||
    props.storefront.active_customer_count === 0 ||
    !props.storefront.is_trading_open,
)

/* Card 3: global messages */
const marketHeaderMessage = ref(props.storefront.market_header_message ?? '')
const entryNoticeMessage = ref(props.storefront.entry_notice_message ?? '')
const messagesSaving = ref(false)
const messagesError = ref<string | null>(null)
const messagesNotice = ref<string | null>(null)

const messagesErrorText = computed(() => {
  if (marketHeaderMessage.value.trim().length > 500) {
    return 'پیام سربرگ بازار حداکثر ۵۰۰ کاراکتر است.'
  }
  if (entryNoticeMessage.value.trim().length > 1000) {
    return 'متن پنجره ورود حداکثر ۱۰۰۰ کاراکتر است.'
  }
  return null
})

function syncMessages(s: BrokerStorefront) {
  marketHeaderMessage.value = s.market_header_message ?? ''
  entryNoticeMessage.value = s.entry_notice_message ?? ''
}

async function saveMessages() {
  if (messagesSaving.value) return
  messagesError.value = null
  messagesNotice.value = null
  if (messagesErrorText.value) {
    messagesError.value = messagesErrorText.value
    return
  }
  messagesSaving.value = true
  try {
    const updated = await updateBrokerStorefront({
      market_header_message: marketHeaderMessage.value.trim() || null,
      entry_notice_message: entryNoticeMessage.value.trim() || null,
    })
    syncMessages(updated)
    lastMessagesSnapshot = messagesSnapshot(updated)
    messagesNotice.value = 'پیام‌های عمومی ذخیره شد.'
    emit('saved', updated)
  } catch (caught) {
    messagesError.value =
      caught instanceof Error && caught.message ? caught.message : 'ذخیره پیام‌های عمومی ممکن نشد.'
  } finally {
    messagesSaving.value = false
  }
}

/* Cross-card sync: only sync a card when its own server fields change */
function commissionsSnapshot(s: BrokerStorefront): string {
  return JSON.stringify(s.default_commissions_toman ?? {})
}

function scheduleSnapshot(s: BrokerStorefront): string {
  return JSON.stringify([
    s.trading_schedule_enabled,
    s.trading_days,
    s.trading_open_time,
    s.trading_close_time,
    s.cash_cutoff_time,
    s.tomorrow_weekday_override,
    s.tomorrow_date_override,
    s.day_after_weekday_override,
    s.day_after_date_override,
  ])
}

function messagesSnapshot(s: BrokerStorefront): string {
  return JSON.stringify([s.market_header_message, s.entry_notice_message])
}

let lastCommissionsSnapshot = commissionsSnapshot(props.storefront)
let lastScheduleSnapshot = scheduleSnapshot(props.storefront)
let lastMessagesSnapshot = messagesSnapshot(props.storefront)

syncCommissionInputs(props.storefront.default_commissions_toman)
syncSchedule(props.storefront)
syncMessages(props.storefront)

watch(
  () => props.storefront,
  (next, prev) => {
    if (!next) return
    if (!prev || prev.id !== next.id) {
      syncCommissionInputs(next.default_commissions_toman)
      syncSchedule(next)
      syncMessages(next)
      lastCommissionsSnapshot = commissionsSnapshot(next)
      lastScheduleSnapshot = scheduleSnapshot(next)
      lastMessagesSnapshot = messagesSnapshot(next)
      return
    }
    const nextCommissions = commissionsSnapshot(next)
    if (nextCommissions !== lastCommissionsSnapshot) {
      lastCommissionsSnapshot = nextCommissions
      syncCommissionInputs(next.default_commissions_toman)
    }
    const nextSchedule = scheduleSnapshot(next)
    if (nextSchedule !== lastScheduleSnapshot) {
      lastScheduleSnapshot = nextSchedule
      syncSchedule(next)
    }
    const nextMessages = messagesSnapshot(next)
    if (nextMessages !== lastMessagesSnapshot) {
      lastMessagesSnapshot = nextMessages
      syncMessages(next)
    }
  },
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

    <section class="broker-overview__card" data-testid="overview-commissions-card">
      <header class="broker-overview__card-head">
        <div class="broker-overview__card-copy">
          <h3>کارمزد پیش‌فرض هر کالا (هزار تومان)</h3>
          <p class="broker-overview__card-subtitle">
            عدد را به هزار تومان وارد کنید (مثلاً ۳۰۰ یعنی ۳۰۰٬۰۰۰ تومان). برای مشتریانی که کارمزد اختصاصی ندارند اعمال می‌شود.
          </p>
        </div>
      </header>

      <p
        v-if="!sortedCommodities.length"
        class="broker-overview__empty"
        data-testid="overview-commissions-empty"
      >
        {{
          props.commoditiesLoading
            ? 'در حال دریافت فهرست کالاها...'
            : 'ابتدا از تب «کالاها» کالا اضافه کنید'
        }}
      </p>
      <div v-else class="broker-overview__commission-grid">
        <div
          v-for="coin in sortedCommodities"
          :key="coin.commodity_id"
          class="broker-overview__commission-field"
        >
          <AppFormField
            :label="commodityLabel(coin)"
            :error="commissionFieldError(coin.commodity_id) ?? undefined"
          >
            <AppInput
              dir="ltr"
              inputmode="decimal"
              placeholder="مثلاً 300"
              :model-value="commissionInputs[String(coin.commodity_id)] ?? ''"
              :invalid="Boolean(commissionFieldError(coin.commodity_id))"
              :data-testid="`overview-commission-${coin.commodity_id}`"
              @update:model-value="setCommissionInput(coin.commodity_id, String($event))"
            />
          </AppFormField>
          <p
            class="broker-overview__readout"
            :class="{ 'is-invalid': commissionFieldError(coin.commodity_id) }"
            :data-testid="`overview-commission-preview-${coin.commodity_id}`"
          >
            {{ commissionPreview(coin.commodity_id) }}
          </p>
        </div>
      </div>

      <p
        v-if="commissionError"
        class="broker-overview__error"
        role="alert"
        data-testid="overview-commissions-error"
      >
        {{ commissionError }}
      </p>
      <p
        v-else-if="commissionNotice"
        class="broker-overview__success"
        role="status"
        data-testid="overview-commissions-notice"
      >
        {{ commissionNotice }}
      </p>

      <div class="broker-overview__actions">
        <AppButton
          type="button"
          :loading="commissionsSaving"
          :disabled="commissionsSaving || !sortedCommodities.length"
          data-testid="overview-commissions-save"
          @click="saveCommissions"
        >
          ذخیره کارمزد پیش‌فرض
        </AppButton>
      </div>
    </section>
    <section class="broker-overview__card" data-testid="overview-schedule-card">
      <header class="broker-overview__card-head">
        <div class="broker-overview__card-copy">
          <h3>زمان‌بندی بازار و تقویم تسویه (همه مشتریان)</h3>
        </div>
      </header>

      <AppSwitch
        :model-value="scheduleEnabled"
        label="اعمال خودکار روزها و ساعات معامله"
        description="وقتی فعال باشد، پذیرش سفارش فقط در روزها و ساعت‌های انتخاب‌شده باز است."
        data-testid="trading-schedule-enabled"
        @update:model-value="scheduleEnabled = $event"
      />

      <AppFormField
        label="روزهای مجاز معامله"
        hint="حداقل یک روز را انتخاب کنید."
        :error="tradingDaysError ?? undefined"
      >
        <div class="broker-overview__days" role="group" aria-label="روزهای مجاز معامله">
          <button
            v-for="day in WEEKDAY_DAYS"
            :key="day.token"
            type="button"
            class="broker-overview__day"
            :class="{ 'is-active': tradingDays.includes(day.token) }"
            :aria-pressed="tradingDays.includes(day.token)"
            :data-testid="`trading-day-${day.token}`"
            @click="toggleTradingDay(day.token)"
          >
            {{ day.label }}
          </button>
        </div>
      </AppFormField>

      <div class="broker-overview__time-row">
        <AppFormField label="ساعت شروع معاملات" hint="قالب ۲۴ ساعته HH:MM، مثال: 09:00">
          <AppInput
            dir="ltr"
            inputmode="numeric"
            maxlength="5"
            placeholder="09:00"
            data-testid="trading-open-time"
            :invalid="Boolean(scheduleEnabled && tradingHoursError)"
            :model-value="tradingOpenTime"
            @update:model-value="tradingOpenTime = String($event)"
          />
        </AppFormField>
        <AppFormField label="ساعت پایان معاملات" hint="قالب ۲۴ ساعته HH:MM، مثال: 17:00">
          <AppInput
            dir="ltr"
            inputmode="numeric"
            maxlength="5"
            placeholder="17:00"
            data-testid="trading-close-time"
            :invalid="Boolean(scheduleEnabled && tradingHoursError)"
            :model-value="tradingCloseTime"
            @update:model-value="tradingCloseTime = String($event)"
          />
        </AppFormField>
      </div>
      <p
        v-if="scheduleEnabled && tradingHoursError"
        class="broker-overview__error"
        role="alert"
        data-testid="trading-hours-error"
      >
        {{ tradingHoursError }}
      </p>

      <AppFormField
        label="ساعت پایان ردیف نقد"
        hint="پس از این ساعت به وقت تهران، ردیف «نقد» از تابلوی مشتریان حذف می‌شود. خالی بگذارید تا محدودیتی اعمال نشود."
        :error="cashCutoffError ?? undefined"
      >
        <AppInput
          dir="ltr"
          inputmode="numeric"
          maxlength="5"
          placeholder="15:00"
          data-testid="cash-cutoff-time"
          :invalid="Boolean(cashCutoffError)"
          :model-value="cashCutoffTime"
          @update:model-value="cashCutoffTime = String($event)"
        />
      </AppFormField>
      <div class="broker-overview__suggestion" data-testid="settlement-suggestion">
        <div class="broker-overview__suggestion-copy">
          <strong>پیشنهاد خودکار سیستم</strong>
          <span>فردا: {{ suggestedTomorrowLabel || '—' }}</span>
          <span>پس‌فردا: {{ suggestedDayAfterLabel || '—' }}</span>
        </div>
        <AppButton
          type="button"
          size="sm"
          variant="tonal"
          data-testid="reset-settlement-overrides"
          @click="resetSettlementOverrides"
        >
          اعمال پیشنهاد خودکار سیستم
        </AppButton>
      </div>

      <div class="broker-overview__settlement-grid">
        <div class="broker-overview__settlement-col">
          <h4>فردا</h4>
          <AppFormField label="روز هفته فردا">
            <AppSelect
              :model-value="tomorrowWeekdayOverride"
              :options="WEEKDAY_SELECT_OPTIONS"
              data-testid="tomorrow-weekday-override"
              @update:model-value="tomorrowWeekdayOverride = String($event)"
            />
          </AppFormField>
          <AppFormField
            label="تاریخ فردا (شمسی)"
            hint="در صورت خالی بودن، تاریخ پیشنهادی سیستم اعمال می‌شود."
            :error="tomorrowDateError ?? undefined"
          >
            <AppInput
              dir="ltr"
              maxlength="10"
              placeholder="1405/09/27"
              data-testid="tomorrow-date-override"
              :invalid="Boolean(tomorrowDateError)"
              :model-value="tomorrowDateOverride"
              @update:model-value="tomorrowDateOverride = String($event)"
            />
          </AppFormField>
        </div>

        <div class="broker-overview__settlement-col">
          <h4>پس‌فردا</h4>
          <AppFormField label="روز هفته پس‌فردا">
            <AppSelect
              :model-value="dayAfterWeekdayOverride"
              :options="WEEKDAY_SELECT_OPTIONS"
              data-testid="day-after-weekday-override"
              @update:model-value="dayAfterWeekdayOverride = String($event)"
            />
          </AppFormField>
          <AppFormField
            label="تاریخ پس‌فردا (شمسی)"
            hint="در صورت خالی بودن، تاریخ پیشنهادی سیستم اعمال می‌شود."
            :error="dayAfterDateError ?? undefined"
          >
            <AppInput
              dir="ltr"
              maxlength="10"
              placeholder="1405/09/28"
              data-testid="day-after-date-override"
              :invalid="Boolean(dayAfterDateError)"
              :model-value="dayAfterDateOverride"
              @update:model-value="dayAfterDateOverride = String($event)"
            />
          </AppFormField>
        </div>
      </div>

      <p
        v-if="scheduleStatusLabel"
        class="broker-overview__note"
        data-testid="overview-schedule-status"
      >
        {{ scheduleStatusLabel }}
      </p>
      <p
        v-if="scheduleError"
        class="broker-overview__error"
        role="alert"
        data-testid="overview-schedule-error"
      >
        {{ scheduleError }}
      </p>
      <p
        v-else-if="scheduleNotice"
        class="broker-overview__success"
        role="status"
        data-testid="overview-schedule-notice"
      >
        {{ scheduleNotice }}
      </p>

      <div class="broker-overview__actions">
        <AppButton
          type="button"
          :loading="scheduleSaving"
          :disabled="scheduleSaving"
          data-testid="overview-schedule-save"
          @click="saveSchedule"
        >
          ذخیره برنامه بازار
        </AppButton>
      </div>
    </section>
    <section class="broker-overview__card" data-testid="overview-messages-card">
      <header class="broker-overview__card-head">
        <div class="broker-overview__card-copy">
          <h3>پیام‌های عمومی همه مشتریان</h3>
        </div>
      </header>

      <AppFormField
        label="پیام سربرگ صفحه بازار"
        hint="اختیاری؛ حداکثر ۵۰۰ کاراکتر؛ در بالای صفحه بازار همه مشتریان نمایش داده می‌شود."
      >
        <AppTextarea
          rows="3"
          maxlength="500"
          data-testid="market-header-message"
          :model-value="marketHeaderMessage"
          @update:model-value="marketHeaderMessage = String($event)"
        />
      </AppFormField>

      <AppFormField
        label="متن پنجره ورود مشتریان"
        hint="اختیاری؛ حداکثر ۱۰۰۰ کاراکتر؛ همراه با تاریخ‌های فردا و پس‌فردا نمایش داده می‌شود و تا تأیید مشتری، مشاهده بازار را مسدود می‌کند."
      >
        <AppTextarea
          rows="4"
          maxlength="1000"
          data-testid="entry-notice-message"
          :model-value="entryNoticeMessage"
          @update:model-value="entryNoticeMessage = String($event)"
        />
      </AppFormField>

      <p class="broker-overview__card-subtitle" data-testid="overview-messages-hint">
        برای تعیین پیام اختصاصی یک مشتری، از تب «مشتری» همان مشتری را ویرایش کنید.
      </p>

      <p
        v-if="messagesError"
        class="broker-overview__error"
        role="alert"
        data-testid="overview-messages-error"
      >
        {{ messagesError }}
      </p>
      <p
        v-else-if="messagesNotice"
        class="broker-overview__success"
        role="status"
        data-testid="overview-messages-notice"
      >
        {{ messagesNotice }}
      </p>

      <div class="broker-overview__actions">
        <AppButton
          type="button"
          :loading="messagesSaving"
          :disabled="messagesSaving"
          data-testid="overview-messages-save"
          @click="saveMessages"
        >
          ذخیره پیام‌های عمومی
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

.broker-overview__card-copy {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.25rem;
}

.broker-overview__card-subtitle {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: 1.7;
}

.broker-overview__empty {
  margin: 0;
  padding: 0.65rem 0.75rem;
  border: 1px dashed var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__commission-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 0.65rem;
}

.broker-overview__commission-field {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.25rem;
}

.broker-overview__readout {
  margin: 0;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: 1.6;
}

.broker-overview__readout.is-invalid {
  color: var(--md-sys-color-error);
}

.broker-overview__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__success {
  margin: 0;
  color: var(--md-ext-color-success);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__note {
  margin: 0;
  padding: 0.55rem 0.7rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-ext-color-warning-container);
  color: var(--md-ext-color-on-warning-container);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__days {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.broker-overview__day {
  min-block-size: 40px;
  padding: 0.35rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-on-surface-variant);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 600;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.broker-overview__day.is-active {
  border-color: transparent;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-weight: 700;
}

.broker-overview__day:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.broker-overview__time-row,
.broker-overview__settlement-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 0.65rem;
  align-items: start;
}

.broker-overview__settlement-col {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.65rem;
  padding: 0.7rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
}

.broker-overview__settlement-col h4 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.broker-overview__suggestion {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  padding: 0.7rem 0.8rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
}

.broker-overview__suggestion-copy {
  display: flex;
  min-inline-size: 0;
  flex-direction: column;
  gap: 0.2rem;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-overview__suggestion-copy strong {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-label-large-size);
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

