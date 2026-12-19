<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Plus, RefreshCw, RotateCcw } from 'lucide-vue-next'
import {
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppFormField,
  AppInput,
  AppLoadingState,
  AppStatusBadge,
} from '../ui'
import {
  getStorefrontCommodities,
  upsertStorefrontCommodity,
  type BrokerCommodityLiveRow,
  type BrokerStorefrontCommodity,
  type CommodityUpsertPayload,
  type SettlementKey,
  type SettlementPriceOverride,
  type SettlementPricesMap,
} from '../../services/brokerStorefrontApi'
import { formatExactToman } from '../../utils/brokerCommissionUnit'
import { normalizeAsciiDigits } from '../../utils/digits'

const SETTLEMENT_KEYS: SettlementKey[] = ['cash', 'tomorrow', 'day_after']
const SETTLEMENT_LABELS: Record<SettlementKey, string> = {
  cash: 'نقد',
  tomorrow: 'فردا',
  day_after: 'پس‌فردا',
}

interface SettlementDraft {
  buy: string
  sell: string
}

type CommodityDraft = Record<SettlementKey, SettlementDraft>

const props = withDefaults(
  defineProps<{
    commodities?: BrokerStorefrontCommodity[]
    loading?: boolean
  }>(),
  {
    commodities: () => [],
    loading: false,
  },
)

const emit = defineEmits<{
  'commodities-loaded': [rows: BrokerStorefrontCommodity[]]
  'commodities-changed': [counts: { total: number; enabled: number }]
  'navigate-commodities': []
}>()

const commodities = ref<BrokerStorefrontCommodity[]>([...(props.commodities ?? [])])
const drafts = ref<Record<string, CommodityDraft>>({})
const loadingInternal = ref(false)
const loadError = ref<string | null>(null)
const actionError = ref<string | null>(null)
const savingByCommodity = ref<Record<number, boolean>>({})
const saveErrors = ref<Record<number, string | null>>({})
const saveNotices = ref<Record<number, string | null>>({})
let loadController: AbortController | null = null

const sortedCommodities = computed(() =>
  [...commodities.value].sort(
    (left, right) => left.display_order - right.display_order || left.id - right.id,
  ),
)

const isLoading = computed(() => props.loading || loadingInternal.value)

function emptyDraft(): CommodityDraft {
  return {
    cash: { buy: '', sell: '' },
    tomorrow: { buy: '', sell: '' },
    day_after: { buy: '', sell: '' },
  }
}

function findLiveRow(
  row: BrokerStorefrontCommodity,
  key: SettlementKey,
): BrokerCommodityLiveRow | null {
  return row.live_rows?.find((live) => live.settlement_type === key) ?? null
}

function savedOverrideFor(
  row: BrokerStorefrontCommodity,
  key: SettlementKey,
): SettlementPriceOverride | null {
  const entry = row.settlement_prices_toman?.[key]
  if (
    entry &&
    typeof entry.buy_toman === 'number' &&
    typeof entry.sell_toman === 'number'
  ) {
    return { buy_toman: entry.buy_toman, sell_toman: entry.sell_toman }
  }
  const live = findLiveRow(row, key)
  if (
    live?.is_manual_override &&
    typeof live.manual_buy_price_toman === 'number' &&
    typeof live.manual_sell_price_toman === 'number'
  ) {
    return {
      buy_toman: live.manual_buy_price_toman,
      sell_toman: live.manual_sell_price_toman,
    }
  }
  return null
}

function draftForRow(row: BrokerStorefrontCommodity): CommodityDraft {
  const draft = emptyDraft()
  for (const key of SETTLEMENT_KEYS) {
    const override = savedOverrideFor(row, key)
    if (override) {
      draft[key] = { buy: String(override.buy_toman), sell: String(override.sell_toman) }
    }
  }
  return draft
}

function buildDrafts(rows: BrokerStorefrontCommodity[]): Record<string, CommodityDraft> {
  const next: Record<string, CommodityDraft> = {}
  for (const row of rows) {
    next[String(row.commodity_id)] = draftForRow(row)
  }
  return next
}

drafts.value = buildDrafts(commodities.value)

function rowDraft(row: BrokerStorefrontCommodity): CommodityDraft {
  return drafts.value[String(row.commodity_id)] ?? emptyDraft()
}

