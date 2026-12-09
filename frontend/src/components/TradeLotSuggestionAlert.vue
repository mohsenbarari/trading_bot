<script setup lang="ts">
import { Loader2 } from 'lucide-vue-next'
import { computed, onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps<{
  show: boolean
  title: string
  introText: string
  offerType: 'buy' | 'sell' | ''
  offerTypeLabel: string
  settlementTypeLabel?: string
  commodityName: string
  price: number
  remainingQuantity: number
  lotSummary: string
  availableLots: number[]
  busy?: boolean
  busyAmount?: number | null
  autoCloseSeconds?: number
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'select-lot', amount: number): void
}>()

const countdown = ref(0)
const pendingAmount = ref<number | null>(null)
let closeTimeout: ReturnType<typeof setTimeout> | null = null
let countdownInterval: ReturnType<typeof setInterval> | null = null
let pendingTimeout: ReturnType<typeof setTimeout> | null = null

const autoCloseSeconds = computed(() => Math.max(1, props.autoCloseSeconds ?? 15))
const offerTypeClass = computed(() => props.offerType || 'sell')

function clearTimers() {
  if (closeTimeout) {
    clearTimeout(closeTimeout)
    closeTimeout = null
  }
  if (countdownInterval) {
    clearInterval(countdownInterval)
    countdownInterval = null
  }
  if (pendingTimeout) {
    clearTimeout(pendingTimeout)
    pendingTimeout = null
  }
}

function clearPending() {
  if (pendingTimeout) {
    clearTimeout(pendingTimeout)
    pendingTimeout = null
  }
  pendingAmount.value = null
}

function offerSideLabel(): string {
  return props.offerTypeLabel || (props.offerType === 'buy' ? 'خرید' : 'فروش')
}

function userActionLabel(): string {
  return props.offerType === 'buy' ? 'فروش' : 'خرید'
}

function lotButtonAriaLabel(amount: number): string {
  const action = userActionLabel()
  const side = offerSideLabel()
  if (pendingAmount.value === amount) {
    return `تأیید نهایی اقدام شما: ${action} ${amount.toLocaleString()} عدد ${props.commodityName} در برابر لفظ ${side} به قیمت ${props.price.toLocaleString()} تومان`
  }
  return `انتخاب مقدار ${amount.toLocaleString()} عدد برای اقدام شما: ${action} در برابر لفظ ${side} ${props.commodityName}`
}

function handleEscape(event: KeyboardEvent) {
  if (!props.show || event.key !== 'Escape') return
  event.preventDefault()
  emit('close')
}

function handleLotClick(amount: number) {
  if (props.busy) return
  if (pendingAmount.value === amount) {
    clearPending()
    emit('select-lot', amount)
    return
  }
  pendingAmount.value = amount
  pendingTimeout = setTimeout(() => {
    pendingAmount.value = null
    pendingTimeout = null
  }, 3000)
}

function startAutoClose() {
  clearTimers()
  if (!props.show || props.busy) return
  countdown.value = autoCloseSeconds.value
  countdownInterval = setInterval(() => {
    countdown.value = Math.max(0, countdown.value - 1)
  }, 1000)
  closeTimeout = setTimeout(() => {
    clearTimers()
    emit('close')
  }, autoCloseSeconds.value * 1000)
}

watch(
  () => [props.show, props.busy, props.offerType, props.settlementTypeLabel, props.commodityName, props.remainingQuantity, props.lotSummary, props.introText] as const,
  ([show, busy]) => {
    if (!show) {
      clearTimers()
      countdown.value = 0
      clearPending()
      return
    }
    if (busy) {
      if (closeTimeout) {
        clearTimeout(closeTimeout)
        closeTimeout = null
      }
      if (countdownInterval) {
        clearInterval(countdownInterval)
        countdownInterval = null
      }
      return
    }
    startAutoClose()
  },
  { immediate: true }
)

watch(
  () => [props.availableLots.join(','), props.remainingQuantity, props.lotSummary, props.show] as const,
  () => {
    if (!props.show) {
      clearPending()
      return
    }
    if (pendingAmount.value !== null && !props.availableLots.includes(pendingAmount.value)) {
      clearPending()
    }
  }
)

