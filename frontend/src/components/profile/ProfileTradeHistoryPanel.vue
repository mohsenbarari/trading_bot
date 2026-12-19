<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  AppActionOverflow,
  AppBottomSheet,
  AppButton,
  AppEmptyState,
  AppFilterChips,
  AppFormField,
  AppInsetGroup,
  AppSelect,
  AppSkeleton,
  AppStatusBadge,
} from '../ui'
import CustomerNameWithBadge from '../CustomerNameWithBadge.vue'
import JalaliDatePicker from '../JalaliDatePicker.vue'
import ProfileTradeHistory from './ProfileTradeHistory.vue'
import type {
  ProfileFilterOption,
  ProfilePresetChipOption,
  ProfileTradeHistoryItem,
} from './types'
import { normalizeSettlementType, tradeSettlementLabel } from '../../utils/settlementType'
import { resolveTradeParticipantProfileTarget } from '../../utils/accountantChatIdentity'
import { vRipple } from '../../directives/ripple'

const props = withDefaults(defineProps<{
  title: string
  trades: ProfileTradeHistoryItem[]
  emptyText: string
  loading?: boolean
  loadingMore?: boolean
  hasMore?: boolean
  hasLoadedOnce?: boolean
  error?: string
  paginationError?: string
  perspectiveUserId?: number | null
  profileUserId?: number | null
  shouldHideCustomerTradeRelationshipDetails?: boolean
  customerContextFallback?: { ownerAccountName: string | null; customerTier: 'tier1' | 'tier2' } | null
  presetOptions?: ProfilePresetChipOption[]
  presetValue?: string
  fromDateLabel?: string
  toDateLabel?: string
  showCounterpartyFilter?: boolean
  commodityOptions?: ProfileFilterOption[]
  commodityOptionsLoading?: boolean
  tradeTypeOptions?: ProfileFilterOption[]
  settlementTypeOptions?: ProfileFilterOption[]
  counterpartyOptions?: ProfileFilterOption[]
  counterpartyOptionsLoading?: boolean
  counterpartyError?: string
  overflowActions?: Array<{ id: string; label: string; disabled?: boolean }>
}>(), {
  loading: false,
  loadingMore: false,
  hasMore: false,
  hasLoadedOnce: false,
  error: '',
  paginationError: '',
  perspectiveUserId: null,
  profileUserId: null,
  shouldHideCustomerTradeRelationshipDetails: true,
  customerContextFallback: null,
  presetOptions: () => [],
  presetValue: '',
  fromDateLabel: '',
  toDateLabel: '',
  showCounterpartyFilter: false,
  commodityOptions: () => [],
  commodityOptionsLoading: false,
  tradeTypeOptions: () => [],
  settlementTypeOptions: () => [],
  counterpartyOptions: () => [],
  counterpartyOptionsLoading: false,
  counterpartyError: '',
  overflowActions: () => [],
})

const emit = defineEmits<{
  'apply-filters': []
  'reset-filters': []
  'preset-change': [value: string]
  overflow: [id: string]
  'load-more': []
  'retry-load-more': []
  'open-counterparty': [targetUserId: number]
  'load-commodity-options': []
  'load-counterparty-options': []
}>()

const fromDate = defineModel<string>('fromDate', { default: '' })
const toDate = defineModel<string>('toDate', { default: '' })
const commodityQuery = defineModel<string>('commodityQuery', { default: '' })
const tradeType = defineModel<string>('tradeType', { default: '' })
const settlementType = defineModel<string>('settlementType', { default: '' })
const counterpartyValue = defineModel<string>('counterpartyValue', { default: '' })

const filterSheetOpen = ref(false)

const commodityLabel = computed(() => (
  typeof commodityQuery.value === 'string' ? commodityQuery.value.trim() : ''
))

const counterpartyLabel = computed(() => {
  if (!counterpartyValue.value) return ''
  const selected = props.counterpartyOptions.find((option) => option.value === counterpartyValue.value)
  return selected ? selected.label : ''
})

type ActiveFilterChip = { key: string; label: string; clear: () => void }

