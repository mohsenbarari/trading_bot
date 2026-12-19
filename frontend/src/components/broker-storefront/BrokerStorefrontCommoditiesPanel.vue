<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Layers, Pencil, Plus, Trash2 } from 'lucide-vue-next'
import {
  AppButton,
  AppConfirmDialog,
  AppEmptyState,
  AppErrorState,
  AppFormField,
  AppInput,
  AppLoadingState,
  AppResponsiveDialog,
  AppSelect,
  AppStatusBadge,
  AppSwitch,
} from '../ui'
import {
  deleteStorefrontCommodity,
  getCommodityCatalog,
  getStorefrontCommodities,
  syncEstimatorStorefrontCommodities,
  upsertStorefrontCommodity,
  type BrokerCommodityLiveRow,
  type BrokerStorefrontCommodity,
  type CommodityCatalogItem,
  type CommodityUpsertPayload,
  type StorefrontPricingMode,
  type StorefrontSpreadType,
} from '../../services/brokerStorefrontApi'
import { normalizeAsciiDigits } from '../../utils/digits'

const MAX_COMMISSION_TOMAN = 500_000_000

const props = withDefaults(
  defineProps<{
    autoOpenCreate?: boolean
    defaultCommissionsToman?: Record<string, number>
    commodities?: BrokerStorefrontCommodity[]
  }>(),
  {
    autoOpenCreate: false,
    defaultCommissionsToman: () => ({}),
    commodities: () => [],
  },
)

const emit = defineEmits<{
  'commodities-changed': [counts: { total: number; enabled: number }]
  'commodities-loaded': [rows: BrokerStorefrontCommodity[]]
  'storefront-dirty': []
  'auto-open-handled': []
}>()

const commodities = ref<BrokerStorefrontCommodity[]>([...(props.commodities ?? [])])
const catalog = ref<CommodityCatalogItem[]>([])
const loading = ref(false)
const error = ref<string | null>(null)
const actionError = ref<string | null>(null)
const togglingCommodityId = ref<number | null>(null)
const syncing = ref(false)
let loadController: AbortController | null = null

const editorOpen = ref(false)
const editingRow = ref<BrokerStorefrontCommodity | null>(null)
const selectedCommodityId = ref('')
const formDisplayName = ref('')
const formDisplayOrder = ref('0')
const formEnabled = ref(true)
const formPricingMode = ref<StorefrontPricingMode>('auto_market')
const formSpreadType = ref<StorefrontSpreadType>('fixed_toman')
const formBuySpread = ref('0')
const formSellSpread = ref('0')
const formManualBuy = ref('')
const formManualSell = ref('')
const formMinQuantity = ref('')
const formMaxQuantity = ref('')
const formDefaultCommission = ref('')
const formError = ref<string | null>(null)
const saving = ref(false)

const confirmDeleteOpen = ref(false)
const pendingDelete = ref<BrokerStorefrontCommodity | null>(null)
const deleteBusy = ref(false)
const deleteError = ref<string | null>(null)

const isEditing = computed(() => Boolean(editingRow.value))
const dialogTitle = computed(() => (isEditing.value ? 'ویرایش کالای وب‌اپ' : 'افزودن کالا به وب‌اپ'))

const sortedCommodities = computed(() =>
  [...commodities.value].sort(
    (left, right) =>
      left.display_order - right.display_order || left.id - right.id,
  ),
)

const configuredIds = computed(() => new Set(commodities.value.map((row) => row.commodity_id)))

const availableCatalog = computed(() =>
  catalog.value.filter((item) => !configuredIds.value.has(item.id)),
)

const autoOpenConsumed = ref(false)
const hasLoaded = ref(false)

function emitCommodityCounts() {
  emit('commodities-changed', {
    total: commodities.value.length,
    enabled: commodities.value.filter((row) => row.is_enabled).length,
  })
  emit('commodities-loaded', [...commodities.value])
}

