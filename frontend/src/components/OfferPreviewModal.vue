<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { AppSettlementBadge, AppStatusBadge } from './ui'
import { useOverlayA11y } from './ui/useOverlayA11y'
import type { SettlementType } from '../utils/settlementType'

type ParsedOfferPreview = {
  trade_type: 'buy' | 'sell'
  settlement_type: SettlementType
  commodity_name: string | null
  quantity: number
  price: number
  is_wholesale: boolean
  lot_sizes: number[] | null
  notes: string | null
  commodity_inference?: CoinInferencePreview
}

type CoinInferenceShadowCandidate = {
  commodity_id: number
  commodity_code: string
  commodity_name: string
  center_project_price: number
  lower_project_price: number
  upper_project_price: number
  confidence: string
  distance_to_center_relative: number
}

type CoinInferencePreview = {
  mode: 'SHADOW_ONLY' | 'SELECTABLE'
  status: 'AUTO_SELECT' | 'CONFIRM' | 'ABSTAIN'
  decision_key: string | null
  snapshot_generated_at_utc: string | null
  snapshot_receipt: string | null
  reason: string | null
  candidates: CoinInferenceShadowCandidate[]
}

type OfferPriceWarning = {
  title: string
  detail: string
  message: string
  reference_label: string
  reference_price: number
  proposed_price: number
  difference_percent: number
}

const props = defineProps<{
  offer: ParsedOfferPreview
  submitting?: boolean
  error?: string
  warning?: OfferPriceWarning | null
}>()

const emit = defineEmits<{
  (e: 'confirm'): void
  (e: 'edit'): void
  (e: 'cancel'): void
}>()

const tradeLabel = computed(() => (props.offer.trade_type === 'buy' ? 'خرید' : 'فروش'))
const formattedPrice = computed(() => props.offer.price.toLocaleString())
const referencePrice = computed(() => props.warning?.reference_price?.toLocaleString() ?? '')
const proposedWarningPrice = computed(() => props.warning?.proposed_price?.toLocaleString() ?? '')
const lotSummary = computed(() => {
  if (props.offer.is_wholesale) return 'یکجا'
  if (!props.offer.lot_sizes?.length) return 'خُرد'
  return `خُرد ${props.offer.lot_sizes.join(' + ')}`
})
const shadowInference = computed(() => (
  props.offer.commodity_inference?.mode === 'SHADOW_ONLY'
    ? props.offer.commodity_inference
    : null
))
const shadowLeadCandidate = computed(() => shadowInference.value?.candidates[0] ?? null)
const shadowCandidateNames = computed(() => (
  shadowInference.value?.candidates.map((candidate) => candidate.commodity_name).join('، ') ?? ''
))
const confirmButtonText = computed(() => {
  if (props.submitting) return 'در حال ارسال...'
  return props.warning ? 'با وجود هشدار منتشر کن' : 'تایید و ارسال'
})
const expectedPublishResult = computed(() => (
  `انتشار لفظ ${tradeLabel.value} ${props.offer.quantity.toLocaleString()} عدد ${props.offer.commodity_name || 'کالا'} به قیمت ${formattedPrice.value} تومان`
))
const confirmClickLocked = ref(false)

watch(() => [props.submitting, props.error, props.warning], ([submitting, error, warning]) => {
  if (!submitting || error || warning) confirmClickLocked.value = false
})

function handleConfirmClick() {
  if (props.submitting || confirmClickLocked.value) return
  confirmClickLocked.value = true
  emit('confirm')
}

const dialogRef = ref<HTMLElement | null>(null)
const previewOpen = computed(() => true)
const { titleId } = useOverlayA11y({
  open: previewOpen,
  description: computed(() => undefined),
  containerRef: dialogRef,
  close: () => {
    if (props.submitting) return
    emit('cancel')
  },
  closeOnEscape: computed(() => !props.submitting),
})
</script>