const activeFilterChips = computed<ActiveFilterChip[]>(() => {
  const chips: ActiveFilterChip[] = []
  if (fromDate.value) {
    chips.push({
      key: 'from-date',
      label: `از ${props.fromDateLabel || fromDate.value}`,
      clear: () => { fromDate.value = '' },
    })
  }
  if (toDate.value) {
    chips.push({
      key: 'to-date',
      label: `تا ${props.toDateLabel || toDate.value}`,
      clear: () => { toDate.value = '' },
    })
  }
  if (commodityLabel.value) {
    chips.push({ key: 'commodity', label: `کالا: ${commodityLabel.value}`, clear: () => { commodityQuery.value = '' } })
  }
  if (tradeType.value) {
    chips.push({
      key: 'trade-type',
      label: `جهت: ${tradeType.value === 'buy' ? 'خرید' : 'فروش'}`,
      clear: () => { tradeType.value = '' },
    })
  }
  if (settlementType.value) {
    chips.push({
      key: 'settlement-type',
      label: `تسویه: ${tradeSettlementLabel(settlementType.value)}`,
      clear: () => { settlementType.value = '' },
    })
  }
  if (counterpartyLabel.value) {
    chips.push({
      key: 'counterparty',
      label: `طرف دیگر: ${counterpartyLabel.value}`,
      clear: () => { counterpartyValue.value = '' },
    })
  }
  return chips
})

const activeFilterCount = computed(() => activeFilterChips.value.length)
const activeFilterSummary = computed(() => activeFilterChips.value.map((chip) => chip.label).join(' | '))

function clearFilter(chip: ActiveFilterChip) {
  if (chip.key === 'from-date' || chip.key === 'to-date') {
    emit('preset-change', '')
  }
  chip.clear()
  emit('apply-filters')
}

function handlePresetChange(value: string) {
  emit('preset-change', value)
}

function handleDateInput() {
  emit('preset-change', '')
  emit('load-commodity-options')
}

function openFilterSheet() {
  filterSheetOpen.value = true
  emit('load-commodity-options')
  emit('load-counterparty-options')
}

function applyAndCloseSheet() {
  filterSheetOpen.value = false
  emit('apply-filters')
}

function resetAndCloseSheet() {
  filterSheetOpen.value = false
  emit('reset-filters')
}

function tradeBadgeVariant(trade: ProfileTradeHistoryItem) {
  const type = trade.trade_type?.toUpperCase()
  const isPerspectiveResponder = Number(trade.responder_user_id) === Number(props.perspectiveUserId)
  if (isPerspectiveResponder) {
    return type === 'BUY' ? 'buy' : 'sell'
  }
  return type === 'BUY' ? 'sell' : 'buy'
}

function tradeBadgeLabel(trade: ProfileTradeHistoryItem) {
  return tradeBadgeVariant(trade) === 'buy' ? 'خرید' : 'فروش'
}

function toFaNumber(value: unknown) {
  const numericValue = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(numericValue) ? numericValue.toLocaleString('fa-IR') : 'نامشخص'
}

function formatTradePrice(value: unknown) {
  return toFaNumber(value)
}

function formatTradeQuantity(value: unknown) {
  return toFaNumber(value)
}

function settlementChipVariant(trade: ProfileTradeHistoryItem) {
  return normalizeSettlementType(trade.settlement_type)
}

function tradeSettlementText(trade: ProfileTradeHistoryItem) {
  return tradeSettlementLabel(trade.settlement_type)
}

function tradeCounterpartyLabel(trade: ProfileTradeHistoryItem) {
  if (typeof trade.counterparty_name === 'string' && trade.counterparty_name.trim()) {
    return trade.counterparty_name
  }
  return Number(trade.responder_user_id) === Number(props.profileUserId)
    ? trade.offer_user_name ?? ''
    : trade.responder_user_name ?? ''
}

function tradeCounterpartyProfileId(trade: ProfileTradeHistoryItem): number | null {
  if (
    Number.isInteger(trade.counterparty_profile_user_id)
    && typeof trade.counterparty_profile_account_name === 'string'
    && trade.counterparty_profile_account_name.trim()
  ) {
    return Number(trade.counterparty_profile_user_id)
  }
  const perspectiveSide = Number(trade.responder_user_id) === Number(props.profileUserId)
    ? 'offer_user'
    : 'responder_user'
  const resolvedTarget = resolveTradeParticipantProfileTarget(trade, perspectiveSide)
  return resolvedTarget ? resolvedTarget.id : null
}

function openCounterpartyProfile(trade: ProfileTradeHistoryItem) {
  const targetUserId = tradeCounterpartyProfileId(trade)
  if (!targetUserId) return
  emit('open-counterparty', targetUserId)
}

function customerTierText(tier: 'tier1' | 'tier2' | null | undefined) {
  if (tier === 'tier2') return 'سطح 2'
  if (tier === 'tier1') return 'سطح 1'
  return 'سطح نامشخص'
}