function draftBuy(row: BrokerStorefrontCommodity, key: SettlementKey): string {
  return rowDraft(row)[key].buy
}

function draftSell(row: BrokerStorefrontCommodity, key: SettlementKey): string {
  return rowDraft(row)[key].sell
}

function clearCommodityMessages(commodityId: number) {
  saveErrors.value = { ...saveErrors.value, [commodityId]: null }
  saveNotices.value = { ...saveNotices.value, [commodityId]: null }
}

function updateDraft(
  commodityId: number,
  key: SettlementKey,
  side: keyof SettlementDraft,
  value: string,
) {
  const current = drafts.value[String(commodityId)] ?? emptyDraft()
  drafts.value = {
    ...drafts.value,
    [String(commodityId)]: {
      ...current,
      [key]: { ...current[key], [side]: value },
    },
  }
  clearCommodityMessages(commodityId)
}

function clearSettlementDraft(commodityId: number, key: SettlementKey) {
  const current = drafts.value[String(commodityId)] ?? emptyDraft()
  drafts.value = {
    ...drafts.value,
    [String(commodityId)]: {
      ...current,
      [key]: { buy: '', sell: '' },
    },
  }
  clearCommodityMessages(commodityId)
}

function parsePositiveIntegerToman(raw: string): number | null {
  const cleaned = normalizeAsciiDigits(raw).replace(/[\s,_٬،]/g, '').trim()
  if (!cleaned) return null
  if (!/^\d+$/.test(cleaned)) return Number.NaN
  const parsed = Number(cleaned)
  if (!Number.isSafeInteger(parsed) || parsed <= 0) return Number.NaN
  return parsed
}

function readoutFor(raw: string): string {
  const parsed = parsePositiveIntegerToman(raw)
  if (parsed === null) return ''
  if (Number.isNaN(parsed)) return 'عدد صحیح مثبت وارد کنید.'
  return formatExactToman(parsed)
}

function isReadoutInvalid(raw: string): boolean {
  const parsed = parsePositiveIntegerToman(raw)
  return parsed !== null && Number.isNaN(parsed)
}

function formatTomanOrDash(value: number | null | undefined): string {
  return formatExactToman(value) || '—'
}

function autoReferenceText(row: BrokerStorefrontCommodity, key: SettlementKey): string {
  const live = findLiveRow(row, key)
  const autoBuy = live?.auto_buy_price_toman ?? null
  const autoSell = live?.auto_sell_price_toman ?? null
  if (autoBuy === null && autoSell === null) return 'نرخ خودکار ناموجود'
  return `خودکار: خرید ${formatTomanOrDash(autoBuy)} · فروش ${formatTomanOrDash(autoSell)}`
}

function pricePlaceholder(
  row: BrokerStorefrontCommodity,
  key: SettlementKey,
  side: keyof SettlementDraft,
): string {
  const live = findLiveRow(row, key)
  const autoPrice = side === 'buy' ? live?.auto_buy_price_toman : live?.auto_sell_price_toman
  const baseManual =
    side === 'buy' ? row.manual_buy_price_toman : row.manual_sell_price_toman
  const fallback =
    typeof autoPrice === 'number' && autoPrice > 0 ? autoPrice : baseManual
  return typeof fallback === 'number' && fallback > 0 ? formatExactToman(fallback) : ''
}

function isCashOutsideHours(row: BrokerStorefrontCommodity, key: SettlementKey): boolean {
  if (key !== 'cash') return false
  return findLiveRow(row, key)?.is_visible_to_customers === false
}

function hasSavedOverride(row: BrokerStorefrontCommodity): boolean {
  if (SETTLEMENT_KEYS.some((key) => savedOverrideFor(row, key) !== null)) return true
  return Boolean(row.live_rows?.some((live) => live.is_manual_override))
}

function hasEnteredOverride(row: BrokerStorefrontCommodity): boolean {
  const draft = rowDraft(row)
  return SETTLEMENT_KEYS.some((key) =>
    Boolean(draft[key].buy.trim() || draft[key].sell.trim()),
  )
}

