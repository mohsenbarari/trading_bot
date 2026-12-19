<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Copy, Share2 } from 'lucide-vue-next'
import {
  AppButton,
  AppFormField,
  AppInput,
  AppResponsiveDialog,
  AppStatusBadge,
  AppTextarea,
} from '../ui'
import {
  createBrokerCustomer,
  type BrokerCustomer,
  type BrokerStorefront,
  type BrokerStorefrontCommodity,
} from '../../services/brokerStorefrontApi'
import {
  formatExactToman,
  parseThousandTomanInput,
  tomanToThousandInput,
} from '../../utils/brokerCommissionUnit'
import { normalizeAsciiDigits } from '../../utils/digits'

type InviteStep = 'form' | 'share'

const props = withDefaults(
  defineProps<{
    open: boolean
    mode: 'create' | 'share'
    storefront: BrokerStorefront
    customer?: BrokerCustomer | null
    justCreated?: boolean
    commodities?: BrokerStorefrontCommodity[]
    commoditiesLoading?: boolean
    defaultCommissionsToman?: Record<string, number>
  }>(),
  {
    customer: null,
    justCreated: false,
    commodities: () => [],
    commoditiesLoading: false,
    defaultCommissionsToman: () => ({}),
  },
)

const emit = defineEmits<{
  'update:open': [value: boolean]
  created: [customer: BrokerCustomer]
}>()

const step = ref<InviteStep>('form')
const activeCustomer = ref<BrokerCustomer | null>(null)
const justCreatedState = ref(false)

const fullName = ref('')
const mobile = ref('')
const commodityCommissions = ref<Record<string, string>>({})
const overriddenCoins = ref<Set<string>>(new Set())
const minQuantity = ref('')
const maxQuantity = ref('')
const dailyTrades = ref('')
const notes = ref('')
const customHeader = ref('')
const customNotice = ref('')
const formError = ref<string | null>(null)
const saving = ref(false)

const copied = ref(false)
const shareError = ref<string | null>(null)
let copyTimer: ReturnType<typeof setTimeout> | null = null

const dialogTitle = computed(() =>
  props.mode === 'share' || step.value === 'share' ? 'دعوت مشتری' : 'افزودن مشتری',
)

const dialogDescription = computed(() =>
  step.value === 'share'
    ? 'متن زیر را کپی کنید و از طریق پیامک، واتساپ یا تلگرام برای مشتری بفرستید.'
    : 'این مشتری فقط برای وب‌اپ اختصاصی شما ثبت می‌شود و ورود او با کد پیامکی است.',
)

const canNativeShare = computed(
  () => typeof navigator !== 'undefined' && typeof navigator.share === 'function',
)

const shareMobile = computed(() => {
  const target = activeCustomer.value
  if (!target) return ''
  return target.normalized_mobile_number || normalizeMobile(target.mobile_number)
})

const inviteMessage = computed(() => {
  const target = activeCustomer.value
  if (!target) return ''
  return [
    `سلام ${target.full_name} عزیز،`,
    `دسترسی شما به وب‌اپ اختصاصی «${props.storefront.brand_name}» فعال شد.`,
    'برای مشاهده نرخ‌های لحظه‌ای و ثبت سفارش، وارد آدرس زیر شوید و با شماره موبایل خود کد ورود پیامکی دریافت کنید:',
    props.storefront.full_url,
  ].join('\n')
})

const sortedCommodities = computed(() =>
  [...(props.commodities ?? [])].sort(
    (left, right) =>
      left.display_order - right.display_order || left.id - right.id,
  ),
)

function defaultCommissionForCoin(coin: BrokerStorefrontCommodity): number {
  return props.defaultCommissionsToman?.[String(coin.commodity_id)] ?? 0
}

function setOverridden(key: string, overridden: boolean) {
  const next = new Set(overriddenCoins.value)
  if (overridden) next.add(key)
  else next.delete(key)
  overriddenCoins.value = next
}

function commissionFieldError(coin: BrokerStorefrontCommodity): string | null {
  return parseThousandTomanInput(commodityCommissions.value[String(coin.commodity_id)] ?? '').error
}

function commissionPreview(coin: BrokerStorefrontCommodity): string {
  const parsed = parseThousandTomanInput(
    commodityCommissions.value[String(coin.commodity_id)] ?? '',
  )
  if (parsed.error) return parsed.error
  return formatExactToman(parsed.toman ?? 0)
}

