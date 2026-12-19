<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { MessageCircle, Pencil, Plus, Share2, Trash2, UserPlus } from 'lucide-vue-next'
import {
  AppButton,
  AppConfirmDialog,
  AppEmptyState,
  AppErrorState,
  AppFormField,
  AppInput,
  AppLoadingState,
  AppResponsiveDialog,
  AppSearchField,
  AppStatusBadge,
  AppSwitch,
  AppTextarea,
} from '../ui'
import {
  createBrokerCustomer,
  deleteBrokerCustomer,
  getBrokerCustomers,
  updateBrokerCustomer,
  type BrokerCustomer,
  type BrokerStorefrontCommodity,
  type CustomerDeleteResult,
} from '../../services/brokerStorefrontApi'
import { normalizeAsciiDigits } from '../../utils/digits'

const MAX_COMMISSION_TOMAN = 500_000_000

const props = withDefaults(
  defineProps<{
    refreshVersion?: number
    commodities?: BrokerStorefrontCommodity[]
    commoditiesLoading?: boolean
    defaultCommissionsToman?: Record<string, number>
  }>(),
  {
    refreshVersion: 0,
    commodities: () => [],
    commoditiesLoading: false,
    defaultCommissionsToman: () => ({}),
  },
)

const emit = defineEmits<{
  'customers-changed': [payload: { delta: number }]
  'subdomain-lock-updated': [payload: CustomerDeleteResult]
  'open-chat': [customer: { id: number; full_name: string; mobile_number: string }]
  'customer-invited': [customer: BrokerCustomer]
  'share-invite': [customer: BrokerCustomer]
}>()

const SEARCH_DEBOUNCE_MS = 250

const customers = ref<BrokerCustomer[]>([])
const loading = ref(false)
const error = ref<string | null>(null)
const actionError = ref<string | null>(null)
const togglingCustomerId = ref<number | null>(null)
const search = ref('')
const includeInactive = ref(true)
const listNotice = ref<string | null>(null)

let searchTimer: ReturnType<typeof setTimeout> | null = null
let listController: AbortController | null = null

const editorOpen = ref(false)
const editingCustomer = ref<BrokerCustomer | null>(null)
const formFullName = ref('')
const formMobile = ref('')
const formCommodityCommissions = ref<Record<string, string>>({})
const formMinQuantity = ref('')
const formMaxQuantity = ref('')
const formDailyTrades = ref('')
const formNotes = ref('')
const formCustomHeader = ref('')
const formCustomNotice = ref('')
const formIsActive = ref(true)
const formError = ref<string | null>(null)
const saving = ref(false)

const confirmDeleteOpen = ref(false)
const pendingDelete = ref<BrokerCustomer | null>(null)
const deleteBusy = ref(false)
const deleteError = ref<string | null>(null)

const isEditing = computed(() => Boolean(editingCustomer.value))
const dialogTitle = computed(() => (isEditing.value ? 'ویرایش مشتری' : 'افزودن مشتری'))

const sortedCommodities = computed(() =>
  [...(props.commodities ?? [])].sort(
    (left, right) =>
      left.display_order - right.display_order || left.id - right.id,
  ),
)

function parseOptionalCommissionToman(
  rawValue: string,
): { value: number | null; error: string | null } {
  const cleaned = normalizeAsciiDigits(rawValue).replace(/[,،_٬\s]/g, '').trim()
  if (!cleaned) return { value: null, error: null }
  if (!/^\d+$/.test(cleaned)) {
    return { value: null, error: 'کارمزد اختصاصی باید عدد صحیح نامنفی به تومان باشد.' }
  }
  const parsed = Number(cleaned)
  if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > MAX_COMMISSION_TOMAN) {
    return { value: null, error: 'کارمزد اختصاصی باید بین ۰ تا ۵۰۰٬۰۰۰٬۰۰۰ تومان باشد.' }
  }
  return { value: parsed, error: null }
}

function setCommodityCommission(commodityId: number, value: string) {
  formCommodityCommissions.value = {
    ...formCommodityCommissions.value,
    [String(commodityId)]: value,
  }
}