function pricingState(row: BrokerStorefrontCommodity): {
  label: string
  tone: 'primary' | 'warning' | 'info'
} {
  if (row.pricing_mode === 'manual') {
    return { label: 'قیمت دستی', tone: 'info' }
  }
  if (hasSavedOverride(row) || hasEnteredOverride(row)) {
    return { label: 'دارای اصلاح دستی', tone: 'warning' }
  }
  return { label: 'خودکار از مدل تخمین', tone: 'primary' }
}

function showResetButton(row: BrokerStorefrontCommodity, key: SettlementKey): boolean {
  if (row.has_auto_pricing === false) return false
  const draft = rowDraft(row)[key]
  return Boolean(draft.buy.trim() || draft.sell.trim())
}

function validateDraft(row: BrokerStorefrontCommodity): {
  error: string | null
  prices: SettlementPricesMap
} {
  const draft = rowDraft(row)
  const prices: SettlementPricesMap = {}
  for (const key of SETTLEMENT_KEYS) {
    const buyRaw = draft[key].buy.trim()
    const sellRaw = draft[key].sell.trim()
    if (!buyRaw && !sellRaw) {
      prices[key] = null
      continue
    }
    const label = SETTLEMENT_LABELS[key]
    if (!buyRaw || !sellRaw) {
      return {
        error: `در ردیف «${label}»، وارد کردن هر دو قیمت خرید و فروش الزامی است.`,
        prices,
      }
    }
    const buy = parsePositiveIntegerToman(buyRaw)
    const sell = parsePositiveIntegerToman(sellRaw)
    if (buy === null || sell === null || Number.isNaN(buy) || Number.isNaN(sell)) {
      return {
        error: `در ردیف «${label}»، قیمت‌ها باید عدد صحیح مثبت به تومان کامل باشند.`,
        prices,
      }
    }
    if (buy < sell) {
      return {
        error: `در ردیف «${label}»، قیمت خرید مشتری نباید کمتر از قیمت فروش مشتری باشد.`,
        prices,
      }
    }
    prices[key] = { buy_toman: buy, sell_toman: sell }
  }
  return { error: null, prices }
}

function buildPayload(
  row: BrokerStorefrontCommodity,
  prices: SettlementPricesMap,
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
    default_commission_toman: row.default_commission_toman ?? 0,
    settlement_prices_toman: prices,
  }
}

function emitCommodityCounts() {
  emit('commodities-changed', {
    total: commodities.value.length,
    enabled: commodities.value.filter((row) => row.is_enabled).length,
  })
  emit('commodities-loaded', [...commodities.value])
}

async function loadCommodities() {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  loadingInternal.value = true
  loadError.value = null
  actionError.value = null
  try {
    const rows = await getStorefrontCommodities(controller.signal)
    if (controller.signal.aborted) return
    commodities.value = rows
    drafts.value = buildDrafts(rows)
    saveErrors.value = {}
    saveNotices.value = {}
    emitCommodityCounts()
  } catch (caught) {
    if (controller.signal.aborted) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    const message =
      caught instanceof Error && caught.message
        ? caught.message
        : 'دریافت نرخ‌های تابلو ممکن نشد.'
    if (commodities.value.length) {
      actionError.value = message
    } else {
      loadError.value = message
    }
  } finally {
    if (loadController === controller) loadController = null
    if (!controller.signal.aborted) loadingInternal.value = false
  }
}

async function saveCommodity(row: BrokerStorefrontCommodity) {
  const commodityId = row.commodity_id
  if (savingByCommodity.value[commodityId]) return
  const { error: validationError, prices } = validateDraft(row)
  if (validationError) {
    saveErrors.value = { ...saveErrors.value, [commodityId]: validationError }
    saveNotices.value = { ...saveNotices.value, [commodityId]: null }
    return
  }
  savingByCommodity.value = { ...savingByCommodity.value, [commodityId]: true }
  clearCommodityMessages(commodityId)
  try {
    const saved = await upsertStorefrontCommodity(commodityId, buildPayload(row, prices))
    commodities.value = commodities.value.map((item) =>
      item.commodity_id === saved.commodity_id ? saved : item,
    )
    drafts.value = {
      ...drafts.value,
      [String(saved.commodity_id)]: draftForRow(saved),
    }
    emitCommodityCounts()
    saveNotices.value = {
      ...saveNotices.value,
      [commodityId]: 'نرخ‌های این کالا ذخیره شد.',
    }
  } catch (caught) {
    saveErrors.value = {
      ...saveErrors.value,
      [commodityId]:
        caught instanceof Error && caught.message
          ? caught.message
          : 'ذخیره نرخ‌های این کالا ممکن نشد.',
    }
  } finally {
    savingByCommodity.value = { ...savingByCommodity.value, [commodityId]: false }
  }
}

