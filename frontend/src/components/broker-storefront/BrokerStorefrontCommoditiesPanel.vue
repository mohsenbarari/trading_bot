<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Plus, Trash2 } from 'lucide-vue-next'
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
  type BrokerStorefrontCommodity,
  type CommodityCatalogItem,
  type CommodityUpsertPayload,
} from '../../services/brokerStorefrontApi'
import { formatExactToman } from '../../utils/brokerCommissionUnit'
import { normalizeAsciiDigits } from '../../utils/digits'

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
const selectedCommodityId = ref('')
const formDisplayName = ref('')
const formManualBuy = ref('')
const formManualSell = ref('')
const formError = ref<string | null>(null)
const saving = ref(false)

const confirmDeleteOpen = ref(false)
const pendingDelete = ref<BrokerStorefrontCommodity | null>(null)
const deleteBusy = ref(false)
const deleteError = ref<string | null>(null)

const sortedCommodities = computed(() =>
  [...commodities.value].sort(
    (left, right) => left.display_order - right.display_order || left.id - right.id,
  ),
)

const configuredIds = computed(() => new Set(commodities.value.map((row) => row.commodity_id)))

const availableCatalog = computed(() =>
  catalog.value.filter((item) => !configuredIds.value.has(item.id)),
)

const catalogSelectOptions = computed(() =>
  availableCatalog.value.map((item) => ({
    value: String(item.id),
    label: item.has_auto_pricing === false ? `${item.name} (قیمت دستی)` : item.name,
  })),
)

const selectedCatalogItem = computed<CommodityCatalogItem | null>(
  () => availableCatalog.value.find((item) => String(item.id) === selectedCommodityId.value) ?? null,
)

const requiresManualPrice = computed(() => selectedCatalogItem.value?.has_auto_pricing === false)

const autoOpenConsumed = ref(false)
const hasLoaded = ref(false)

function emitCommodityCounts() {
  emit('commodities-changed', {
    total: commodities.value.length,
    enabled: commodities.value.filter((row) => row.is_enabled).length,
  })
  emit('commodities-loaded', [...commodities.value])
}

function parsePositiveIntegerToman(rawValue: string): number | null {
  const cleaned = normalizeAsciiDigits(rawValue).replace(/[\s,_٬،]/g, '').trim()
  if (!cleaned) return null
  if (!/^\d+$/.test(cleaned)) return Number.NaN
  const parsed = Number(cleaned)
  if (!Number.isSafeInteger(parsed) || parsed <= 0) return Number.NaN
  return parsed
}

function readoutFor(rawValue: string): string {
  const parsed = parsePositiveIntegerToman(rawValue)
  if (parsed === null) return ''
  if (Number.isNaN(parsed)) return 'عدد صحیح مثبت وارد کنید.'
  return formatExactToman(parsed)
}

function isReadoutInvalid(rawValue: string): boolean {
  const parsed = parsePositiveIntegerToman(rawValue)
  return parsed !== null && Number.isNaN(parsed)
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

watch(selectedCommodityId, () => {
  formError.value = null
  if (!requiresManualPrice.value) {
    formManualBuy.value = ''
    formManualSell.value = ''
  }
})

const formValidationError = computed(() => {
  if (!selectedCommodityId.value) return 'انتخاب کالا الزامی است.'
  if (!requiresManualPrice.value) return null
  const buyRaw = formManualBuy.value.trim()
  const sellRaw = formManualSell.value.trim()
  if (!buyRaw || !sellRaw) {
    return 'وارد کردن قیمت خام خرید و فروش برای کالای قیمت دستی الزامی است.'
  }
  const buy = parsePositiveIntegerToman(buyRaw)
  const sell = parsePositiveIntegerToman(sellRaw)
  if (buy === null || sell === null || Number.isNaN(buy) || Number.isNaN(sell)) {
    return 'قیمت‌ها باید عدد صحیح مثبت به تومان کامل باشند.'
  }
  if (buy < sell) {
    return 'قیمت خرید مشتری نباید کمتر از قیمت فروش مشتری باشد.'
  }
  return null
})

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
        : 'همگام‌سازی کالاهای خودکار ممکن نشد.'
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
  formManualBuy.value = ''
  formManualSell.value = ''
  formError.value = null
}

function openCreate() {
  resetForm()
  editorOpen.value = true
}

function closeEditor() {
  if (saving.value) return
  editorOpen.value = false
}