function showTradeCustomerContext(trade: ProfileTradeHistoryItem) {
  if (!trade.customer_context_visible) {
    return props.customerContextFallback !== null
  }
  return Boolean(trade.customer_context_management_name || trade.customer_context_tier)
}

function tradeCustomerContextManagementName(trade: ProfileTradeHistoryItem) {
  return typeof trade.customer_context_management_name === 'string' && trade.customer_context_management_name.trim()
    ? trade.customer_context_management_name
    : null
}

function tradeCustomerContextOwnerAccountName(trade: ProfileTradeHistoryItem) {
  if (trade.customer_context_visible) return null
  return props.customerContextFallback?.ownerAccountName ?? null
}

function tradeCustomerContextTier(trade: ProfileTradeHistoryItem) {
  if (trade.customer_context_tier === 'tier1' || trade.customer_context_tier === 'tier2') {
    return trade.customer_context_tier
  }
  return props.customerContextFallback?.customerTier ?? null
}
</script>

<template>
  <ProfileTradeHistory :title="title">
    <div class="profile-section-card__body">
      <div class="history-toolbar">
        <AppFilterChips
          :model-value="presetValue"
          :options="presetOptions"
          label="بازه‌های آماده تاریخچه معاملات"
          focus-selection-on-keyboard
          @update:model-value="handlePresetChange"
        />

        <div class="history-toolbar-actions">
          <AppButton type="button" size="sm" class="history-apply-btn" @click="emit('apply-filters')">
            اعمال فیلتر
          </AppButton>
          <AppButton
            type="button"
            size="sm"
            variant="secondary"
            class="history-advanced-filter-btn"
            @click="openFilterSheet"
          >
            فیلترهای پیشرفته
            <AppStatusBadge v-if="activeFilterCount > 0" tone="primary">
              {{ activeFilterCount.toLocaleString('fa-IR') }}
            </AppStatusBadge>
          </AppButton>
          <AppActionOverflow
            class="history-filter-actions"
            :actions="overflowActions"
            more-label="اقدام‌های دیگر تاریخچه"
            @select="(id) => emit('overflow', id)"
          />
        </div>

        <div v-if="activeFilterSummary" class="history-filter-summary">
          <p class="history-filter-summary-text">{{ activeFilterSummary }}</p>
          <div class="history-filter-summary-chips">
            <button
              v-for="chip in activeFilterChips"
              :key="chip.key"
              type="button"
              class="history-filter-chip"
              :aria-label="`حذف فیلتر ${chip.label}`"
              @click.stop="clearFilter(chip)"
            >
              <span class="history-filter-chip__label">{{ chip.label }}</span>
              <span class="history-filter-chip__icon" aria-hidden="true">×</span>
            </button>
          </div>
        </div>

        <p v-if="error" class="error-text history-error-text">{{ error }}</p>
      </div>

      <div v-if="loading && trades.length === 0" class="history-loading-skeleton">
        <AppSkeleton variant="rect" height="72px" />
        <AppSkeleton variant="rect" height="72px" />
        <AppSkeleton variant="rect" height="72px" />
      </div>
      <AppEmptyState
        v-else-if="!hasLoadedOnce"
        title="تاریخچه هنوز بارگذاری نشده است"
        message="بازه دلخواه را انتخاب کنید و فیلترها را اعمال کنید."
        role="status"
      />
      <AppEmptyState
        v-else-if="trades.length === 0"
        title="نتیجه‌ای پیدا نشد"
        :message="emptyText"
        role="status"
      />
      <AppInsetGroup v-else class="history-list-group">
        <div class="history-list">
          <div v-for="trade in trades" :key="trade.id" class="mini-trade-card">
            <div class="trade-row">
              <span class="trade-date">{{ trade.created_at }}</span>
              <span class="trade-number">#{{ trade.trade_number }}</span>
              <span class="trade-badge" :class="tradeBadgeVariant(trade)">
                {{ tradeBadgeLabel(trade) }}
              </span>
            </div>
            <div class="trade-details">
              <span class="trade-amount">{{ formatTradeQuantity(trade.quantity) }} عدد</span>
              <span class="trade-commodity">{{ trade.commodity_name }}</span>
              <span class="trade-settlement" :class="`trade-settlement--${settlementChipVariant(trade)}`">
                {{ tradeSettlementText(trade) }}
              </span>
              <span class="trade-price">{{ formatTradePrice(trade.price) }} تومان</span>
            </div>
            <div v-if="!shouldHideCustomerTradeRelationshipDetails" class="trade-counterparty">
              <span class="label">طرف معامله:</span>
              <button
                v-if="tradeCounterpartyProfileId(trade)"
                v-ripple
                type="button"
                class="value profile-link-btn"
                @click.stop="openCounterpartyProfile(trade)"
              >
                {{ tradeCounterpartyLabel(trade) }}
              </button>
              <span v-else class="value">{{ tradeCounterpartyLabel(trade) }}</span>
            </div>
            <div
              v-if="trade.trade_path_summary && !shouldHideCustomerTradeRelationshipDetails"
              class="trade-counterparty"
            >
              <span class="label">مسیر:</span>
              <span class="value">{{ trade.trade_path_summary }}</span>
            </div>
            <div
              v-if="showTradeCustomerContext(trade) && !shouldHideCustomerTradeRelationshipDetails"
              class="trade-counterparty"
            >
              <span class="label">رابطه:</span>
              <span class="value trade-customer-context-value">
                <CustomerNameWithBadge
                  v-if="tradeCustomerContextManagementName(trade)"
                  :name="tradeCustomerContextManagementName(trade)!"
                  compact
                />
                <template v-else>
                  <span class="customer-context-badge">مشتری</span>
                  <span v-if="tradeCustomerContextOwnerAccountName(trade)">
                    سرگروه {{ tradeCustomerContextOwnerAccountName(trade) }}
                  </span>
                </template>
                <span v-if="tradeCustomerContextTier(trade)">
                  {{ customerTierText(tradeCustomerContextTier(trade)) }}
                </span>
              </span>
            </div>
          </div>
          <div v-if="paginationError" class="history-pagination-error" role="alert">
            <span>{{ paginationError }}</span>
            <AppButton type="button" size="sm" variant="secondary" @click.stop="emit('retry-load-more')">
              تلاش دوباره
            </AppButton>
          </div>
          <div v-else-if="hasMore || loadingMore" class="history-load-more-row">
            <AppButton
              type="button"
              size="sm"
              variant="secondary"
              :disabled="loadingMore"
              @click.stop="emit('load-more')"
            >
              {{ loadingMore ? 'در حال دریافت...' : 'نمایش معاملات بیشتر' }}
            </AppButton>
          </div>
        </div>
      </AppInsetGroup>
    </div>

    <AppBottomSheet
      :open="filterSheetOpen"
      title="فیلتر تاریخچه معاملات"
      close-label="بستن"
      panel-class="history-filter-sheet"
      body-class="history-filter-sheet__body"
      @close="filterSheetOpen = false"
    >
      <div class="history-filter-grid">
        <AppFormField label="از تاریخ" class="history-filter-field">
          <JalaliDatePicker
            v-model="fromDate"
            value-type="gregorian"
            arrow-key-navigation
            placeholder="انتخاب تاریخ شروع"
            trigger-test-id="history-from-date"
            @change="handleDateInput"
          />
        </AppFormField>
        <AppFormField label="تا تاریخ" class="history-filter-field">
          <JalaliDatePicker
            v-model="toDate"
            value-type="gregorian"
            arrow-key-navigation
            placeholder="انتخاب تاریخ پایان"
            trigger-test-id="history-to-date"
            @change="handleDateInput"
          />
        </AppFormField>
        <AppFormField label="کالا" class="history-filter-field history-filter-field-wide">
          <AppSelect
            v-model="commodityQuery"
            class="history-commodity-select"
            :disabled="commodityOptionsLoading"
            :options="commodityOptions"
            @focus="emit('load-commodity-options')"
          />
        </AppFormField>
        <AppFormField label="جهت معامله" class="history-filter-field">
          <AppSelect v-model="tradeType" :options="tradeTypeOptions" />
        </AppFormField>
        <AppFormField label="نوع تسویه" class="history-filter-field">
          <AppSelect v-model="settlementType" :options="settlementTypeOptions" />
        </AppFormField>
        <AppFormField
          v-if="showCounterpartyFilter"
          label="طرف دیگر معامله"
          class="history-filter-field history-filter-field-wide"
        >
          <AppSelect
            v-model="counterpartyValue"
            class="history-counterparty-select"
            :disabled="counterpartyOptionsLoading"
            :options="counterpartyOptions"
            @focus="emit('load-counterparty-options')"
          />
          <span v-if="counterpartyOptionsLoading" class="history-filter-hint">در حال دریافت لیست همکاران...</span>
          <span v-else-if="counterpartyError" class="history-filter-hint error">{{ counterpartyError }}</span>
        </AppFormField>
      </div>
      <template #actions>
        <AppButton type="button" variant="secondary" @click="resetAndCloseSheet">حذف فیلتر</AppButton>
        <AppButton type="button" variant="primary" @click="applyAndCloseSheet">اعمال فیلتر</AppButton>
      </template>
    </AppBottomSheet>
  </ProfileTradeHistory>