<template>
  <div class="offer-preview-overlay" @click.self="emit('cancel')">
    <div
      ref="dialogRef"
      class="offer-preview-card"
      data-test="offer-preview-card"
      role="dialog"
      aria-modal="true"
      :aria-labelledby="titleId"
      tabindex="-1"
    >
      <div class="offer-preview-header">
        <div>
          <p class="offer-preview-kicker">{{ warning ? 'هشدار قبل از انتشار' : 'قبل از انتشار' }}</p>
          <h2 :id="titleId">{{ warning ? warning.title : 'پیش‌نمایش لفظ' }}</h2>
        </div>
        <button type="button" class="offer-preview-close" data-test="offer-preview-close" @click="emit('cancel')" aria-label="بستن پیش‌نمایش">×</button>
      </div>

      <div class="offer-preview-body">
        <div class="offer-preview-bubble">
          <div class="offer-preview-badges">
            <AppStatusBadge :tone="offer.trade_type === 'buy' ? 'success' : 'danger'">
              {{ tradeLabel }}
            </AppStatusBadge>
            <AppSettlementBadge :settlement-type="offer.settlement_type" />
            <AppStatusBadge tone="neutral">{{ lotSummary }}</AppStatusBadge>
          </div>
          <div class="offer-preview-line">
            {{ offer.commodity_name }} {{ offer.quantity }} عدد {{ formattedPrice }}
          </div>
          <div class="offer-preview-recap" data-test="offer-preview-recap">
            <p>نوع لفظ شما: {{ tradeLabel }}</p>
            <p>مقدار: {{ offer.quantity.toLocaleString() }} عدد</p>
            <p>قیمت هر عدد: {{ formattedPrice }} تومان</p>
            <p>نتیجه مورد انتظار: {{ expectedPublishResult }}</p>
          </div>
          <div v-if="offer.notes" class="offer-preview-notes">
            توضیحات: {{ offer.notes }}
          </div>
        </div>

        <section v-if="shadowInference" class="offer-inference-shadow" data-test="offer-inference-shadow" aria-live="polite">
          <div class="offer-inference-shadow-heading">
            <strong>تشخیص آزمایشی کالا</strong>
            <span>در ثبت آفر اثری ندارد</span>
          </div>
          <p v-if="shadowInference.status === 'AUTO_SELECT' && shadowLeadCandidate" class="offer-inference-shadow-copy">
            مدل قیمت را نزدیک به «{{ shadowLeadCandidate.commodity_name }}» می‌بیند؛ کالای این آفر همچنان «{{ offer.commodity_name }}» است.
          </p>
          <p v-else-if="shadowInference.status === 'CONFIRM'" class="offer-inference-shadow-copy">
            مدل بین چند کالا به نتیجهٔ یکتا نرسیده است؛ هیچ کالایی خودکار انتخاب نمی‌شود.
          </p>
          <p v-else class="offer-inference-shadow-copy">
            مدل برای این قیمت نتیجهٔ قابل اتکا ندارد؛ کالای آفر بدون تغییر می‌ماند.
          </p>
          <p v-if="shadowCandidateNames" class="offer-inference-shadow-candidates">
            گزینه‌های مدل: {{ shadowCandidateNames }}
          </p>
        </section>

        <div v-if="warning" class="offer-preview-warning" data-test="offer-preview-warning">
          <div class="offer-preview-warning-title">{{ warning.detail }}</div>
          <div class="offer-preview-warning-meta">
            <span>{{ warning.reference_label }}: <strong>{{ referencePrice }}</strong></span>
            <span>قیمت شما: <strong>{{ proposedWarningPrice }}</strong></span>
            <span>اختلاف: <strong>{{ warning.difference_percent }}%</strong></span>
          </div>
          <p class="offer-preview-warning-hint">در صورت تایید دوباره، لفظ منتشر می‌شود اما در نرخ منصفانه لحاظ نخواهد شد.</p>
        </div>

        <div v-if="error" class="offer-preview-error" data-test="offer-preview-error">{{ error }}</div>
      </div>

      <div class="offer-preview-actions">
        <button type="button" class="offer-preview-cancel" :disabled="submitting" @click="emit('cancel')">
          انصراف
        </button>
        <button type="button" class="offer-preview-edit" :disabled="submitting" @click="emit('edit')">
          ویرایش
        </button>
        <button type="button" class="offer-preview-confirm" data-test="offer-preview-confirm" :disabled="submitting || confirmClickLocked" @click="handleConfirmClick">
          {{ confirmButtonText }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.offer-preview-overlay {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 0;
  background: var(--md-sys-color-scrim);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
}

.offer-preview-card {
  display: flex;
  flex-direction: column;
  width: 100%;
  max-height: 90dvh;
  overflow-y: auto;
  padding-bottom: env(safe-area-inset-bottom, 0px);
  border-radius: 28px 28px 0 0;
  background: var(--md-sys-color-surface-container-low);
  border: 1px solid var(--md-sys-color-outline-variant);
  border-block-end: 0;
  box-shadow: var(--md-sys-elevation-level3);
}

.offer-preview-card:focus-visible {
  outline: 2px solid var(--ds-primary-800);
  outline-offset: 2px;
}

@media (min-width: 640px) {
  .offer-preview-overlay {
    align-items: center;
    padding: 1rem;
  }

  .offer-preview-card {
    width: min(100%, 30rem);
    max-height: 90dvh;
    padding-bottom: 0;
    border-radius: 28px;
    border-block-end: 1px solid var(--md-sys-color-outline-variant);
  }
}

.offer-preview-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 1rem;
  padding: 1.1rem 1.15rem 0.9rem;
}

.offer-preview-kicker {
  margin: 0 0 0.2rem;
  font-size: 0.78rem;
  font-weight: 700;
  color: var(--md-sys-color-primary);
}

.offer-preview-header h2 {
  margin: 0;
  font-size: 1.05rem;
  font-weight: 800;
  color: var(--md-sys-color-on-surface);
}

.offer-preview-close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 48px;
  min-height: 48px;
  border-radius: var(--md-sys-shape-corner-full);
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface-variant);
  font-size: 1.2rem;
  line-height: 1;
  cursor: pointer;
}