function commissionStatusLabel(coin: BrokerStorefrontCommodity): string {
  return overriddenCoins.value.has(String(coin.commodity_id)) ? 'اختصاصی مشتری' : 'پیش‌فرض کالا'
}

function setCommodityCommission(coin: BrokerStorefrontCommodity, value: string) {
  const key = String(coin.commodity_id)
  commodityCommissions.value = {
    ...commodityCommissions.value,
    [key]: value,
  }
  formError.value = null
  const parsed = parseThousandTomanInput(value)
  if (parsed.error) return
  const defaultToman = defaultCommissionForCoin(coin)
  if (
    overriddenCoins.value.has(key) ||
    (parsed.toman !== null && parsed.toman !== defaultToman)
  ) {
    setOverridden(key, true)
  }
}

function resetCommissionOverride(coin: BrokerStorefrontCommodity) {
  const key = String(coin.commodity_id)
  commodityCommissions.value = {
    ...commodityCommissions.value,
    [key]: tomanToThousandInput(defaultCommissionForCoin(coin)),
  }
  setOverridden(key, false)
  formError.value = null
}

function initCommodityCommissions(customer: BrokerCustomer | null = null) {
  const explicit = customer?.commodity_commissions_toman ?? {}
  const next: Record<string, string> = {}
  const overridden = new Set<string>()
  for (const coin of sortedCommodities.value) {
    const key = String(coin.commodity_id)
    if (key in explicit) {
      next[key] = tomanToThousandInput(explicit[key])
      if (explicit[key] !== defaultCommissionForCoin(coin)) overridden.add(key)
    } else {
      next[key] = tomanToThousandInput(defaultCommissionForCoin(coin))
    }
  }
  for (const [key, value] of Object.entries(explicit)) {
    if (!(key in next)) next[key] = tomanToThousandInput(value)
  }
  commodityCommissions.value = next
  overriddenCoins.value = overridden
}

function ensureCommodityCommissions() {
  const next = { ...commodityCommissions.value }
  for (const coin of sortedCommodities.value) {
    const key = String(coin.commodity_id)
    if (!(key in next)) next[key] = tomanToThousandInput(defaultCommissionForCoin(coin))
  }
  commodityCommissions.value = next
}

watch(
  () =>
    [
      props.open,
      step.value,
      sortedCommodities.value.map((coin) => `${coin.commodity_id}:${coin.id}`).join(','),
      JSON.stringify(props.defaultCommissionsToman ?? {}),
    ] as const,
  ([open, currentStep]) => {
    if (!open || currentStep !== 'form') return
    ensureCommodityCommissions()
  },
)

function buildCommodityCommissionsPayload(): Record<string, number> {
  const result: Record<string, number> = {}
  for (const key of overriddenCoins.value) {
    const parsed = parseThousandTomanInput(commodityCommissions.value[key] ?? '')
    if (!parsed.error && parsed.toman !== null) result[key] = parsed.toman
  }
  return result
}

const formErrorText = computed(() => {
  if (!fullName.value.trim()) return 'نام کامل مشتری الزامی است.'
  if (!normalizeMobile(mobile.value)) return 'شماره موبایل مشتری الزامی است.'
  for (const coin of sortedCommodities.value) {
    const parsed = parseThousandTomanInput(
      commodityCommissions.value[String(coin.commodity_id)] ?? '',
    )
    if (parsed.error) return parsed.error
  }
  const min = parseOptionalNumber(minQuantity.value)
  const max = parseOptionalNumber(maxQuantity.value)
  if (
    (min !== null && (!Number.isFinite(min) || min <= 0)) ||
    (max !== null && (!Number.isFinite(max) || max <= 0))
  ) {
    return 'حداقل و حداکثر مقدار معامله باید بزرگ‌تر از صفر باشد.'
  }
  if (min !== null && max !== null && min > max) {
    return 'حداقل مقدار نباید بیشتر از حداکثر مقدار باشد.'
  }
  if (dailyTrades.value.trim()) {
    const daily = Number(normalizeAsciiDigits(dailyTrades.value).trim())
    if (!Number.isInteger(daily) || daily < 0) {
      return 'سقف معاملات روزانه باید عدد صحیح نامنفی باشد.'
    }
  }
  if (notes.value.trim().length > 300) {
    return 'یادداشت حداکثر ۳۰۰ کاراکتر است.'
  }
  if (customHeader.value.trim().length > 500) {
    return 'پیام هدر اختصاصی حداکثر ۵۰۰ کاراکتر است.'
  }
  if (customNotice.value.trim().length > 1000) {
    return 'متن پنجره ورود اختصاصی حداکثر ۱۰۰۰ کاراکتر است.'
  }
  return null
})