watch(
  () => props.show,
  (show) => {
    if (typeof document === 'undefined') return
    if (show) document.addEventListener('keydown', handleEscape)
    else document.removeEventListener('keydown', handleEscape)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (typeof document !== 'undefined') {
    document.removeEventListener('keydown', handleEscape)
  }
  clearTimers()
})
</script>

<template>
  <Teleport to="body">
    <transition name="trade-suggestion-fade">
      <div v-if="props.show" class="trade-suggestion-overlay" @click.self="() => {}">
        <div class="trade-suggestion-card" role="alertdialog" aria-modal="true" :aria-label="props.title">
          <div class="trade-suggestion-topbar" :class="offerTypeClass">
            <div class="trade-suggestion-topbar-copy">
              <span class="trade-suggestion-kicker">پیشنهاد معامله</span>
              <span class="trade-suggestion-autoclose">{{ props.busy ? 'در حال ارسال...' : `بستن خودکار تا ${countdown} ثانیه` }}</span>
            </div>
          </div>

          <div class="trade-suggestion-body">
            <p class="trade-suggestion-message">{{ props.introText }}</p>

            <div class="trade-offer-card" :class="offerTypeClass">
              <div class="trade-offer-header">
                <span class="trade-offer-badge" :class="offerTypeClass">{{ props.offerTypeLabel }}</span>
                <span class="trade-offer-live">همین الان</span>
              </div>

              <div class="trade-offer-main">
                <span class="trade-offer-commodity">{{ props.commodityName }}</span>
                <span class="trade-offer-quantity">{{ props.remainingQuantity.toLocaleString() }} عدد</span>
                <span class="trade-offer-settlement">{{ props.settlementTypeLabel || 'نقد حاضر ☀️' }}</span>
                <span class="trade-offer-price">{{ props.price.toLocaleString() }}</span>
              </div>

              <div class="trade-offer-lot-info">🔢 خُرد: {{ props.lotSummary }}</div>
            </div>

            <div class="trade-suggestion-recap" data-test="trade-suggestion-recap">
              <p>نوع لفظ: {{ offerSideLabel() }}</p>
              <p>باقی‌مانده: {{ props.remainingQuantity.toLocaleString() }} عدد</p>
              <p>قیمت هر عدد: {{ props.price.toLocaleString() }} تومان</p>
              <p v-if="pendingAmount !== null">اقدام شما: {{ userActionLabel() }} {{ pendingAmount.toLocaleString() }} عدد</p>
              <p v-if="pendingAmount !== null">مقدار انتخاب‌شده: {{ pendingAmount.toLocaleString() }} عدد</p>
              <p v-if="pendingAmount !== null">نتیجه مورد انتظار: ثبت {{ userActionLabel() }} {{ pendingAmount.toLocaleString() }} عدد در برابر این لفظ {{ offerSideLabel() }}</p>
              <p v-if="pendingAmount !== null">برای تأیید، همان مقدار را دوباره انتخاب کنید</p>
            </div>

            <div v-if="props.availableLots.length > 0" class="trade-suggestion-actions">
              <button
                v-for="amount in props.availableLots"
                :key="amount"
                type="button"
                class="trade-suggestion-lot-btn"
                data-test="trade-suggestion-lot-button"
                :data-state="pendingAmount === amount ? 'pending' : 'idle'"
                :aria-label="lotButtonAriaLabel(amount)"
                :class="[
                  offerTypeClass,
                  pendingAmount === amount ? 'pending' : '',
                  pendingAmount !== null && pendingAmount !== amount ? 'is-secondary' : '',
                  props.busy ? 'busy' : ''
                ]"
                :disabled="props.busy"
                @click="handleLotClick(amount)"
              >
                <Loader2 v-if="props.busy && props.busyAmount === amount" class="animate-spin" :size="14" />
                <span v-if="pendingAmount === amount">تایید {{ amount.toLocaleString() }} عدد؟</span>
                <span v-else>{{ amount.toLocaleString() }} عدد</span>
              </button>
            </div>

            <div class="trade-suggestion-footer">
              <button
                type="button"
                class="trade-suggestion-dismiss"
                data-test="trade-suggestion-dismiss"
                aria-label="رد کردن پیشنهاد معامله"
                @click="emit('close')"
              >
                رد کردن
              </button>
            </div>
          </div>
        </div>
      </div>
    </transition>
  </Teleport>