.offer-preview-close:hover {
  background: var(--md-sys-color-surface-container-high);
}

.offer-preview-close:focus-visible,
.offer-preview-actions button:focus-visible {
  outline: 2px solid var(--ds-primary-800);
  outline-offset: 2px;
}

.offer-preview-recap {
  display: grid;
  gap: 0.2rem;
  margin-top: 0.75rem;
}

.offer-preview-recap p {
  margin: 0;
  font-size: 0.86rem;
  line-height: 1.7;
  color: var(--md-sys-color-on-surface);
}

.offer-preview-body {
  padding: 0 1.15rem 1.15rem;
}

.offer-preview-bubble {
  padding: 1rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container);
  border: 1px solid var(--md-sys-color-outline-variant);
}

.offer-preview-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 0.45rem;
  margin-bottom: 0.7rem;
}

.offer-preview-line {
  font-size: 1rem;
  font-weight: 800;
  line-height: 1.9;
  color: var(--md-sys-color-on-surface);
}

.offer-preview-notes {
  margin-top: 0.65rem;
  font-size: 0.92rem;
  line-height: 1.75;
  color: var(--md-sys-color-on-surface-variant);
}

.offer-inference-shadow {
  margin-top: 0.9rem;
  padding: 0.9rem 1rem;
  border: 1px dashed color-mix(in srgb, var(--md-ext-color-info) 42%, transparent);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-ext-color-info-container);
  color: var(--md-ext-color-on-info-container);
}

.offer-inference-shadow-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem;
  font-size: 0.88rem;
  line-height: 1.6;
}

.offer-inference-shadow-heading strong {
  font-weight: 800;
}

.offer-inference-shadow-heading span {
  padding: 0.12rem 0.45rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: color-mix(in srgb, var(--md-ext-color-on-info-container) 10%, transparent);
  font-size: 0.73rem;
  font-weight: 700;
}

.offer-inference-shadow-copy,
.offer-inference-shadow-candidates {
  margin: 0.55rem 0 0;
  font-size: 0.86rem;
  line-height: 1.75;
}

.offer-inference-shadow-candidates {
  color: var(--md-ext-color-on-info-container);
  font-weight: 700;
}

.offer-preview-error {
  margin-top: 0.9rem;
  padding: 0.85rem 1rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-error-container);
  border: 1px solid color-mix(in srgb, var(--md-sys-color-error) 42%, transparent);
  color: var(--md-sys-color-on-error-container);
  font-size: 0.9rem;
  line-height: 1.7;
}

.offer-preview-warning {
  margin-top: 0.9rem;
  padding: 0.95rem 1rem;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-ext-color-warning-container);
  border: 1px solid color-mix(in srgb, var(--md-ext-color-warning) 42%, transparent);
  color: var(--md-ext-color-on-warning-container);
}

.offer-preview-warning-title {
  font-size: 0.93rem;
  font-weight: 700;
  line-height: 1.8;
}

.offer-preview-warning-meta {
  display: grid;
  gap: 0.35rem;
  margin-top: 0.65rem;
  font-size: 0.88rem;
  line-height: 1.7;
}

.offer-preview-warning-meta strong {
  color: var(--md-ext-color-on-warning-container);
}

.offer-preview-warning-hint {
  margin: 0.7rem 0 0;
  font-size: 0.85rem;
  line-height: 1.75;
}

.offer-preview-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.65rem;
  padding: 0 1.15rem 1.15rem;
}

.offer-preview-actions button {
  flex: 1 1 auto;
  min-width: 48px;
  min-height: 48px;
  border-radius: var(--md-sys-shape-corner-large);
  font-weight: 800;
  cursor: pointer;
  transition: filter 0.18s ease, transform 0.18s ease;
}

.offer-preview-cancel {
  background: var(--md-sys-color-surface-container);
  border: 1px solid var(--md-sys-color-outline-variant);
  color: var(--md-sys-color-on-surface-variant);
}

.offer-preview-edit {
  background: var(--md-sys-color-primary-container);
  border: 1px solid color-mix(in srgb, var(--md-sys-color-primary) 32%, transparent);
  color: var(--md-sys-color-on-primary-container);
}

.offer-preview-confirm {
  background: var(--md-sys-color-primary);
  border: 1px solid transparent;
  color: var(--md-sys-color-on-primary);
  box-shadow: var(--md-sys-elevation-level1);
}

.offer-preview-actions button:hover:not(:disabled) {
  filter: brightness(1.04);
}

.offer-preview-actions button:disabled {
  opacity: 0.65;
  cursor: not-allowed;
}

@media (prefers-reduced-motion: no-preference) {
  .offer-preview-actions button:active {
    transform: scale(0.98);
  }
}

@media (prefers-reduced-motion: reduce) {
  .offer-preview-overlay,
  .offer-preview-card,
  .offer-preview-close,
  .offer-preview-actions button {
    transition: none;
    animation: none;
  }

  .offer-preview-actions button:active {
    transform: none;
  }
}
</style>