function parseOptionalNumber(value: string): number | null {
  const trimmed = normalizeAsciiDigits(value).trim()
  if (!trimmed) return null
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) ? parsed : Number.NaN
}

function normalizeMobile(value: string): string {
  return normalizeAsciiDigits(value).replace(/[\s-]/g, '').trim()
}

function clearCopyTimer() {
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
}

function resetForm() {
  fullName.value = ''
  mobile.value = ''
  commodityCommissions.value = {}
  overriddenCoins.value = new Set()
  minQuantity.value = ''
  maxQuantity.value = ''
  dailyTrades.value = ''
  notes.value = ''
  customHeader.value = ''
  customNotice.value = ''
  formError.value = null
}

function resetForOpen() {
  clearCopyTimer()
  copied.value = false
  shareError.value = null
  formError.value = null
  saving.value = false
  resetForm()
  if (props.mode === 'share' && props.customer) {
    activeCustomer.value = props.customer
    justCreatedState.value = Boolean(props.justCreated)
    step.value = 'share'
  } else {
    activeCustomer.value = null
    justCreatedState.value = false
    step.value = 'form'
    initCommodityCommissions(props.customer ?? null)
  }
}

watch(
  () => [props.open, props.mode, props.customer?.id ?? null] as const,
  ([open]) => {
    if (open) resetForOpen()
    else clearCopyTimer()
  },
  { immediate: true },
)
async function submitCreate() {
  if (saving.value) return
  const validation = formErrorText.value
  if (validation) {
    formError.value = validation
    return
  }
  saving.value = true
  formError.value = null
  shareError.value = null
  try {
    const created = await createBrokerCustomer({
      full_name: fullName.value.trim(),
      mobile_number: normalizeMobile(mobile.value),
      commission_rate: null,
      commodity_commissions_toman: buildCommodityCommissionsPayload(),
      min_trade_quantity: parseOptionalNumber(minQuantity.value),
      max_trade_quantity: parseOptionalNumber(maxQuantity.value),
      max_daily_trades: dailyTrades.value.trim()
        ? Number(normalizeAsciiDigits(dailyTrades.value).trim())
        : null,
      notes: notes.value.trim() || null,
      custom_market_header_message: customHeader.value.trim() || null,
      custom_entry_notice_message: customNotice.value.trim() || null,
    })
    activeCustomer.value = created
    justCreatedState.value = true
    step.value = 'share'
    copied.value = false
    emit('created', created)
  } catch (caught) {
    formError.value =
      caught instanceof Error && caught.message ? caught.message : 'ذخیره مشتری ممکن نشد.'
  } finally {
    saving.value = false
  }
}

async function copyInvite() {
  const text = inviteMessage.value
  if (!text) return
  shareError.value = null
  try {
    if (
      typeof navigator === 'undefined' ||
      !navigator.clipboard ||
      typeof navigator.clipboard.writeText !== 'function'
    ) {
      throw new Error('clipboard unavailable')
    }
    await navigator.clipboard.writeText(text)
    copied.value = true
    clearCopyTimer()
    copyTimer = setTimeout(() => {
      copied.value = false
      copyTimer = null
    }, 2000)
  } catch {
    copied.value = false
    shareError.value = 'کپی خودکار ممکن نشد؛ متن بالا را به‌صورت دستی کپی کنید.'
  }
}

async function nativeShare() {
  if (typeof navigator === 'undefined' || typeof navigator.share !== 'function') return
  shareError.value = null
  try {
    await navigator.share({
      title: props.storefront.brand_name,
      text: inviteMessage.value,
      url: props.storefront.full_url,
    })
  } catch (caught) {
    const name =
      caught && typeof caught === 'object' ? (caught as { name?: string }).name : undefined
    if (name === 'AbortError') return
    shareError.value = 'اشتراک‌گذاری ممکن نشد.'
  }
}

function requestClose() {
  if (saving.value) return
  clearCopyTimer()
  emit('update:open', false)
}

onBeforeUnmount(() => {
  clearCopyTimer()
})
</script>