onMounted(() => {
  void loadCommodities()
})

onBeforeUnmount(() => {
  loadController?.abort()
  loadController = null
})
</script>

<template>
  <section class="broker-board" data-testid="board-panel">
    <header class="broker-board__toolbar">
      <p class="broker-board__banner" data-testid="board-info-banner">
        قیمت‌های این تابلو نرخ خام (پیش از اعمال کارمزد مشتریان) هستند؛ کارمزد هر مشتری به‌صورت خودکار روی این اعداد اعمال می‌شود.
      </p>
      <AppButton
        type="button"
        variant="secondary"
        :loading="isLoading"
        :disabled="isLoading"
        data-testid="board-refresh"
        @click="loadCommodities"
      >
        <template #icon><RefreshCw :size="18" /></template>
        به‌روزرسانی تابلو
      </AppButton>
    </header>

    <p
      v-if="actionError"
      class="broker-board__error"
      role="alert"
      data-testid="board-action-error"
    >
      {{ actionError }}
    </p>

    <AppLoadingState v-if="isLoading && !sortedCommodities.length" label="در حال دریافت تابلو" />
    <AppErrorState
      v-else-if="loadError && !sortedCommodities.length"
      title="دریافت تابلو ممکن نشد"
      :message="loadError"
    >
      <template #actions>
        <AppButton type="button" :loading="isLoading" @click="loadCommodities">
          تلاش دوباره
        </AppButton>
      </template>
    </AppErrorState>
    <AppEmptyState
      v-else-if="!sortedCommodities.length"
      title="هنوز کالایی برای تابلو تعریف نشده است"
      message="برای ثبت نرخ خام، ابتدا کالاهای قابل معامله وب‌اپ را در بخش «کالاها» اضافه کنید."
      tone="info"
      data-testid="board-empty"
    >
      <template #actions>
        <AppButton
          type="button"
          data-testid="board-empty-commodities"
          @click="emit('navigate-commodities')"
        >
          <template #icon><Plus :size="18" /></template>
          افزودن کالا
        </AppButton>
      </template>
    </AppEmptyState>

    <ul v-else class="broker-board__list" data-testid="board-list">
      <li
        v-for="row in sortedCommodities"
        :key="row.commodity_id"
        class="broker-board__card"
        data-testid="board-card"
      >
        <header class="broker-board__card-head">
          <div class="broker-board__identity">
            <strong>{{ row.display_name || row.commodity_name || `کالا #${row.commodity_id}` }}</strong>
            <span v-if="row.display_name && row.commodity_name">{{ row.commodity_name }}</span>
          </div>
          <div class="broker-board__badges">
            <AppStatusBadge :tone="pricingState(row).tone">
              {{ pricingState(row).label }}
            </AppStatusBadge>
            <AppStatusBadge :tone="row.is_enabled ? 'success' : 'neutral'">
              {{ row.is_enabled ? 'فعال' : 'غیرفعال' }}
            </AppStatusBadge>
          </div>
        </header>

        <div class="broker-board__settlements">
          <section
            v-for="key in SETTLEMENT_KEYS"
            :key="key"
            class="broker-board__settlement"
            :data-testid="`board-settlement-${row.commodity_id}-${key}`"
          >
            <header class="broker-board__settlement-head">
              <div class="broker-board__settlement-title">
                <strong>{{ SETTLEMENT_LABELS[key] }}</strong>
                <span
                  v-if="isCashOutsideHours(row, key)"
                  class="broker-board__tag"
                  data-testid="board-cash-outside-hours"
                >
                  خارج از ساعت نقد
                </span>
              </div>
              <span class="broker-board__auto-ref">
                {{ autoReferenceText(row, key) }}
              </span>
            </header>

            <div class="broker-board__fields">
              <div class="broker-board__field">
                <AppFormField label="خام خرید مشتری (بخرید — تومان)">
                  <AppInput
                    :model-value="draftBuy(row, key)"
                    dir="ltr"
                    inputmode="numeric"
                    :placeholder="pricePlaceholder(row, key, 'buy')"
                    :data-testid="`board-buy-${row.commodity_id}-${key}`"
                    @update:model-value="
                      (value) => updateDraft(row.commodity_id, key, 'buy', String(value))
                    "
                  />
                </AppFormField>
                <p
                  class="broker-board__readout"
                  :class="{ 'is-invalid': isReadoutInvalid(draftBuy(row, key)) }"
                  :data-testid="`board-buy-readout-${row.commodity_id}-${key}`"
                >
                  {{ readoutFor(draftBuy(row, key)) }}
                </p>
              </div>

              <div class="broker-board__field">
                <AppFormField label="خام فروش مشتری (بفروشید — تومان)">
                  <AppInput
                    :model-value="draftSell(row, key)"
                    dir="ltr"
                    inputmode="numeric"
                    :placeholder="pricePlaceholder(row, key, 'sell')"
                    :data-testid="`board-sell-${row.commodity_id}-${key}`"
                    @update:model-value="
                      (value) => updateDraft(row.commodity_id, key, 'sell', String(value))
                    "
                  />
                </AppFormField>
                <p
                  class="broker-board__readout"
                  :class="{ 'is-invalid': isReadoutInvalid(draftSell(row, key)) }"
                  :data-testid="`board-sell-readout-${row.commodity_id}-${key}`"
                >
                  {{ readoutFor(draftSell(row, key)) }}
                </p>
              </div>
            </div>

            <div v-if="showResetButton(row, key)" class="broker-board__settlement-actions">
              <AppButton
                type="button"
                size="sm"
                variant="ghost"
                :data-testid="`board-reset-${row.commodity_id}-${key}`"
                @click="clearSettlementDraft(row.commodity_id, key)"
              >
                <template #icon><RotateCcw :size="14" /></template>
                بازگشت به خودکار
              </AppButton>
            </div>
          </section>
        </div>

        <p
          v-if="saveErrors[row.commodity_id]"
          class="broker-board__error"
          role="alert"
          :data-testid="`board-error-${row.commodity_id}`"
        >
          {{ saveErrors[row.commodity_id] }}
        </p>
        <p
          v-else-if="saveNotices[row.commodity_id]"
          class="broker-board__notice"
          role="status"
          :data-testid="`board-notice-${row.commodity_id}`"
        >
          {{ saveNotices[row.commodity_id] }}
        </p>

        <div class="broker-board__actions">
          <AppButton
            type="button"
            :loading="Boolean(savingByCommodity[row.commodity_id])"
            :disabled="Boolean(savingByCommodity[row.commodity_id])"
            :data-testid="`board-save-${row.commodity_id}`"
            @click="saveCommodity(row)"
          >
            ذخیره نرخ‌های این کالا
          </AppButton>
        </div>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.broker-board {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.broker-board__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem;
}