</template>

<style scoped>
.profile-section-card__body {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  min-width: 0;
}

.history-toolbar {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  min-width: 0;
}

.history-toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.history-filter-actions {
  flex: 0 0 auto;
}

.history-filter-summary {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  min-width: 0;
}

.history-filter-summary-text {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
}

.history-filter-summary-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.history-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  min-height: 2.75rem;
  padding: 0.25rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-medium-size, 12px);
  cursor: pointer;
}

.history-filter-chip__icon {
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.95rem;
  line-height: 1;
}

.history-loading-skeleton {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin-top: 0.65rem;
}

.history-error-text {
  margin: 0;
}

.history-list-group {
  margin-top: 0.75rem;
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  padding: 0.6rem;
}

.mini-trade-card {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  padding: 0.85rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface);
  transition: background 0.18s ease;
}

.mini-trade-card:active {
  transform: none;
}

.trade-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  min-width: 0;
}

.trade-date {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
}

.trade-number {
  padding: 0.1rem 0.4rem;
  border-radius: var(--md-sys-shape-corner-small);
  background: var(--md-sys-color-surface-container-highest);
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  font-weight: 700;
}

.trade-badge {
  padding: 0.2rem 0.6rem;
  border-radius: var(--md-sys-shape-corner-full);
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  font-weight: 800;
}