function parseOptionalCommissionToman(
  rawValue: string,
): { value: number | null; error: string | null } {
  const cleaned = normalizeAsciiDigits(rawValue).replace(/[,،_٬\s]/g, '').trim()
  if (!cleaned) return { value: null, error: null }
  if (!/^\d+$/.test(cleaned)) {
    return { value: null, error: 'کارمزد پیش‌فرض این سکه باید عدد صحیح نامنفی به تومان باشد.' }
  }
  const parsed = Number(cleaned)
  if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > MAX_COMMISSION_TOMAN) {
    return { value: null, error: 'کارمزد پیش‌فرض این سکه باید بین ۰ تا ۵۰۰٬۰۰۰٬۰۰۰ تومان باشد.' }
  }
  return { value: parsed, error: null }
}

function defaultCommissionFor(row: BrokerStorefrontCommodity): number {
  return (
    row.default_commission_toman ??
    props.defaultCommissionsToman?.[String(row.commodity_id)] ??
    0
  )
}

function maybeAutoOpenCreate() {
  if (!props.autoOpenCreate) {
    autoOpenConsumed.value = false
    return
  }
  if (autoOpenConsumed.value) return
  if (!hasLoaded.value || loading.value) return
  autoOpenConsumed.value = true
  if (!error.value && availableCatalog.value.length > 0) {
    openCreate()
  }
  emit('auto-open-handled')
}

watch(
  () =>
    [
      props.autoOpenCreate,
      hasLoaded.value,
      loading.value,
      error.value,
      availableCatalog.value.length,
    ] as const,
  () => {
    maybeAutoOpenCreate()
  },
  { immediate: true },
)

const commodityOptions = computed(() => {
  const editing = editingRow.value
  if (editing) {
    return [
      {
        value: String(editing.commodity_id),
        label: editing.commodity_name || editing.display_name || `کالا #${editing.commodity_id}`,
      },
    ]
  }
  return availableCatalog.value.map((item) => ({ value: String(item.id), label: item.name }))
})

const formValidationError = computed(() => {
  if (!isEditing.value && !selectedCommodityId.value) return 'انتخاب کالا الزامی است.'
  const order = Number(formDisplayOrder.value)
  if (!Number.isInteger(order) || order < 0) return 'ترتیب نمایش باید عدد صحیح نامنفی باشد.'
  if (formPricingMode.value === 'auto_market') {
    const buy = Number(formBuySpread.value)
    const sell = Number(formSellSpread.value)
    if (!Number.isFinite(buy) || !Number.isFinite(sell) || buy < 0 || sell < 0) {
      return 'مقدار اختلاف خرید و فروش باید عدد نامنفی باشد.'
    }
    if (formSpreadType.value === 'percent' && (buy > 25 || sell > 25)) {
      return 'درصد اختلاف قیمت نمی‌تواند بیشتر از ۲۵ درصد باشد.'
    }
  } else {
    const buy = parseOptionalNumber(formManualBuy.value)
    const sell = parseOptionalNumber(formManualSell.value)
    if (buy === null || sell === null) {
      return 'برای قیمت دستی، هر دو قیمت خرید و فروش (به تومان) الزامی است.'
    }
    if (!Number.isInteger(buy) || !Number.isInteger(sell) || buy <= 0 || sell <= 0) {
      return 'قیمت‌های دستی باید عدد صحیح مثبت به تومان کامل باشند.'
    }
    if (buy < sell) {
      return 'قیمت خرید مشتری از شما نباید کمتر از قیمت فروش مشتری به شما باشد.'
    }
  }
  const min = parseOptionalNumber(formMinQuantity.value)
  const max = parseOptionalNumber(formMaxQuantity.value)
  if (
    (min !== null && (!Number.isFinite(min) || min <= 0)) ||
    (max !== null && (!Number.isFinite(max) || max <= 0))
  ) {
    return 'حداقل و حداکثر مقدار باید بزرگ‌تر از صفر باشد.'
  }
  if (min !== null && max !== null && min > max) {
    return 'حداقل مقدار نباید بیشتر از حداکثر مقدار باشد.'
  }
  const commission = parseOptionalCommissionToman(formDefaultCommission.value)
  if (commission.error) return commission.error
  return null
})

function parseOptionalNumber(value: string): number | null {
  const trimmed = value.trim()
  if (!trimmed) return null
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) ? parsed : Number.NaN
}

function formatToman(value: number | null): string {
  if (value === null || value === undefined) return '—'
  return `${value.toLocaleString('fa-IR')} تومان`
}

function formatSpacing(value: number): string {
  return value.toLocaleString('fa-IR', { maximumFractionDigits: 4 })
}

