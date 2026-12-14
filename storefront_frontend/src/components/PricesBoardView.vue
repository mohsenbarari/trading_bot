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
  (event: 'select', item: PriceBoardItem, side: OrderSide): void
}>()

const isTradingOpen = computed(() => Boolean(props.prices?.is_trading_open))

const restrictionLabel = computed(() => {
  const raw = props.customer?.trading_restricted_until
  if (!raw) return null
  const until = new Date(raw)
  if (Number.isNaN(until.getTime()) || until.getTime() <= Date.now()) return null
  return formatDateTime(raw)
})

const lastUpdated = computed(() => formatDateTime(props.prices?.generated_at ?? null))

const items = computed(() => props.prices?.items ?? [])

function priceFor(item: PriceBoardItem, side: OrderSide): number | null {
  return side === 'buy' ? item.buy_price_toman : item.sell_price_toman
}

function hasSidePrice(item: PriceBoardItem, side: OrderSide): boolean {
  return side === 'buy' ? item.buy_available : item.sell_available
}

function isAvailable(item: PriceBoardItem, side: OrderSide): boolean {
  if (!isTradingOpen.value || Boolean(restrictionLabel.value)) return false
  return hasSidePrice(item, side)
}

function select(item: PriceBoardItem, side: OrderSide): void {
  if (!isAvailable(item, side)) return
  emit('select', item, side)
}
</script>

<template>
  <section dir="rtl" lang="fa">
    <div class="sf-card">
      <div class="sf-card-head">
        <div>
          <div class="sf-commodity-name">
            <TrendingUp :size="18" style="vertical-align: -3px" />
            تابلوی قیمت
          </div>
          <div class="sf-muted" style="font-size: 0.8rem">
            آخرین به‌روزرسانی: {{ lastUpdated }}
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

        <div class="sf-price-row">
          <button
            type="button"
            class="sf-btn sf-btn--buy"
            :disabled="!isAvailable(item, 'buy')"
            :aria-label="`خرید از بنکدار ${item.display_name}`"
            @click="select(item, 'buy')"
          >
            <span class="sf-btn__label">خرید از بنکدار</span>
            <span class="sf-btn__value tabular-nums sf-price">
              {{ hasSidePrice(item, 'buy') ? formatToman(priceFor(item, 'buy')) : 'قیمت لحظه‌ای در دسترس نیست' }}
            </span>
          </button>
          <button
            type="button"
            class="sf-btn sf-btn--sell"
            :disabled="!isAvailable(item, 'sell')"
            :aria-label="`فروش به بنکدار ${item.display_name}`"
            @click="select(item, 'sell')"
          >
            <span class="sf-btn__label">فروش به بنکدار</span>
            <span class="sf-btn__value tabular-nums sf-price">
              {{ hasSidePrice(item, 'sell') ? formatToman(priceFor(item, 'sell')) : 'قیمت لحظه‌ای در دسترس نیست' }}
            </span>
          </button>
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
