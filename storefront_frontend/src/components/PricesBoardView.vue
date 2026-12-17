<script setup lang="ts">
import { computed } from 'vue'
import { RefreshCw, ShieldAlert, TrendingUp } from 'lucide-vue-next'
import {
  formatDateTime,
  formatToman,
  formatQuantity,
} from '../utils/format'
import type {
  OrderSide,
  PriceBoardItem,
  PriceBoardResponse,
  PriceBoardSettlementRow,
  StorefrontCustomer,
} from '../services/storefrontApi'

const props = defineProps<{
  prices: PriceBoardResponse | null
  customer: StorefrontCustomer | null
  loading: boolean
  error: string
}>()

const emit = defineEmits<{
  (event: 'refresh'): void
  (event: 'select', item: PriceBoardItem, row: PriceBoardSettlementRow, side: OrderSide): void
}>()

const isTradingOpen = computed(
  () => Boolean(props.prices?.trading_status?.is_open ?? props.prices?.is_trading_open),
)
const closedReason = computed(() => {
  if (isTradingOpen.value) return ''
  return props.prices?.trading_status?.reason_label_fa ?? ''
})
const marketHeaderMessage = computed(() => {
  const raw = props.prices?.market_header_message
  if (typeof raw !== 'string') return ''
  const trimmed = raw.trim()
  return trimmed.length > 0 ? trimmed : ''
})

const restrictionLabel = computed(() => {
  const raw = props.customer?.trading_restricted_until
  if (!raw) return null
  const until = new Date(raw)
  if (Number.isNaN(until.getTime()) || until.getTime() <= Date.now()) return null
  return formatDateTime(raw)
})

const lastUpdated = computed(() => formatDateTime(props.prices?.generated_at ?? null))

const items = computed(() => props.prices?.items ?? [])

function boardRows(item: PriceBoardItem): PriceBoardSettlementRow[] {
  if (Array.isArray(item.rows) && item.rows.length > 0) return item.rows
  return [
    {
      settlement_type: 'cash',
      title: 'نقد',
      weekday: null,
      jalali_date: null,
      label: 'نقد',
      buy_price_toman: item.buy_price_toman,
      sell_price_toman: item.sell_price_toman,
      buy_available: item.buy_available,
      sell_available: item.sell_available,
      pricing_source: item.pricing_source,
    },
  ]
}

function isRowSideAvailable(row: PriceBoardSettlementRow, side: OrderSide): boolean {
  if (!isTradingOpen.value || Boolean(restrictionLabel.value)) return false
  return side === 'buy' ? row.buy_available : row.sell_available
}

function rowSidePrice(row: PriceBoardSettlementRow, side: OrderSide): number | null {
  return side === 'buy' ? row.buy_price_toman : row.sell_price_toman
}

function selectRow(
  item: PriceBoardItem,
  row: PriceBoardSettlementRow,
  side: OrderSide,
): void {
  if (!isRowSideAvailable(row, side)) return
  emit('select', item, row, side)
}
</script>