</template>

<style scoped>
.trade-suggestion-overlay {
  position: fixed;
  inset: 0;
  z-index: 9998;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 0;
  background: var(--md-sys-color-scrim);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
}

.trade-suggestion-card {
  display: flex;
  flex-direction: column;
  width: 100%;
  max-height: 90dvh;
  overflow-y: auto;
  border-radius: 28px 28px 0 0;
  background: var(--md-sys-color-surface-container-low);
  border: 1px solid var(--md-sys-color-outline-variant);
  border-block-end: 0;
  box-shadow: var(--md-sys-elevation-level3);
  animation: tradeSuggestionScaleIn 0.22s ease-out;
}

@media (min-width: 640px) {
  .trade-suggestion-overlay {
    align-items: center;
    padding: 1.25rem;
  }

  .trade-suggestion-card {
    width: min(100%, 25rem);
    border-radius: 28px;
    border-block-end: 1px solid var(--md-sys-color-outline-variant);
  }
}

.trade-suggestion-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.9rem;
  padding: 1rem 1rem 0.95rem;
}

.trade-suggestion-topbar.buy {
  background: var(--md-ext-trade-buy-solid);
  color: var(--md-ext-trade-buy-on-solid);
}

.trade-suggestion-topbar.sell {
  background: var(--md-ext-trade-sell-solid);
  color: var(--md-ext-trade-sell-on-solid);
}

.trade-suggestion-topbar-copy {
  display: flex;
  flex-direction: column;
  gap: 0.18rem;
}

.trade-suggestion-kicker {
  font-size: 1.05rem;
  font-weight: 800;
}

.trade-suggestion-autoclose {
  font-size: 0.78rem;
  opacity: 0.92;
}

.trade-suggestion-body {
  padding: 1rem;
  padding-bottom: calc(1rem + env(safe-area-inset-bottom, 0px));
}

.trade-suggestion-message {
  margin: 0;
  font-size: 0.93rem;
  line-height: 1.85;
  color: var(--md-sys-color-on-surface-variant);
}

.trade-offer-card {
  margin-top: 0.9rem;
  border-radius: var(--md-sys-shape-corner-large);
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container);
  padding: 0.95rem;
}

.trade-offer-card.buy {
  box-shadow: 0 1px 4px var(--md-ext-trade-buy-shadow);
}

.trade-offer-card.sell {
  box-shadow: 0 1px 4px var(--md-ext-trade-sell-shadow);
}

.trade-offer-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 0.72rem;
}

.trade-offer-badge {
  display: inline-flex;
  align-items: center;
  padding: 0.2rem 0.65rem;
  border-radius: var(--md-sys-shape-corner-small);
  border: 1px solid transparent;
  font-size: 0.76rem;
  font-weight: 800;
}

.trade-offer-badge.buy {
  background: var(--md-ext-trade-buy-bg);
  color: var(--md-ext-trade-buy-text);
  border-color: color-mix(in srgb, var(--md-ext-trade-buy-solid) 28%, transparent);
}

.trade-offer-badge.sell {
  background: var(--md-ext-trade-sell-bg);
  color: var(--md-ext-trade-sell-text);
  border-color: color-mix(in srgb, var(--md-ext-trade-sell-solid) 28%, transparent);
}

.trade-offer-live {
  font-size: 0.73rem;
  color: var(--md-sys-color-on-surface-variant);
}

.trade-offer-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem;
}

.trade-offer-commodity {
  font-weight: 800;
  color: var(--md-sys-color-on-surface);
  font-size: 0.95rem;
}

.trade-offer-quantity {
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.81rem;
  font-weight: 700;
  padding: 0.28rem 0.62rem;
  border-radius: var(--md-sys-shape-corner-small);
  font-variant-numeric: tabular-nums;
}

.trade-offer-settlement {
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.8rem;
  font-weight: 800;
  white-space: nowrap;
}

.trade-offer-price {
  color: var(--md-sys-color-primary);
  font-weight: 900;
  font-size: 0.94rem;
  font-variant-numeric: tabular-nums;
}

.trade-offer-lot-info {
  margin-top: 0.55rem;
  color: var(--md-sys-color-primary);
  font-weight: 700;
  font-size: 0.8rem;
}