function nextDisplayOrder(): number {
  if (!commodities.value.length) return 0
  return commodities.value.reduce((max, row) => Math.max(max, row.display_order), -1) + 1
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

function buildCreatePayload(): CommodityUpsertPayload {
  const manual = requiresManualPrice.value
  return {
    display_name: formDisplayName.value.trim() || null,
    display_order: nextDisplayOrder(),
    is_enabled: true,
    pricing_mode: manual ? 'manual' : 'auto_market',
    spread_type: 'fixed_toman',
    buy_spread_value: 0,
    sell_spread_value: 0,
    manual_buy_price_toman: manual ? parsePositiveIntegerToman(formManualBuy.value) : null,
    manual_sell_price_toman: manual ? parsePositiveIntegerToman(formManualSell.value) : null,
  }
}

async function submitCommodity() {
  if (saving.value) return
  const validation = formValidationError.value
  if (validation) {
    formError.value = validation
    return
  }
  const commodityId = Number(selectedCommodityId.value)
  if (!Number.isFinite(commodityId) || commodityId <= 0) {
    formError.value = 'انتخاب کالا الزامی است.'
    return
  }
  saving.value = true
  formError.value = null
  try {
    const saved = await upsertStorefrontCommodity(commodityId, buildCreatePayload())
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
        در این بخش فقط کالاهای قابل معامله وب‌اپ را اضافه، فعال/غیرفعال یا حذف کنید. ویرایش قیمت‌های خام در تب «تابلو» و کارمزد پیش‌فرض در «پیشخوان» انجام می‌شود.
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
          همگام‌سازی کالاهای خودکار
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

    <p
      v-if="actionError"
      class="broker-commodities__error"
      role="alert"
      data-testid="commodities-action-error"
    >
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
      message="برای نمایش نرخ‌ها به مشتریان، نخستین کالای قابل معامله را اضافه کنید."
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
          همگام‌سازی کالاهای خودکار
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
          </div>
          <div class="broker-commodities__badges">
            <AppStatusBadge
              :tone="row.has_auto_pricing === false ? 'info' : 'primary'"
              data-testid="commodity-pricing-badge"
            >
              {{ row.has_auto_pricing === false ? 'قیمت دستی' : 'تابلو خودکار' }}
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

        <div class="broker-commodities__actions">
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
      title="افزودن کالا به وب‌اپ"
      description="کالاهای خودکار از مدل تخمین قیمت می‌گیرند و برای کالای بدون مدل، قیمت خام را وارد کنید."
      @close="closeEditor"
    >
      <div class="broker-commodities__form" data-testid="commodity-form">
        <AppFormField label="کالا">
          <AppSelect
            v-model="selectedCommodityId"
            :options="catalogSelectOptions"
            data-testid="commodity-select"
          />
        </AppFormField>
        <AppFormField label="نام نمایشی (اختیاری)">
          <AppInput v-model="formDisplayName" maxlength="80" data-testid="commodity-display-name" />
        </AppFormField>

        <div v-if="requiresManualPrice" class="broker-commodities__form-row">
          <div class="broker-commodities__field">
            <AppFormField label="قیمت خام خرید مشتری (تومان)">
              <AppInput
                v-model="formManualBuy"
                dir="ltr"
                inputmode="numeric"
                placeholder="۰"
                data-testid="commodity-manual-buy"
              />
            </AppFormField>
            <p
              class="broker-commodities__readout"
              :class="{ 'is-invalid': isReadoutInvalid(formManualBuy) }"
              data-testid="commodity-manual-buy-readout"
            >
              {{ readoutFor(formManualBuy) }}
            </p>
          </div>
          <div class="broker-commodities__field">
            <AppFormField label="قیمت خام فروش مشتری (تومان)">
              <AppInput
                v-model="formManualSell"
                dir="ltr"
                inputmode="numeric"
                placeholder="۰"
                data-testid="commodity-manual-sell"
              />
            </AppFormField>
            <p
              class="broker-commodities__readout"
              :class="{ 'is-invalid': isReadoutInvalid(formManualSell) }"
              data-testid="commodity-manual-sell-readout"
            >
              {{ readoutFor(formManualSell) }}
            </p>
          </div>
        </div>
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
          افزودن کالا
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

.broker-commodities__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-commodities__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-commodities__form {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}

.broker-commodities__form-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 0.75rem;
  align-items: start;
}

.broker-commodities__field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-commodities__readout {
  min-height: 1.25rem;
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-commodities__readout.is-invalid {
  color: var(--md-sys-color-error);
}

.broker-commodities__error {
  margin: 0.75rem 0 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>