.broker-board__banner {
  flex: 1 1 320px;
  margin: 0;
  padding: 0.75rem 0.9rem;
  border: 1px solid color-mix(in srgb, var(--md-sys-color-primary) 35%, transparent);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: var(--md-sys-typescale-body-medium-size);
  line-height: 1.8;
}

.broker-board__list {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-board__card {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  padding: 0.95rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-board__card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.broker-board__identity {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-board__identity span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-board__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-board__settlements {
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
}

.broker-board__settlement {
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
  padding: 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
}

.broker-board__settlement-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.35rem 0.75rem;
}

.broker-board__settlement-title {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.4rem;
}

.broker-board__tag {
  display: inline-flex;
  align-items: center;
  padding: 0.1rem 0.45rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-ext-color-warning-container);
  color: var(--md-ext-color-on-warning-container);
  font-size: var(--md-sys-typescale-label-small-size);
  line-height: 1.6;
}

.broker-board__auto-ref {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-board__fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 0.65rem;
  align-items: start;
}

.broker-board__field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-board__readout {
  min-height: 1.25rem;
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-board__readout.is-invalid {
  color: var(--md-sys-color-error);
}

.broker-board__settlement-actions {
  display: flex;
  justify-content: flex-end;
}

.broker-board__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.broker-board__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-board__notice {
  margin: 0;
  color: var(--md-ext-color-success);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>