function spreadSummary(row: BrokerStorefrontCommodity): string {
  if (row.pricing_mode === 'manual') {
    return `خرید مشتری ${formatToman(row.manual_buy_price_toman)} · فروش مشتری ${formatToman(row.manual_sell_price_toman)}`
  }
  const unit = row.spread_type === 'percent' ? '٪' : ' تومان'
  return `خرید مشتری ${formatSpacing(row.buy_spread_value)}${unit} · فروش مشتری ${formatSpacing(row.sell_spread_value)}${unit}`
}

function quantitySummary(row: BrokerStorefrontCommodity): string {
  const parts: string[] = []
  if (row.min_quantity !== null) parts.push(`حداقل ${formatSpacing(row.min_quantity)}`)
  if (row.max_quantity !== null) parts.push(`حداکثر ${formatSpacing(row.max_quantity)}`)
  return parts.join(' · ')
}

function liveRowLabel(row: BrokerCommodityLiveRow): string {
  if (row.settlement_type === 'cash') return 'نقد'
  if (row.settlement_type === 'tomorrow') return 'فردا'
  if (row.settlement_type === 'day_after') return 'پس‌فردا'
  return row.title
}

function hasLivePrice(row: BrokerCommodityLiveRow): boolean {
  return row.buy_price_toman !== null || row.sell_price_toman !== null
}

async function syncEstimator() {
  if (syncing.value) return
  syncing.value = true
  actionError.value = null
  try {
    const rows = await syncEstimatorStorefrontCommodities()
    commodities.value = rows
    emitCommodityCounts()
  } catch (caught) {
    actionError.value =
      caught instanceof Error && caught.message
        ? caught.message
        : 'همگام‌سازی با مدل تخمین ممکن نشد.'
  } finally {
    syncing.value = false
  }
}

async function loadCommodities() {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  loading.value = true
  error.value = null
  try {
    const [rows, catalogItems] = await Promise.all([
      getStorefrontCommodities(controller.signal),
      getCommodityCatalog(controller.signal),
    ])
    if (controller.signal.aborted) return
    commodities.value = rows
    catalog.value = catalogItems
    emitCommodityCounts()
  } catch (caught) {
    if (controller.signal.aborted) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    error.value =
      caught instanceof Error && caught.message ? caught.message : 'دریافت کالاها ممکن نشد.'
  } finally {
    if (loadController === controller) loadController = null
    if (!controller.signal.aborted) {
      loading.value = false
      hasLoaded.value = true
    }
  }
}

onMounted(() => {
  void loadCommodities()
})

onBeforeUnmount(() => {
  loadController?.abort()
  loadController = null
})

function resetForm() {
  selectedCommodityId.value = ''
  formDisplayName.value = ''
  formDisplayOrder.value = String(commodities.value.length)
  formEnabled.value = true
  formPricingMode.value = 'auto_market'
  formSpreadType.value = 'fixed_toman'
  formBuySpread.value = '0'
  formSellSpread.value = '0'
  formManualBuy.value = ''
  formManualSell.value = ''
  formMinQuantity.value = ''
  formMaxQuantity.value = ''
  formDefaultCommission.value = ''
  formError.value = null
}

function openCreate() {
  editingRow.value = null
  resetForm()
  editorOpen.value = true
}

function openEdit(row: BrokerStorefrontCommodity) {
  editingRow.value = row
  selectedCommodityId.value = String(row.commodity_id)
  formDisplayName.value = row.display_name ?? ''
  formDisplayOrder.value = String(row.display_order)
  formEnabled.value = row.is_enabled
  formPricingMode.value = row.pricing_mode
  formSpreadType.value = row.spread_type
  formBuySpread.value = String(row.buy_spread_value)
  formSellSpread.value = String(row.sell_spread_value)
  formManualBuy.value = row.manual_buy_price_toman === null ? '' : String(row.manual_buy_price_toman)
  formManualSell.value =
    row.manual_sell_price_toman === null ? '' : String(row.manual_sell_price_toman)
  formMinQuantity.value = row.min_quantity === null ? '' : String(row.min_quantity)
  formMaxQuantity.value = row.max_quantity === null ? '' : String(row.max_quantity)
  const rowDefaultCommission =
    row.default_commission_toman ??
    props.defaultCommissionsToman?.[String(row.commodity_id)]
  formDefaultCommission.value =
    rowDefaultCommission === undefined || rowDefaultCommission === null
      ? ''
      : String(rowDefaultCommission)
  formError.value = null
  editorOpen.value = true
}