<template>
  <AppResponsiveDialog
    :open="open"
    :title="dialogTitle"
    :description="dialogDescription"
    @close="requestClose"
  >
    <form
      v-if="step === 'form'"
      class="broker-invite__form"
      novalidate
      @submit.prevent="submitCreate"
    >
      <AppFormField label="نام کامل مشتری">
        <AppInput v-model="fullName" maxlength="120" data-testid="invite-customer-name" />
      </AppFormField>
      <AppFormField
        label="شماره موبایل (برای ورود پیامکی)"
        hint="ارقام فارسی و لاتین هر دو پذیرفته می‌شود."
      >
        <AppInput
          v-model="mobile"
          dir="ltr"
          inputmode="tel"
          data-testid="invite-customer-mobile"
        />
      </AppFormField>

      <div class="broker-invite__commission" data-testid="invite-commission-section">
        <h4>کارمزد اختصاصی هر کالا (هزار تومان)</h4>
        <p class="broker-invite__commission-hint">
          عدد را به هزار تومان وارد کنید (مثلاً ۳۰۰ یعنی ۳۰۰٬۰۰۰ تومان). ورودی‌ها با پیش‌فرض هر کالا پر شده‌اند؛ برای کارمزد اختصاصی، عدد را تغییر دهید.
        </p>
        <p
          v-if="!sortedCommodities.length"
          class="broker-invite__commission-empty"
        >
          {{
            props.commoditiesLoading
              ? 'در حال دریافت فهرست کالاها...'
              : 'ابتدا از تب کالاها، کالاها را همگام‌سازی کنید'
          }}
        </p>
        <div v-else class="broker-invite__commission-grid">
          <div
            v-for="coin in sortedCommodities"
            :key="coin.commodity_id"
            class="broker-invite__commission-field"
          >
            <AppFormField
              :label="coin.display_name || coin.commodity_name || `کالا #${coin.commodity_id}`"
              :error="commissionFieldError(coin) ?? undefined"
            >
              <AppInput
                dir="ltr"
                inputmode="decimal"
                placeholder="مثلاً 300"
                :invalid="Boolean(commissionFieldError(coin))"
                :model-value="commodityCommissions[String(coin.commodity_id)] ?? ''"
                :data-testid="`invite-customer-commission-${coin.commodity_id}`"
                @update:model-value="setCommodityCommission(coin, String($event))"
              />
            </AppFormField>
            <p
              class="broker-invite__commission-preview"
              :class="{ 'is-invalid': Boolean(commissionFieldError(coin)) }"
              :data-testid="`invite-customer-commission-preview-${coin.commodity_id}`"
            >
              {{ commissionPreview(coin) }}
            </p>
            <div class="broker-invite__commission-meta">
              <AppStatusBadge
                :tone="overriddenCoins.has(String(coin.commodity_id)) ? 'info' : 'neutral'"
                :data-testid="`invite-customer-commission-status-${coin.commodity_id}`"
              >
                {{ commissionStatusLabel(coin) }}
              </AppStatusBadge>
              <AppButton
                v-if="overriddenCoins.has(String(coin.commodity_id))"
                type="button"
                size="sm"
                variant="ghost"
                :data-testid="`invite-customer-commission-reset-${coin.commodity_id}`"
                @click="resetCommissionOverride(coin)"
              >
                بازگشت به پیش‌فرض
              </AppButton>
            </div>
          </div>
        </div>
      </div>

      <details class="broker-invite__advanced">
        <summary>تنظیمات اختیاری سقف معامله و پیام‌ها</summary>
        <div class="broker-invite__advanced-body">
          <div class="broker-invite__row">
            <AppFormField label="حداقل مقدار معامله">
              <AppInput
                v-model="minQuantity"
                type="number"
                min="0"
                step="0.001"
                dir="ltr"
                data-testid="invite-customer-min-quantity"
              />
            </AppFormField>
            <AppFormField label="حداکثر مقدار معامله">
              <AppInput
                v-model="maxQuantity"
                type="number"
                min="0"
                step="0.001"
                dir="ltr"
                data-testid="invite-customer-max-quantity"
              />
            </AppFormField>
          </div>
          <AppFormField label="سقف معاملات روزانه" hint="خالی بگذارید تا محدودیتی اعمال نشود.">
            <AppInput
              v-model="dailyTrades"
              type="number"
              min="0"
              step="1"
              dir="ltr"
              data-testid="invite-customer-daily-trades"
            />
          </AppFormField>
          <AppFormField label="یادداشت">
            <AppTextarea
              v-model="notes"
              rows="2"
              maxlength="300"
              data-testid="invite-customer-notes"
            />
          </AppFormField>
          <AppFormField
            label="پیام هدر اختصاصی (اختیاری)"
            hint="خالی بگذارید تا پیام پیش‌فرض وب‌اپ نمایش داده شود."
          >
            <AppTextarea
              v-model="customHeader"
              rows="2"
              maxlength="500"
              data-testid="invite-custom-header"
            />
          </AppFormField>
          <AppFormField
            label="متن پنجره ورود اختصاصی (اختیاری)"
            hint="خالی بگذارید تا متن پیش‌فرض وب‌اپ نمایش داده شود."
          >
            <AppTextarea
              v-model="customNotice"
              rows="2"
              maxlength="1000"
              data-testid="invite-custom-notice"
            />
          </AppFormField>
        </div>
      </details>

      <p
        v-if="formError"
        class="broker-invite__error"
        role="alert"
        data-testid="invite-form-error"
      >
        {{ formError }}
      </p>
    </form>

    <div v-else class="broker-invite__share" data-testid="invite-share-step">
      <div class="broker-invite__success" role="status">
        <AppStatusBadge :tone="justCreatedState ? 'success' : 'info'">
          {{ justCreatedState ? 'مشتری جدید اضافه شد' : 'آماده ارسال برای مشتری' }}
        </AppStatusBadge>
        <strong>{{ activeCustomer?.full_name }}</strong>
        <span v-if="shareMobile" dir="ltr">{{ shareMobile }}</span>
      </div>

      <pre class="broker-invite__message">{{ inviteMessage }}</pre>

      <p v-if="shareError" class="broker-invite__error" role="alert">{{ shareError }}</p>
    </div>

    <template #actions>
      <template v-if="step === 'form'">
        <AppButton
          type="button"
          variant="secondary"
          :disabled="saving"
          data-testid="invite-cancel"
          @click="requestClose"
        >
          انصراف
        </AppButton>
        <AppButton
          type="submit"
          :loading="saving"
          data-testid="invite-submit"
          @click.prevent="submitCreate"
        >
          افزودن و ساخت لینک دعوت
        </AppButton>
      </template>
      <template v-else>
        <AppButton
          type="button"
          variant="secondary"
          data-testid="invite-done-close"
          @click="requestClose"
        >
          بستن
        </AppButton>
        <AppButton
          v-if="canNativeShare"
          type="button"
          variant="tonal"
          data-testid="invite-native-share"
          @click="nativeShare"
        >
          <template #icon><Share2 :size="16" /></template>
          اشتراک‌گذاری
        </AppButton>
        <AppButton
          type="button"
          variant="primary"
          data-testid="invite-copy-message"
          @click="copyInvite"
        >
          <template #icon><Copy :size="16" /></template>
          {{ copied ? 'کپی شد' : 'کپی متن دعوت' }}
        </AppButton>
      </template>
    </template>
  </AppResponsiveDialog>
