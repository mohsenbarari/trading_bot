<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { AlertTriangle, CheckCircle2, Globe2, Loader2, XCircle } from 'lucide-vue-next'
import { AppFormField, AppInput, AppStatusBadge } from '../ui'
import {
  SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
  checkSubdomainAvailability,
} from '../../services/brokerStorefrontApi'

const props = withDefaults(
  defineProps<{
    modelValue: string
    baseDomain?: string
    locked?: boolean
    lockMessage?: string | null
    currentSubdomain?: string | null
    disabled?: boolean
  }>(),
  {
    baseDomain: 'talahub.net',
    locked: false,
    lockMessage: null,
    currentSubdomain: null,
    disabled: false,
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
  'availability-change': [
    state: {
      valid: boolean
      available: boolean
      checking: boolean
      normalized: string
      message: string | null
    },
  ]
}>()

const SUBDOMAIN_DEBOUNCE_MS = 300

const checking = ref(false)
const valid = ref(false)
const available = ref(false)
const normalized = ref('')
const message = ref<string | null>(null)

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let controller: AbortController | null = null
let requestId = 0

const cleanBaseDomain = computed(() => {
  const raw = (props.baseDomain || 'talahub.net').trim().toLowerCase()
  return raw.replace(/^https?:\/\//, '').replace(/\/.*$/, '')
})

const previewSlug = computed(() => {
  const raw = (props.modelValue || '').trim().toLowerCase()
  return raw || 'your-name'
})

const previewUrl = computed(() => `https://${previewSlug.value}.${cleanBaseDomain.value}`)

const lockNoticeText = computed(
  () => props.lockMessage || SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
)

const statusTone = computed<'neutral' | 'success' | 'danger' | 'warning'>(() => {
  if (props.locked) return 'warning'
  if (checking.value) return 'neutral'
  if (valid.value && available.value) return 'success'
  if (!valid.value || !available.value) return 'danger'
  return 'neutral'
})

const statusLabel = computed(() => {
  if (checking.value) return 'در حال بررسی...'
  if (valid.value && available.value) return 'قابل ثبت'
  return 'غیرقابل ثبت'
})

function emitAvailability() {
  emit('availability-change', {
    valid: valid.value,
    available: available.value,
    checking: checking.value,
    normalized: normalized.value,
    message: message.value,
  })
}

function clearTimer() {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
}

function abortInFlight() {
  if (controller) {
    controller.abort()
    controller = null
  }
}

function resetState() {
  checking.value = false
  valid.value = false
  available.value = false
  normalized.value = ''
  message.value = null
  emitAvailability()
}

function handleInput(event: Event) {
  const rawValue = (event.target as HTMLInputElement).value
  const lowered = rawValue.toLowerCase()
  if (lowered !== rawValue) {
    // Keep the visible input in sync when only the casing changed.
    ;(event.target as HTMLInputElement).value = lowered
  }
  emit('update:modelValue', lowered)
}

function evaluate() {
  clearTimer()
  abortInFlight()
  // Invalidate any already-resolved response so stale results can never
  // overwrite newer input, even before the next debounced request starts.
  requestId += 1
  const trimmed = (props.modelValue || '').trim().toLowerCase()

  if (props.locked || props.disabled) {
    checking.value = false
    return
  }

  if (!trimmed) {
    resetState()
    return
  }

  if (props.currentSubdomain && trimmed === props.currentSubdomain.trim().toLowerCase()) {
    checking.value = false
    valid.value = true
    available.value = true
    normalized.value = trimmed
    message.value = 'ساب‌دامنه فعلی شما'
    emitAvailability()
    return
  }

  checking.value = true
  message.value = null
  normalized.value = trimmed
  valid.value = false
  available.value = false
  emitAvailability()

  debounceTimer = setTimeout(() => {
    debounceTimer = null
    void runCheck(trimmed)
  }, SUBDOMAIN_DEBOUNCE_MS)
}

async function runCheck(slug: string) {
  const currentRequestId = ++requestId
  abortInFlight()
  const localController = new AbortController()
  controller = localController

  try {
    const result = await checkSubdomainAvailability(slug, localController.signal)
    if (currentRequestId !== requestId) return
    checking.value = false
    valid.value = Boolean(result.valid)
    available.value = Boolean(result.available)
    normalized.value = result.normalized || slug
    message.value = result.message
    emitAvailability()
  } catch (caught) {
    if (currentRequestId !== requestId) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    checking.value = false
    valid.value = false
    available.value = false
    message.value =
      caught instanceof Error && caught.message
        ? caught.message
        : 'بررسی ساب‌دامنه ممکن نشد.'
    emitAvailability()
  } finally {
    if (controller === localController) controller = null
  }
}

watch(
  () => [props.modelValue, props.locked, props.disabled, props.currentSubdomain] as const,
  () => evaluate(),
  { immediate: true },
)

onBeforeUnmount(() => {
  clearTimer()
  abortInFlight()
  requestId += 1
})
</script>


<template>
  <div class="broker-subdomain-field">
    <AppFormField
      v-slot="{ id, describedby, invalid }"
      label="ساب‌دامنه اختصاصی"
      hint="حروف کوچک لاتین، عدد و خط تیره؛ بین ۳ تا ۳۲ کاراکتر."
      :error="!locked && !checking && !valid && normalized ? 'ساب‌دامنه معتبر نیست.' : undefined"
    >
      <AppInput
        :id="id"
        :model-value="modelValue"
        :aria-describedby="describedby"
        :invalid="invalid"
        :disabled="locked || disabled"
        maxlength="32"
        dir="ltr"
        inputmode="text"
        autocomplete="off"
        autocapitalize="none"
        spellcheck="false"
        placeholder="my-gold-shop"
        data-testid="subdomain-input"
        @input="handleInput"
      />
    </AppFormField>

    <div class="broker-subdomain-field__preview" dir="ltr" data-testid="subdomain-preview">
      <Globe2 :size="16" aria-hidden="true" />
      <span>{{ previewUrl }}</span>
    </div>

    <p
      v-if="locked"
      class="broker-subdomain-field__lock"
      role="status"
      data-testid="subdomain-lock-notice"
    >
      <AlertTriangle :size="18" aria-hidden="true" />
      <span>{{ lockNoticeText }}</span>
    </p>

    <div v-else-if="checking || normalized" class="broker-subdomain-field__status" data-testid="subdomain-status">
      <AppStatusBadge :tone="statusTone">
        <Loader2 v-if="checking" :size="14" class="broker-subdomain-field__spin" aria-hidden="true" />
        <CheckCircle2 v-else-if="valid && available" :size="14" aria-hidden="true" />
        <XCircle v-else-if="normalized" :size="14" aria-hidden="true" />
        {{ statusLabel }}
      </AppStatusBadge>
      <span v-if="message" class="broker-subdomain-field__message">{{ message }}</span>
    </div>
  </div>
</template>

<style scoped>
.broker-subdomain-field {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
}

.broker-subdomain-field__preview {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  min-height: 48px;
  padding: 0.5rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
  overflow-wrap: anywhere;
}

.broker-subdomain-field__lock {
  display: flex;
  align-items: flex-start;
  gap: 0.5rem;
  margin: 0;
  padding: 0.75rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  font-size: var(--md-sys-typescale-body-medium-size);
  line-height: 1.7;
}

.broker-subdomain-field__status {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  min-height: 32px;
}

.broker-subdomain-field__message {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-subdomain-field__spin {
  animation: broker-subdomain-spin 1s linear infinite;
}

@keyframes broker-subdomain-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .broker-subdomain-field__spin {
    animation: none;
  }
}
</style>