function closeEditor() {
  if (saving.value) return
  editorOpen.value = false
}

function rowToUpsertPayload(
  row: BrokerStorefrontCommodity,
  overrides: Partial<CommodityUpsertPayload> = {},
): CommodityUpsertPayload {
  return {
    display_name: row.display_name,
    display_order: row.display_order,
    is_enabled: row.is_enabled,
    pricing_mode: row.pricing_mode,
    spread_type: row.spread_type,
    buy_spread_value: row.buy_spread_value,
    sell_spread_value: row.sell_spread_value,
    manual_buy_price_toman: row.manual_buy_price_toman,
    manual_sell_price_toman: row.manual_sell_price_toman,
    min_quantity: row.min_quantity,
    max_quantity: row.max_quantity,
    default_commission_toman:
      row.default_commission_toman ??
      props.defaultCommissionsToman?.[String(row.commodity_id)] ??
      0,
    ...overrides,
  }
}

async function toggleEnabled(row: BrokerStorefrontCommodity) {
  if (togglingCommodityId.value !== null) return
  togglingCommodityId.value = row.commodity_id
  actionError.value = null
  try {
    const updated = await upsertStorefrontCommodity(
      row.commodity_id,
      rowToUpsertPayload(row, { is_enabled: !row.is_enabled }),
    )
    commodities.value = commodities.value.map((item) =>
      item.commodity_id === updated.commodity_id ? updated : item,
    )
    emitCommodityCounts()
    emit('storefront-dirty')
  } catch (caught) {
    actionError.value =
      caught instanceof Error && caught.message ? caught.message : 'تغییر وضعیت کالا ممکن نشد.'
  } finally {
    togglingCommodityId.value = null
  }
}

function buildUpsertPayload(): CommodityUpsertPayload {
  const isManual = formPricingMode.value === 'manual'
  const payload: CommodityUpsertPayload = {
    display_name: formDisplayName.value.trim() || null,
    display_order: Number(formDisplayOrder.value) || 0,
    is_enabled: formEnabled.value,
    pricing_mode: formPricingMode.value,
    spread_type: isManual ? 'fixed_toman' : formSpreadType.value,
    buy_spread_value: isManual ? 0 : Number(formBuySpread.value) || 0,
    sell_spread_value: isManual ? 0 : Number(formSellSpread.value) || 0,
    manual_buy_price_toman: isManual ? parseOptionalNumber(formManualBuy.value) : null,
    manual_sell_price_toman: isManual ? parseOptionalNumber(formManualSell.value) : null,
    min_quantity: parseOptionalNumber(formMinQuantity.value),
    max_quantity: parseOptionalNumber(formMaxQuantity.value),
  }
  const parsedCommission = parseOptionalCommissionToman(formDefaultCommission.value)
  if (isEditing.value || parsedCommission.value !== null) {
    payload.default_commission_toman = parsedCommission.value
  }
  return payload
}

async function submitCommodity() {
  if (saving.value) return
  const validation = formValidationError.value
  if (validation) {
    formError.value = validation
    return
  }
  const commodityId = isEditing.value
    ? editingRow.value!.commodity_id
    : Number(selectedCommodityId.value)
  if (!Number.isFinite(commodityId) || commodityId <= 0) {
    formError.value = 'انتخاب کالا الزامی است.'
    return
  }
  saving.value = true
  formError.value = null
  try {
    const saved = await upsertStorefrontCommodity(commodityId, buildUpsertPayload())
    const exists = commodities.value.some((item) => item.commodity_id === saved.commodity_id)
    commodities.value = exists
      ? commodities.value.map((item) =>
          item.commodity_id === saved.commodity_id ? saved : item,
        )
      : [...commodities.value, saved]
    emitCommodityCounts()
    emit('storefront-dirty')
    editorOpen.value = false
  } catch (caught) {
    formError.value =
      caught instanceof Error && caught.message ? caught.message : 'ذخیره کالا ممکن نشد.'
  } finally {
    saving.value = false
  }
}