</template>

<style scoped>
.broker-invite__form,
.broker-invite__share {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
  min-inline-size: 0;
}

.broker-invite__advanced {
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
  padding: 0.65rem 0.8rem;
}

.broker-invite__advanced summary {
  min-block-size: 44px;
  display: flex;
  align-items: center;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-label-large-size);
  font-weight: 600;
  cursor: pointer;
}

.broker-invite__advanced-body {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  padding-block-start: 0.65rem;
}

.broker-invite__row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0.75rem;
}

.broker-invite__commission {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.broker-invite__commission h4 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.broker-invite__commission-hint,
.broker-invite__commission-empty {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-invite__commission-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 0.75rem;
}

.broker-invite__commission-field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.3rem;
}

.broker-invite__commission-preview {
  margin: 0;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: 1.6;
}

.broker-invite__commission-preview.is-invalid {
  color: var(--md-sys-color-error);
}

.broker-invite__commission-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem;
}

.broker-invite__success {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  padding: 0.75rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-ext-color-success-container);
  color: var(--md-ext-color-on-success-container);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-invite__success strong {
  color: inherit;
}

.broker-invite__success span[dir='ltr'] {
  color: inherit;
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-invite__message {
  margin: 0;
  padding: 0.85rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  font-family: inherit;
  font-size: var(--md-sys-typescale-body-medium-size);
  line-height: 1.8;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.broker-invite__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>