<template>
  <section dir="rtl" lang="fa">
    <div
      v-if="marketHeaderMessage"
      class="sf-market-header"
      data-testid="market-header-banner"
    >
      {{ marketHeaderMessage }}
    </div>

    <div class="sf-card">
      <div class="sf-card-head">
        <div>
          <div class="sf-commodity-name">
            <TrendingUp :size="18" style="vertical-align: -3px" />
            تابلوی قیمت
          </div>
          <div class="sf-muted" style="font-size: 0.8rem">
            آخرین به‌روزرسانی: {{ lastUpdated }}
            <span class="sf-refresh-cue"> · به‌روزرسانی هر ۱ دقیقه</span>
          </div>
        </div>
        <div style="display: flex; align-items: center; gap: 8px">
          <span class="sf-pill" :class="isTradingOpen ? 'sf-pill--open' : 'sf-pill--closed'">
            {{ isTradingOpen ? 'میز معاملات باز است' : 'معاملات موقتاً بسته است' }}
          </span>
          <button
            type="button"
            class="sf-icon-btn"
            :disabled="loading"
            aria-label="به‌روزرسانی تابلو"
            @click="emit('refresh')"
          >
            <RefreshCw :size="16" :class="{ 'sf-spin-icon': loading }" />
          </button>
        </div>
      </div>

      <div
        v-if="closedReason"
        class="sf-banner sf-banner--warning"
        role="status"
        data-testid="trading-closed-reason"
        style="margin-top: 14px"
      >
        {{ closedReason }}
      </div>

      <div
        v-if="restrictionLabel"
        class="sf-banner sf-banner--warning"
        role="status"
        style="margin-top: 14px"
      >
        <ShieldAlert :size="16" style="vertical-align: -3px" />
        حساب شما تا {{ restrictionLabel }} موقتاً محدود به معامله است.
      </div>

      <div v-if="error" class="sf-banner sf-banner--error" role="alert" style="margin-top: 14px">
        {{ error }}
      </div>
    </div>

    <div v-if="loading && items.length === 0" class="sf-loading">
      <span class="sf-spinner" aria-hidden="true"></span>
      در حال دریافت قیمت‌ها…
    </div>

    <div v-else-if="items.length === 0" class="sf-card" style="margin-top: 14px">
      <div class="sf-empty">در حال حاضر کالایی برای معامله در این مجموعه فعال نیست.</div>
    </div>

    <div v-else class="sf-list" style="margin-top: 14px">
      <article v-for="item in items" :key="item.commodity_id" class="sf-card">
        <div class="sf-card-head">
          <div>
            <div class="sf-commodity-name">{{ item.display_name }}</div>
            <div
              v-if="item.commodity_name && item.commodity_name !== item.display_name"
              class="sf-commodity-origin"
            >
              {{ item.commodity_name }}
            </div>
          </div>
          <span class="sf-pill sf-pill--closed">{{ item.pricing_source === 'manual' ? 'قیمت ثابت' : 'قیمت بازار' }}</span>
        </div>

        <div class="sf-bounds">
          <span v-if="item.min_quantity !== null">
            حداقل: {{ formatQuantity(item.min_quantity) }}
          </span>
          <span v-if="item.max_quantity !== null">
            حداکثر: {{ formatQuantity(item.max_quantity) }}
          </span>
        </div>

        <div class="sf-board-grid">
          <div class="sf-board-head">
            <span>تسویه</span>
            <span class="sf-board-head__buy">بخرید</span>
            <span class="sf-board-head__sell">بفروشید</span>
          </div>
          <div
            v-for="row in boardRows(item)"
            :key="row.settlement_type"
            class="sf-board-row"
            :data-settlement="row.settlement_type"
          >
            <div class="sf-board-settlement">
              <span class="sf-board-settlement__title">{{ row.title }}</span>
              <span
                v-if="row.weekday || row.jalali_date"
                class="sf-board-settlement__date"
              >
                {{ row.weekday }} {{ row.jalali_date }}
              </span>
            </div>
            <button
              type="button"
              class="sf-price-cell sf-price-cell--buy tabular-nums"
              :disabled="!isRowSideAvailable(row, 'buy')"
              :data-testid="`price-buy-${item.commodity_id}-${row.settlement_type}`"
              :aria-label="`خرید ${item.display_name} با تسویه ${row.title}`"
              @click="selectRow(item, row, 'buy')"
            >
              {{
                rowSidePrice(row, 'buy') !== null
                  ? formatToman(rowSidePrice(row, 'buy'))
                  : 'ناموجود'
              }}
            </button>
            <button
              type="button"
              class="sf-price-cell sf-price-cell--sell tabular-nums"
              :disabled="!isRowSideAvailable(row, 'sell')"
              :data-testid="`price-sell-${item.commodity_id}-${row.settlement_type}`"
              :aria-label="`فروش ${item.display_name} با تسویه ${row.title}`"
              @click="selectRow(item, row, 'sell')"
            >
              {{
                rowSidePrice(row, 'sell') !== null
                  ? formatToman(rowSidePrice(row, 'sell'))
                  : 'ناموجود'
              }}
            </button>
          </div>
        </div>

        <p
          v-if="!isTradingOpen"
          class="sf-muted"
          style="font-size: 0.76rem; margin: 8px 0 0"
        >
          معاملات این مجموعه در حال حاضر بسته است؛ پس از باز شدن میز معاملات می‌توانید سفارش ثبت کنید.
        </p>
      </article>
    </div>
  </section>
</template>