function initFormCommissions(customer: BrokerCustomer | null) {
  const map = customer?.commodity_commissions_toman ?? {}
  const next: Record<string, string> = {}
  for (const [key, value] of Object.entries(map)) {
    next[key] = value === null || value === undefined ? '' : String(value)
  }
  for (const coin of sortedCommodities.value) {
    const key = String(coin.commodity_id)
    if (!(key in next)) next[key] = ''
  }
  formCommodityCommissions.value = next
}

function buildCommodityCommissionsPayload(): Record<string, number> {
  const result: Record<string, number> = {}
  for (const [key, raw] of Object.entries(formCommodityCommissions.value)) {
    const parsed = parseOptionalCommissionToman(raw)
    if (parsed.value !== null) result[key] = parsed.value
  }
  return result
}

function defaultCommissionForCoin(coin: BrokerStorefrontCommodity): number {
  return props.defaultCommissionsToman?.[String(coin.commodity_id)] ?? 0
}

function hasCommodityCommissions(customer: BrokerCustomer): boolean {
  const map = customer.commodity_commissions_toman ?? {}
  return Object.keys(map).length > 0
}

function commodityLabel(commodityId: string): string {
  const coin = sortedCommodities.value.find(
    (item) => String(item.commodity_id) === String(commodityId),
  )
  return coin?.display_name || coin?.commodity_name || `کالا #${commodityId}`
}

function customerCommissionsSummary(customer: BrokerCustomer): string {
  const map = customer.commodity_commissions_toman ?? {}
  return Object.entries(map)
    .map(
      ([commodityId, amount]) =>
        `${commodityLabel(commodityId)}: ${Number(amount).toLocaleString('fa-IR')} تومان`,
    )
    .join(' · ')
}