function requestDelete(row: BrokerStorefrontCommodity) {
  pendingDelete.value = row
  deleteError.value = null
  confirmDeleteOpen.value = true
}

async function confirmDelete() {
  const row = pendingDelete.value
  if (!row || deleteBusy.value) return
  deleteBusy.value = true
  deleteError.value = null
  try {
    await deleteStorefrontCommodity(row.commodity_id)
    commodities.value = commodities.value.filter(
      (item) => item.commodity_id !== row.commodity_id,
    )
    emitCommodityCounts()
    confirmDeleteOpen.value = false
    pendingDelete.value = null
  } catch (caught) {
    deleteError.value =
      caught instanceof Error && caught.message ? caught.message : 'حذف کالا ممکن نشد.'
  } finally {
    deleteBusy.value = false
  }
}
</script>


<template>
  <section class="broker-commodities" data-testid="commodities-panel">
    <header class="broker-commodities__toolbar">
      <p class="broker-commodities__hint">
        کالاهای فعال و نرخ خرید/فروش آن‌ها در وب‌اپ مشتریان نمایش داده می‌شود. کالاهای مجاز وب‌اپ اختصاصی با مدل تخمین (امام، بهار، نیم بهار، ربع بهار و یک گرمی) همگام می‌شوند.
      </p>
      <div class="broker-commodities__toolbar-actions">
        <AppButton
          type="button"
          variant="secondary"
          :loading="syncing"
          :disabled="syncing"
          data-testid="sync-estimator-commodities"
          @click="syncEstimator"
        >
          همگام‌سازی با مدل تخمین
        </AppButton>
        <AppButton
          type="button"
          :disabled="!availableCatalog.length"
          data-testid="add-commodity"
          @click="openCreate"
        >
          <template #icon><Plus :size="18" /></template>
          افزودن کالا
        </AppButton>
      </div>
    </header>

    <p v-if="actionError" class="broker-commodities__error" role="alert" data-testid="commodities-action-error">
      {{ actionError }}
    </p>

    <AppLoadingState v-if="loading && !commodities.length" label="در حال دریافت کالاها" />
    <AppErrorState v-else-if="error" title="دریافت کالاها ممکن نشد" :message="error">
      <template #actions>
        <AppButton type="button" @click="loadCommodities">تلاش دوباره</AppButton>
      </template>
    </AppErrorState>
    <AppEmptyState
      v-else-if="!sortedCommodities.length"
      title="هنوز کالایی برای وب‌اپ تعریف نشده است"
      message="برای نمایش نرخ‌ها به مشتریان، نخستین کالا را با قیمت‌گذاری خودکار یا دستی اضافه کنید."
      tone="info"
      data-testid="commodities-empty"
    >
      <template #actions>
        <AppButton
          type="button"
          variant="secondary"
          :loading="syncing"
          :disabled="syncing"
          @click="syncEstimator"
        >
          همگام‌سازی با مدل تخمین
        </AppButton>
        <AppButton type="button" :disabled="!availableCatalog.length" @click="openCreate">
          افزودن کالا
        </AppButton>
      </template>
    </AppEmptyState>

    <ul v-else class="broker-commodities__list" data-testid="commodities-list">
      <li
        v-for="row in sortedCommodities"
        :key="row.commodity_id"
        class="broker-commodities__card"
        data-testid="commodity-card"
      >
        <div class="broker-commodities__card-head">
          <div class="broker-commodities__identity">
            <strong>{{ row.display_name || row.commodity_name || `کالا #${row.commodity_id}` }}</strong>
            <span v-if="row.display_name && row.commodity_name">{{ row.commodity_name }}</span>
          </div>
          <div class="broker-commodities__badges">
            <AppStatusBadge :tone="row.pricing_mode === 'manual' ? 'info' : 'primary'">
              {{ row.pricing_mode === 'manual' ? 'قیمت دستی' : 'خودکار از بازار' }}
            </AppStatusBadge>
            <AppSwitch
              :model-value="row.is_enabled"
              :disabled="togglingCommodityId === row.commodity_id"
              :label="row.is_enabled ? 'فعال' : 'غیرفعال'"
              data-testid="commodity-toggle"
              @update:model-value="toggleEnabled(row)"
            />
          </div>
        </div>

        <dl class="broker-commodities__meta">
          <div>
            <dt>نرخ / اختلاف</dt>
            <dd>{{ spreadSummary(row) }}</dd>
          </div>
          <div v-if="quantitySummary(row)">
            <dt>بازه مقدار</dt>
            <dd>{{ quantitySummary(row) }}</dd>
          </div>
          <div>
            <dt>ترتیب نمایش</dt>
            <dd>{{ row.display_order.toLocaleString('fa-IR') }}</dd>
          </div>
          <div>
            <dt>کارمزد</dt>
            <dd data-testid="commodity-default-commission-value">
              کارمزد پیش‌فرض: {{ defaultCommissionFor(row).toLocaleString('fa-IR') }} تومان
            </dd>
          </div>
        </dl>

        <div
          v-if="row.live_rows && row.live_rows.length"
          class="broker-commodities__live"
          data-testid="commodity-live-rows"
        >
          <div
            v-for="live in row.live_rows"
            :key="live.settlement_type"
            class="broker-commodities__live-row"
          >
            <span class="broker-commodities__live-title">{{ liveRowLabel(live) }}</span>
            <span v-if="hasLivePrice(live)" class="broker-commodities__live-prices">
              خرید {{ formatToman(live.buy_price_toman) }} · فروش {{ formatToman(live.sell_price_toman) }}
            </span>
            <span v-else class="broker-commodities__live-unavailable">
              ناموجود (لنگر بیش از ۲۰ دقیقه)
            </span>
          </div>
        </div>

        <div class="broker-commodities__actions">
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            data-testid="commodity-edit"
            @click="openEdit(row)"
          >
            <template #icon><Pencil :size="16" /></template>
            ویرایش
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="danger"
            data-testid="commodity-delete"
            @click="requestDelete(row)"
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
      description="نرخ‌گذاری خودکار از بازار یا قیمت دستی به تومان کامل انجام می‌شود."
      @close="closeEditor"
    >
      <div class="broker-commodities__form" data-testid="commodity-form">
        <AppFormField label="کالا">
          <AppSelect
            v-model="selectedCommodityId"
            :options="commodityOptions"
            :disabled="isEditing"
            data-testid="commodity-select"
          />
        </AppFormField>
        <AppFormField label="نام نمایشی (اختیاری)">
          <AppInput v-model="formDisplayName" maxlength="80" data-testid="commodity-display-name" />
        </AppFormField>
        <div class="broker-commodities__form-row">
          <AppFormField label="ترتیب نمایش">
            <AppInput
              v-model="formDisplayOrder"
              type="number"
              min="0"
              step="1"
              dir="ltr"
              data-testid="commodity-order"
            />
          </AppFormField>
          <AppSwitch
            v-model="formEnabled"
            label="کالا فعال باشد"
            data-testid="commodity-enabled"
          />
        </div>

        <AppFormField label="شیوه قیمت‌گذاری">
          <AppSelect
            :model-value="formPricingMode"
            :options="[
              { value: 'auto_market', label: 'خودکار از بازار' },
              { value: 'manual', label: 'قیمت دستی' },
            ]"
            data-testid="commodity-pricing-mode"
            @update:model-value="formPricingMode = $event as StorefrontPricingMode"
          />
        </AppFormField>

        <template v-if="formPricingMode === 'auto_market'">
          <AppFormField label="نوع اختلاف قیمت">
            <AppSelect
              :model-value="formSpreadType"
              :options="[
                { value: 'fixed_toman', label: 'ثابت (تومان)' },
                { value: 'percent', label: 'درصدی (%)' },
              ]"
              data-testid="commodity-spread-type"
              @update:model-value="formSpreadType = $event as StorefrontSpreadType"
            />
          </AppFormField>
          <div class="broker-commodities__form-row">
            <AppFormField label="اختلاف خرید مشتری از شما" hint="افزایش نسبت به نرخ خرید از بازار.">
              <AppInput
                v-model="formBuySpread"
                type="number"
                min="0"
                step="0.01"
                dir="ltr"
                data-testid="commodity-buy-spread"
              />
            </AppFormField>
            <AppFormField label="اختلاف فروش مشتری به شما" hint="کاهش نسبت به نرخ فروش به بازار.">
              <AppInput
                v-model="formSellSpread"
                type="number"
                min="0"
                step="0.01"
                dir="ltr"
                data-testid="commodity-sell-spread"
              />
            </AppFormField>
          </div>
        </template>

        <template v-else>
          <div class="broker-commodities__form-row">
            <AppFormField label="قیمت خرید مشتری از شما (تومان)" hint="مبالغ به تومان کامل وارد شوند.">
              <AppInput
                v-model="formManualBuy"
                type="number"
                min="1"
                step="1"
                dir="ltr"
                data-testid="commodity-manual-buy"
              />
            </AppFormField>
            <AppFormField label="قیمت فروش مشتری به شما (تومان)" hint="مبالغ به تومان کامل وارد شوند.">
              <AppInput
                v-model="formManualSell"
                type="number"
                min="1"
                step="1"
                dir="ltr"
                data-testid="commodity-manual-sell"
              />
            </AppFormField>
          </div>
        </template>

        <div class="broker-commodities__form-row">
          <AppFormField label="حداقل مقدار (اختیاری)" hint="اعشار مجاز است؛ مثال ۰٫۵ برای طلای آب‌شده.">
            <AppInput
              v-model="formMinQuantity"
              type="number"
              min="0"
              step="0.001"
              dir="ltr"
              data-testid="commodity-min-quantity"
            />
          </AppFormField>
          <AppFormField label="حداکثر مقدار (اختیاری)">
            <AppInput
              v-model="formMaxQuantity"
              type="number"
              min="0"
              step="0.001"
              dir="ltr"
              data-testid="commodity-max-quantity"
            />
          </AppFormField>
        </div>

        <AppFormField
          label="کارمزد پیش‌فرض این سکه (تومان)"
          hint="مبلغ ثابت به تومان؛ خالی بگذارید تا مقدار پیش‌فرض مجموعه برای این سکه اعمال شود."
        >
          <AppInput
            v-model="formDefaultCommission"
            dir="ltr"
            inputmode="numeric"
            placeholder="۰"
            data-testid="commodity-default-commission"
          />
        </AppFormField>
      </div>

      <p
        v-if="formError"
        class="broker-commodities__error"
        role="alert"
        data-testid="commodity-form-error"
      >
        {{ formError }}
      </p>

      <template #actions>
        <AppButton type="button" variant="secondary" :disabled="saving" @click="closeEditor">
          انصراف
        </AppButton>
        <AppButton type="button" :loading="saving" data-testid="commodity-save" @click="submitCommodity">
          {{ isEditing ? 'ذخیره تغییرات' : 'افزودن کالا' }}
        </AppButton>
      </template>
    </AppResponsiveDialog>

    <AppConfirmDialog
      :open="confirmDeleteOpen"
      title="حذف کالا از وب‌اپ"
      message="با حذف کالا، نرخ آن از وب‌اپ مشتریان حذف می‌شود و سفارش‌گیری برای آن متوقف خواهد شد."
      confirm-label="حذف کالا"
      tone="danger"
      :busy="deleteBusy"
      :error="deleteError ?? undefined"
      @confirm="confirmDelete"
      @cancel="confirmDeleteOpen = false"
    />
  </section>
</template>


<style scoped>
.broker-commodities {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.broker-commodities__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.broker-commodities__hint {
  flex: 1 1 220px;
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-commodities__toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-commodities__list {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-commodities__card {
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
  padding: 0.9rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-commodities__card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.broker-commodities__identity {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-commodities__identity span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-commodities__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-commodities__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.25rem;
  margin: 0;
}

.broker-commodities__meta div {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
}

.broker-commodities__meta dt {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
}

.broker-commodities__meta dd {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-commodities__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-commodities__live {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  padding: 0.5rem 0.65rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-commodities__live-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.25rem 0.75rem;
  font-size: var(--md-sys-typescale-body-small-size);
  color: var(--md-sys-color-on-surface);
}

.broker-commodities__live-title {
  color: var(--md-sys-color-on-surface-variant);
}

.broker-commodities__live-unavailable {
  color: var(--md-sys-color-error);
}

.broker-commodities__form {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}

.broker-commodities__form-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 0.75rem;
  align-items: end;
}

.broker-commodities__error {
  margin: 0.75rem 0 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>