.trade-suggestion-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.7rem;
  margin-top: 1rem;
}

.trade-suggestion-recap {
  display: grid;
  gap: 0.25rem;
  margin-top: 0.85rem;
  padding: 0.75rem 0.8rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container);
  border: 1px solid var(--md-sys-color-outline-variant);
}

.trade-suggestion-recap p {
  margin: 0;
  font-size: 0.82rem;
  line-height: 1.7;
  color: var(--md-sys-color-on-surface);
}

.trade-suggestion-lot-btn {
  padding: 10px 12px;
  color: var(--md-ext-trade-buy-on-solid);
  border: 1px solid transparent;
  border-radius: var(--md-sys-shape-corner-small);
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
  flex: 1 1 auto;
  min-width: 44px;
  min-height: 44px;
  max-width: 160px;
  text-align: center;
  transition: filter 0.18s ease, transform 0.18s ease;
  letter-spacing: 0.02em;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
}

@media (prefers-reduced-motion: no-preference) {
  .trade-suggestion-lot-btn:active,
  .trade-suggestion-dismiss:active {
    transform: scale(0.96);
  }
}

.trade-suggestion-lot-btn.buy {
  background: var(--md-ext-trade-buy-solid);
  color: var(--md-ext-trade-buy-on-solid);
  box-shadow: 0 2px 6px var(--md-ext-trade-buy-shadow);
}

.trade-suggestion-lot-btn.sell {
  background: var(--md-ext-trade-sell-solid);
  color: var(--md-ext-trade-sell-on-solid);
  box-shadow: 0 2px 6px var(--md-ext-trade-sell-shadow);
}

.trade-suggestion-lot-btn.pending {
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  box-shadow:
    0 0 0 2px var(--md-sys-color-primary-container),
    0 4px 12px color-mix(in srgb, var(--md-sys-color-primary) 28%, transparent);
  animation: pulse-soft 1s ease-in-out infinite;
}

.trade-suggestion-lot-btn.buy.is-secondary {
  background: var(--md-ext-trade-buy-bg);
  color: var(--md-ext-trade-buy-text);
  border-color: var(--md-ext-trade-buy-text);
}

.trade-suggestion-lot-btn.sell.is-secondary {
  background: var(--md-ext-trade-sell-bg);
  color: var(--md-ext-trade-sell-text);
  border-color: var(--md-ext-trade-sell-text);
}

.trade-suggestion-lot-btn:focus-visible {
  outline: 2px solid var(--ds-primary-800);
  outline-offset: 2px;
}

.trade-suggestion-lot-btn.busy {
  opacity: 0.6;
  cursor: wait;
}

.trade-suggestion-lot-btn:disabled {
  opacity: 0.75;
  cursor: wait;
}

.trade-suggestion-footer {
  margin-top: 1rem;
}

.trade-suggestion-dismiss {
  width: 100%;
  min-height: 44px;
  padding: 10px 12px;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-small);
  font-size: 13px;
  font-weight: 700;
  transition: filter 0.18s ease, transform 0.18s ease;
  letter-spacing: 0.02em;
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface-variant);
  cursor: pointer;
}

.trade-suggestion-dismiss:focus-visible {
  outline: 2px solid var(--ds-primary-800);
  outline-offset: 2px;
}

@media (prefers-reduced-motion: reduce) {
  .trade-suggestion-card {
    animation: none;
  }

  .trade-suggestion-lot-btn,
  .trade-suggestion-dismiss {
    transition: none;
  }

  .trade-suggestion-lot-btn.pending {
    animation: none;
  }
}

@keyframes tradeSuggestionScaleIn {
  from {
    transform: scale(0.92);
    opacity: 0;
  }
  to {
    transform: scale(1);
    opacity: 1;
  }
}

.trade-suggestion-fade-enter-active,
.trade-suggestion-fade-leave-active {
  transition: opacity 0.18s ease;
}

.trade-suggestion-fade-enter-from,
.trade-suggestion-fade-leave-to {
  opacity: 0;
}

@keyframes pulse-soft {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.85; }
}

@media (max-width: 480px) {
  .trade-offer-main {
    display: grid;
    grid-template-columns: 1fr auto;
    row-gap: 0.45rem;
  }

}
</style>