.trade-badge.buy {
  background: var(--md-ext-trade-buy-bg);
  color: var(--md-ext-trade-buy-text);
}

.trade-badge.sell {
  background: var(--md-ext-trade-sell-bg);
  color: var(--md-ext-trade-sell-text);
}

.trade-details {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.5rem;
  min-width: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-medium-size, 14px);
}

.trade-amount {
  color: var(--md-sys-color-on-surface);
  font-weight: 700;
}

.trade-commodity {
  font-weight: 600;
}

.trade-settlement {
  padding: 0.1rem 0.5rem;
  border-radius: var(--md-sys-shape-corner-small);
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  font-weight: 800;
}

.trade-settlement--cash {
  background: var(--md-ext-settlement-cash-bg);
  color: var(--md-ext-settlement-cash-text);
}

.trade-settlement--tomorrow {
  background: var(--md-ext-settlement-tomorrow-bg);
  color: var(--md-ext-settlement-tomorrow-text);
}

.trade-settlement--day_after_tomorrow {
  background: var(--md-ext-settlement-day-after-tomorrow-bg);
  color: var(--md-ext-settlement-day-after-tomorrow-text);
}

.trade-price {
  margin-inline-start: auto;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-title-small-size, 13.5px);
  font-weight: 800;
}

.trade-counterparty {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem;
  padding-top: 0.45rem;
  border-top: 1px solid var(--md-sys-color-outline-variant);
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
}

.trade-counterparty .label {
  color: var(--md-sys-color-on-surface-variant);
}

.trade-counterparty .value {
  color: var(--md-sys-color-on-surface);
  font-weight: 700;
}

.trade-customer-context-value {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem;
}

.customer-context-badge {
  padding: 0.1rem 0.45rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  font-weight: 800;
}

.profile-link-btn {
  min-height: var(--ds-touch-target, 48px);
  display: inline-flex;
  align-items: center;
  appearance: none;
  border: 0;
  padding: 0 0.25rem;
  background: none;
  color: var(--md-sys-color-primary);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-large-size, 14px);
  font-weight: 800;
  cursor: pointer;
  border-radius: var(--md-sys-shape-corner-small);
}

.profile-link-btn:hover,
.profile-link-btn:focus-visible {
  text-decoration: underline;
}

.history-pagination-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  min-height: var(--ds-touch-target, 48px);
  padding: 0.65rem 0.75rem;
  border: 1px solid var(--md-sys-color-error);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
  font-weight: 700;
}

.history-load-more-row {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.6rem;
  min-height: var(--ds-touch-target, 48px);
}

.history-filter-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.65rem;
}

.history-filter-field {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  min-width: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
}

.history-filter-hint {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  font-weight: 700;
}

.history-filter-hint.error {
  color: var(--md-sys-color-error);
}

@media (min-width: 540px) {
  .history-filter-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .history-filter-field-wide {
    grid-column: 1 / -1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .mini-trade-card {
    transition: none;
  }
}
</style>

<style>
.history-filter-sheet__body {
  min-height: 22rem;
  padding-bottom: 1.5rem;
}
</style>