const formErrorText = computed(() => {
  if (!formFullName.value.trim()) return 'نام کامل مشتری الزامی است.'
  if (!isEditing.value && !normalizeMobile(formMobile.value)) {
    return 'شماره موبایل مشتری الزامی است.'
  }
  for (const coin of sortedCommodities.value) {
    const parsed = parseOptionalCommissionToman(
      formCommodityCommissions.value[String(coin.commodity_id)] ?? '',
    )
    if (parsed.error) return parsed.error
  }
  const min = parseOptionalNumber(formMinQuantity.value)
  const max = parseOptionalNumber(formMaxQuantity.value)
  if (
    (min !== null && (!Number.isFinite(min) || min <= 0)) ||
    (max !== null && (!Number.isFinite(max) || max <= 0))
  ) {
    return 'حداقل و حداکثر مقدار معامله باید بزرگ‌تر از صفر باشد.'
  }
  if (min !== null && max !== null && min > max) {
    return 'حداقل مقدار نباید بیشتر از حداکثر مقدار باشد.'
  }
  if (formDailyTrades.value.trim()) {
    const daily = Number(normalizeAsciiDigits(formDailyTrades.value).trim())
    if (!Number.isInteger(daily) || daily < 0) {
      return 'سقف معاملات روزانه باید عدد صحیح نامنفی باشد.'
    }
  }
  if (formCustomHeader.value.trim().length > 500) {
    return 'پیام هدر اختصاصی حداکثر ۵۰۰ کاراکتر است.'
  }
  if (formCustomNotice.value.trim().length > 1000) {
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

function formatPercent(value: number | null): string {
  if (value === null || value === undefined) return ''
  return `${value.toLocaleString('fa-IR', { maximumFractionDigits: 2 })}٪`
}

function formatQuantity(value: number | null): string {
  if (value === null || value === undefined) return ''
  return value.toLocaleString('fa-IR', { maximumFractionDigits: 4 })
}

function customerLimitsSummary(customer: BrokerCustomer): string {
  const parts: string[] = []
  if (customer.min_trade_quantity !== null) {
    parts.push(`حداقل ${formatQuantity(customer.min_trade_quantity)}`)
  }
  if (customer.max_trade_quantity !== null) {
    parts.push(`حداکثر ${formatQuantity(customer.max_trade_quantity)}`)
  }
  if (customer.max_daily_trades !== null) {
    parts.push(`${customer.max_daily_trades.toLocaleString('fa-IR')} معامله در روز`)
  }
  return parts.join(' · ')
}

async function loadCustomers() {
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  loading.value = true
  error.value = null
  try {
    const result = await getBrokerCustomers(
      { search: search.value.trim() || undefined, include_inactive: includeInactive.value },
      controller.signal,
    )
    if (controller.signal.aborted) return
    customers.value = result
  } catch (caught) {
    if (controller.signal.aborted) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    error.value =
      caught instanceof Error && caught.message ? caught.message : 'دریافت فهرست مشتریان ممکن نشد.'
  } finally {
    if (listController === controller) listController = null
    if (!controller.signal.aborted) loading.value = false
  }
}

function scheduleSearch() {
  if (searchTimer !== null) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    searchTimer = null
    void loadCustomers()
  }, SEARCH_DEBOUNCE_MS)
}

watch(search, scheduleSearch)
watch(includeInactive, () => {
  void loadCustomers()
})
watch(
  () => props.refreshVersion,
  () => {
    void loadCustomers()
  },
)

onMounted(() => {
  void loadCustomers()
})

onBeforeUnmount(() => {
  if (searchTimer !== null) clearTimeout(searchTimer)
  listController?.abort()
  listController = null
})

function resetForm() {
  formFullName.value = ''
  formMobile.value = ''
  formCommodityCommissions.value = {}
  formMinQuantity.value = ''
  formMaxQuantity.value = ''
  formDailyTrades.value = ''
  formNotes.value = ''
  formCustomHeader.value = ''
  formCustomNotice.value = ''
  formIsActive.value = true
  formError.value = null
}

function openCreate() {
  editingCustomer.value = null
  resetForm()
  editorOpen.value = true
}

function openEdit(customer: BrokerCustomer) {
  editingCustomer.value = customer
  formFullName.value = customer.full_name
  formMobile.value = customer.normalized_mobile_number
  initFormCommissions(customer)
  formMinQuantity.value =
    customer.min_trade_quantity === null ? '' : String(customer.min_trade_quantity)
  formMaxQuantity.value =
    customer.max_trade_quantity === null ? '' : String(customer.max_trade_quantity)
  formDailyTrades.value =
    customer.max_daily_trades === null ? '' : String(customer.max_daily_trades)
  formNotes.value = customer.notes ?? ''
  formCustomHeader.value = customer.custom_market_header_message ?? ''
  formCustomNotice.value = customer.custom_entry_notice_message ?? ''
  formIsActive.value = customer.is_active
  formError.value = null
  editorOpen.value = true
}

function closeEditor() {
  if (saving.value) return
  editorOpen.value = false
}

async function submitCustomer() {
  if (saving.value) return
  const validation = formErrorText.value
  if (validation) {
    formError.value = validation
    return
  }
  saving.value = true
  formError.value = null
  try {
    if (isEditing.value && editingCustomer.value) {
      const updated = await updateBrokerCustomer(editingCustomer.value.id, {
        full_name: formFullName.value.trim(),
        commission_rate: null,
        commodity_commissions_toman: buildCommodityCommissionsPayload(),
        min_trade_quantity: parseOptionalNumber(formMinQuantity.value),
        max_trade_quantity: parseOptionalNumber(formMaxQuantity.value),
        max_daily_trades: formDailyTrades.value.trim() ? Number(formDailyTrades.value) : null,
        notes: formNotes.value.trim() || null,
        custom_market_header_message: formCustomHeader.value.trim() || null,
        custom_entry_notice_message: formCustomNotice.value.trim() || null,
        is_active: formIsActive.value,
      })
      customers.value = customers.value.map((customer) =>
        customer.id === updated.id ? updated : customer,
      )
      listNotice.value = 'اطلاعات مشتری به‌روزرسانی شد.'
    } else {
      const created = await createBrokerCustomer({
        full_name: formFullName.value.trim(),
        mobile_number: normalizeMobile(formMobile.value),
        commission_rate: null,
        commodity_commissions_toman: buildCommodityCommissionsPayload(),
        min_trade_quantity: parseOptionalNumber(formMinQuantity.value),
        max_trade_quantity: parseOptionalNumber(formMaxQuantity.value),
        max_daily_trades: formDailyTrades.value.trim() ? Number(formDailyTrades.value) : null,
        notes: formNotes.value.trim() || null,
        custom_market_header_message: formCustomHeader.value.trim() || null,
        custom_entry_notice_message: formCustomNotice.value.trim() || null,
      })
      customers.value = [created, ...customers.value]
      listNotice.value = 'مشتری جدید افزوده شد.'
      emit('customers-changed', { delta: 1 })
      emit('customer-invited', created)
    }
    editorOpen.value = false
  } catch (caught) {
    formError.value =
      caught instanceof Error && caught.message ? caught.message : 'ذخیره مشتری ممکن نشد.'
  } finally {
    saving.value = false
  }
}

async function toggleActive(customer: BrokerCustomer) {
  if (togglingCustomerId.value !== null) return
  togglingCustomerId.value = customer.id
  listNotice.value = null
  actionError.value = null
  try {
    const updated = await updateBrokerCustomer(customer.id, { is_active: !customer.is_active })
    customers.value = customers.value.map((row) => (row.id === updated.id ? updated : row))
  } catch (caught) {
    actionError.value =
      caught instanceof Error && caught.message ? caught.message : 'تغییر وضعیت مشتری ممکن نشد.'
  } finally {
    togglingCustomerId.value = null
  }
}

function requestDelete(customer: BrokerCustomer) {
  pendingDelete.value = customer
  deleteError.value = null
  confirmDeleteOpen.value = true
}

async function confirmDelete() {
  const customer = pendingDelete.value
  if (!customer || deleteBusy.value) return
  deleteBusy.value = true
  deleteError.value = null
  try {
    const result = await deleteBrokerCustomer(customer.id)
    customers.value = customers.value.filter((row) => row.id !== customer.id)
    confirmDeleteOpen.value = false
    pendingDelete.value = null
    emit('subdomain-lock-updated', result)
    listNotice.value = result.subdomain_locked
      ? 'مشتری حذف شد. ساب‌دامنه همچنان به‌دلیل وجود مشتریان دیگر قفل است.'
      : 'مشتری حذف شد و امکان تغییر ساب‌دامنه دوباره فعال شد.'
  } catch (caught) {
    deleteError.value =
      caught instanceof Error && caught.message ? caught.message : 'حذف مشتری ممکن نشد.'
  } finally {
    deleteBusy.value = false
  }
}
</script>

<template>
  <section class="broker-customers" data-testid="customers-panel">
    <header class="broker-customers__toolbar">
      <AppSearchField
        v-model="search"
        label="جستجوی مشتری"
        placeholder="نام یا شماره موبایل"
        data-testid="customer-search"
      />
      <AppSwitch
        v-model="includeInactive"
        label="نمایش غیرفعال‌ها"
        data-testid="include-inactive"
      />
      <AppButton type="button" data-testid="add-customer" @click="openCreate">
        <template #icon><UserPlus :size="18" /></template>
        افزودن مشتری
      </AppButton>
    </header>

    <p v-if="listNotice" class="broker-customers__notice" role="status">{{ listNotice }}</p>
    <p v-if="actionError" class="broker-customers__error" role="alert" data-testid="customers-action-error">
      {{ actionError }}
    </p>

    <AppLoadingState v-if="loading && !customers.length" label="در حال دریافت مشتریان" />
    <AppErrorState v-else-if="error" title="دریافت مشتریان ممکن نشد" :message="error">
      <template #actions>
        <AppButton type="button" @click="loadCustomers">تلاش دوباره</AppButton>
      </template>
    </AppErrorState>
    <AppEmptyState
      v-else-if="!customers.length"
      title="هنوز مشتری‌ای اضافه نشده است"
      message="با افزودن نخستین مشتری، ساب‌دامنه وب‌اپ شما برای جلوگیری از قطع دسترسی قفل می‌شود."
      tone="info"
      data-testid="customers-empty"
    >
      <template #actions>
        <AppButton type="button" @click="openCreate">افزودن مشتری</AppButton>
      </template>
    </AppEmptyState>

    <ul v-else class="broker-customers__list" data-testid="customers-list">
      <li
        v-for="customer in customers"
        :key="customer.id"
        class="broker-customers__card"
        data-testid="customer-card"
      >
        <div class="broker-customers__card-head">
          <div class="broker-customers__identity">
            <strong>{{ customer.full_name }}</strong>
            <span dir="ltr">{{ customer.normalized_mobile_number }}</span>
          </div>
          <div class="broker-customers__badges">
            <AppStatusBadge
              v-if="customer.custom_market_header_message || customer.custom_entry_notice_message"
              tone="info"
              data-testid="customer-custom-message-badge"
            >
              پیام اختصاصی
            </AppStatusBadge>
            <AppStatusBadge :tone="customer.is_active ? 'success' : 'neutral'">
              {{ customer.is_active ? 'فعال' : 'غیرفعال' }}
            </AppStatusBadge>
          </div>
        </div>

        <dl class="broker-customers__meta">
          <div>
            <dt>کارمزد اختصاصی</dt>
            <dd data-testid="customer-commission-summary">
              <span v-if="hasCommodityCommissions(customer)">
                {{ customerCommissionsSummary(customer) }}
              </span>
              <span v-else-if="customer.commission_rate !== null">
                {{ formatPercent(customer.commission_rate) }} (قدیمی — برای تعیین کارمزد هر سکه ویرایش کنید)
              </span>
              <span v-else>پیش‌فرض مجموعه</span>
            </dd>
          </div>
          <div v-if="customerLimitsSummary(customer)">
            <dt>محدودیت‌ها</dt>
            <dd>{{ customerLimitsSummary(customer) }}</dd>
          </div>
          <div v-if="customer.notes">
            <dt>یادداشت</dt>
            <dd>{{ customer.notes }}</dd>
          </div>
        </dl>

        <div class="broker-customers__actions">
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            data-testid="customer-chat"
            @click="emit('open-chat', { id: customer.id, full_name: customer.full_name, mobile_number: customer.mobile_number })"
          >
            <template #icon><MessageCircle :size="16" /></template>
            گفتگو
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            data-testid="customer-share-invite"
            @click="emit('share-invite', customer)"
          >
            <template #icon><Share2 :size="16" /></template>
            لینک دعوت
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            data-testid="customer-edit"
            @click="openEdit(customer)"
          >
            <template #icon><Pencil :size="16" /></template>
            ویرایش
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="outlined"
            :disabled="togglingCustomerId === customer.id"
            data-testid="customer-toggle"
            @click="toggleActive(customer)"
          >
            {{ customer.is_active ? 'غیرفعال کردن' : 'فعال کردن' }}
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="danger"
            data-testid="customer-delete"
            @click="requestDelete(customer)"
          >
            <template #icon><Trash2 :size="16" /></template>
            حذف
          </AppButton>
        </div>
      </li>
    </ul>


    <AppResponsiveDialog
      :open="editorOpen"
      :title="dialogTitle"
      description="این فهرست کاملاً مستقل از مشتریان پلتفرم است و فقط برای وب‌اپ اختصاصی شما استفاده می‌شود."
      @close="closeEditor"
    >
      <div class="broker-customers__form" data-testid="customer-form">
        <AppFormField label="نام کامل مشتری">
          <AppInput v-model="formFullName" maxlength="120" data-testid="customer-name" />
        </AppFormField>
        <AppFormField
          label="شماره موبایل"
          :hint="
            isEditing
              ? 'شماره موبایل پس از ساخت قابل تغییر نیست.'
              : 'ارقام فارسی و لاتین هر دو پذیرفته می‌شود.'
          "
        >
          <AppInput
            v-model="formMobile"
            dir="ltr"
            inputmode="tel"
            :readonly="isEditing"
            data-testid="customer-mobile"
          />
        </AppFormField>
        <div class="broker-customers__commission" data-testid="customer-commission-section">
          <h4>کارمزد اختصاصی هر سکه (تومان)</h4>
          <p class="broker-customers__commission-hint">
            خالی = پیش‌فرض سکه؛ برای کارمزد صفر عدد ۰ وارد کنید
          </p>
          <p
            v-if="!sortedCommodities.length"
            class="broker-customers__commission-empty"
          >
            {{
              props.commoditiesLoading
                ? 'در حال دریافت فهرست سکه‌ها...'
                : 'ابتدا از تب کالاها، کالاها را همگام‌سازی کنید'
            }}
          </p>
          <div v-else class="broker-customers__commission-grid">
            <AppFormField
              v-for="coin in sortedCommodities"
              :key="coin.commodity_id"
              :label="coin.display_name || coin.commodity_name || `کالا #${coin.commodity_id}`"
            >
              <AppInput
                dir="ltr"
                inputmode="numeric"
                :placeholder="`پیش‌فرض: ${defaultCommissionForCoin(coin).toLocaleString('fa-IR')} تومان`"
                :model-value="formCommodityCommissions[String(coin.commodity_id)] ?? ''"
                :data-testid="`customer-commission-${coin.commodity_id}`"
                @update:model-value="setCommodityCommission(coin.commodity_id, String($event))"
              />
            </AppFormField>
          </div>
        </div>
        <div class="broker-customers__form-row">
          <AppFormField label="حداقل مقدار معامله">
            <AppInput
              v-model="formMinQuantity"
              type="number"
              min="0"
              step="0.001"
              dir="ltr"
              data-testid="customer-min-quantity"
            />
          </AppFormField>
          <AppFormField label="حداکثر مقدار معامله">
            <AppInput
              v-model="formMaxQuantity"
              type="number"
              min="0"
              step="0.001"
              dir="ltr"
              data-testid="customer-max-quantity"
            />
          </AppFormField>
        </div>
        <AppFormField label="سقف معاملات روزانه" hint="خالی بگذارید تا محدودیتی اعمال نشود.">
          <AppInput
            v-model="formDailyTrades"
            type="number"
            min="0"
            step="1"
            dir="ltr"
            data-testid="customer-daily-trades"
          />
        </AppFormField>
        <AppFormField label="یادداشت">
          <AppTextarea v-model="formNotes" rows="2" maxlength="500" data-testid="customer-notes" />
        </AppFormField>
        <AppFormField
          label="پیام هدر اختصاصی (اختیاری)"
          hint="خالی بگذارید تا پیام پیش‌فرض وب‌اپ برای این مشتری نمایش داده شود."
        >
          <AppTextarea
            v-model="formCustomHeader"
            rows="2"
            maxlength="500"
            data-testid="customer-custom-header"
          />
        </AppFormField>
        <AppFormField
          label="متن پنجره ورود اختصاصی (اختیاری)"
          hint="خالی بگذارید تا متن پیش‌فرض وب‌اپ برای این مشتری نمایش داده شود."
        >
          <AppTextarea
            v-model="formCustomNotice"
            rows="3"
            maxlength="1000"
            data-testid="customer-custom-notice"
          />
        </AppFormField>
        <AppSwitch
          v-if="isEditing"
          v-model="formIsActive"
          label="مشتری فعال باشد"
          data-testid="customer-active"
        />
      </div>

      <p
        v-if="formError"
        class="broker-customers__error"
        role="alert"
        data-testid="customer-form-error"
      >
        {{ formError }}
      </p>

      <template #actions>
        <AppButton type="button" variant="secondary" :disabled="saving" @click="closeEditor">
          انصراف
        </AppButton>
        <AppButton
          type="button"
          :loading="saving"
          data-testid="customer-save"
          @click="submitCustomer"
        >
          {{ isEditing ? 'ذخیره تغییرات' : 'افزودن مشتری' }}
        </AppButton>
      </template>
    </AppResponsiveDialog>

    <AppConfirmDialog
      :open="confirmDeleteOpen"
      title="حذف مشتری"
      message="با حذف مشتری، دسترسی او به این وب‌اپ قطع می‌شود. در صورت حذف همه مشتریان، امکان تغییر ساب‌دامنه دوباره فعال خواهد شد."
      confirm-label="حذف مشتری"
      tone="danger"
      :busy="deleteBusy"
      :error="deleteError ?? undefined"
      @confirm="confirmDelete"
      @cancel="confirmDeleteOpen = false"
    />
  </section>
</template>


<style scoped>
.broker-customers {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.broker-customers__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem;
}

.broker-customers__toolbar :deep(.ui-search-field) {
  flex: 1 1 240px;
}

.broker-customers__notice {
  margin: 0;
  padding: 0.6rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-ext-color-success-container);
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-customers__list {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-customers__card {
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
  padding: 0.9rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-customers__card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.broker-customers__identity {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-customers__identity span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-customers__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.4rem;
}

.broker-customers__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.25rem;
  margin: 0;
}

.broker-customers__meta div {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
}

.broker-customers__meta dt {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
}

.broker-customers__meta dd {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-customers__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-customers__form {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}

.broker-customers__commission {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.broker-customers__commission h4 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.broker-customers__commission-hint,
.broker-customers__commission-empty {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-customers__commission-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 0.75rem;
}

.broker-customers__form-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0.75rem;
}

.broker-customers__error {
  margin: 0.75rem 0 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>

