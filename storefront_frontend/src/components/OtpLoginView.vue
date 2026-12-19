<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ArrowRight, MessageSquareLock, ShieldCheck } from 'lucide-vue-next'
import BrandMark from './BrandMark.vue'
import { normalizeAsciiDigits, normalizeIranMobileInput, toPersianDigits } from '../utils/format'
import {
  requestOtp,
  verifyOtp,
  StorefrontApiError,
  type AuthTokenResponse,
  type StorefrontPublicInfo,
} from '../services/storefrontApi'

const props = defineProps<{ storefront: StorefrontPublicInfo }>()
const emit = defineEmits<{ (event: 'authenticated', payload: AuthTokenResponse): void }>()

const step = ref<'mobile' | 'code'>('mobile')
const mobileInput = ref('')
const codeInput = ref('')
const busy = ref(false)
const errorMessage = ref('')
const cooldownSeconds = ref(0)
const expiresInSeconds = ref(0)
let cooldownTimer: ReturnType<typeof setInterval> | null = null

const normalizedMobile = computed(() => normalizeIranMobileInput(mobileInput.value))

const mobileValid = computed(() => /^09\d{9}$/.test(normalizedMobile.value))
const normalizedCode = computed(() =>
  normalizeAsciiDigits(codeInput.value).replace(/[^\d]/g, ''),
)
const codeValid = computed(() => /^\d{6}$/.test(normalizedCode.value))
const canResend = computed(() => cooldownSeconds.value <= 0)

const phoneHref = computed(() => {
  const raw = props.storefront.contact_phone ?? ''
  const digits = normalizeAsciiDigits(raw).replace(/[^\d+]/g, '')
  return digits.length >= 4 ? `tel:${digits}` : null
})

function stopCooldown(): void {
  if (cooldownTimer !== null) {
    clearInterval(cooldownTimer)
    cooldownTimer = null
  }
}

function startCooldown(seconds: number): void {
  stopCooldown()
  cooldownSeconds.value = Math.max(0, Math.floor(seconds))
  if (cooldownSeconds.value === 0) return
  cooldownTimer = setInterval(() => {
    cooldownSeconds.value = Math.max(0, cooldownSeconds.value - 1)
    if (cooldownSeconds.value === 0) stopCooldown()
  }, 1000)
}

function describeError(error: unknown): string {
  if (error instanceof StorefrontApiError) return error.detail
  return 'ارتباط با سرور برقرار نشد؛ لطفاً دوباره تلاش کنید.'
}

async function sendCode(): Promise<void> {
  errorMessage.value = ''
  if (!mobileValid.value) {
    errorMessage.value = 'شمارهٔ موبایل را به شکل ۰۹۱۲۳۴۵۶۷۸۹ وارد کنید.'
    return
  }
  busy.value = true
  try {
    const result = await requestOtp(normalizedMobile.value)
    expiresInSeconds.value = result.expires_in_seconds
    startCooldown(result.cooldown_seconds)
    step.value = 'code'
  } catch (error) {
    errorMessage.value = describeError(error)
  } finally {
    busy.value = false
  }
}

async function resendCode(): Promise<void> {
  if (!canResend.value || busy.value) return
  await sendCode()
}

async function confirmCode(): Promise<void> {
  errorMessage.value = ''
  if (!codeValid.value) {
    errorMessage.value = 'کد ۶ رقمی پیامک‌شده را وارد کنید.'
    return
  }
  busy.value = true
  try {
    const tokens = await verifyOtp(normalizedMobile.value, normalizedCode.value)
    emit('authenticated', tokens)
  } catch (error) {
    errorMessage.value = describeError(error)
  } finally {
    busy.value = false
  }
}

function editMobile(): void {
  step.value = 'mobile'
  codeInput.value = ''
  errorMessage.value = ''
  stopCooldown()
  cooldownSeconds.value = 0
}

onBeforeUnmount(stopCooldown)
</script>

<template>
  <section class="sf-card" dir="rtl" lang="fa">
    <div
      style="display: flex; flex-direction: column; align-items: center; text-align: center; gap: 8px"
    >
      <BrandMark
        :brand-name="storefront.brand_name"
        :logo-url="storefront.icon_192_url || storefront.logo_url"
        size="lg"
      />
      <h1 style="margin: 0; font-size: 1.2rem">{{ storefront.brand_name }}</h1>
      <p v-if="storefront.welcome_note" class="sf-muted" style="margin: 0; font-size: 0.88rem">
        {{ storefront.welcome_note }}
      </p>
    </div>

    <div
      v-if="errorMessage"
      class="sf-banner sf-banner--error"
      role="alert"
      style="margin-top: 16px"
    >
      {{ errorMessage }}
    </div>

    <form v-if="step === 'mobile'" @submit.prevent="sendCode">
      <div class="sf-field">
        <label class="sf-field__label" for="sf-mobile-input">شمارهٔ موبایل</label>
        <input
          id="sf-mobile-input"
          v-model="mobileInput"
          class="sf-input tabular-nums"
          type="tel"
          inputmode="numeric"
          autocomplete="tel"
          dir="ltr"
          maxlength="16"
          placeholder="۰۹۱۲۳۴۵۶۷۸۹"
          :aria-invalid="mobileInput.length > 0 && !mobileValid"
        />
      </div>
      <button
        type="submit"
        class="sf-btn sf-btn--primary sf-btn--block"
        style="margin-top: 16px"
        :disabled="busy"
      >
        <MessageSquareLock :size="18" />
        {{ busy ? 'در حال ارسال کد…' : 'ارسال کد ورود' }}
      </button>
    </form>

    <form v-else @submit.prevent="confirmCode">
      <p class="sf-muted" style="font-size: 0.86rem; margin-top: 14px">
        کد ۶ رقمی ارسال‌شده به
        <span class="tabular-nums" dir="ltr">{{ normalizedMobile }}</span>
        را وارد کنید.
      </p>
      <div class="sf-field">
        <label class="sf-field__label" for="sf-otp-input">کد تأیید</label>
        <input
          id="sf-otp-input"
          v-model="codeInput"
          class="sf-input tabular-nums"
          type="text"
          inputmode="numeric"
          autocomplete="one-time-code"
          dir="ltr"
          maxlength="8"
          placeholder="······"
          :aria-invalid="codeInput.length > 0 && !codeValid"
        />
      </div>
      <button
        type="submit"
        class="sf-btn sf-btn--primary sf-btn--block"
        style="margin-top: 16px"
        :disabled="busy"
      >
        <ShieldCheck :size="18" />
        {{ busy ? 'در حال بررسی…' : 'تأیید و ورود' }}
      </button>
      <div class="sf-composer__row" style="margin-top: 12px; justify-content: space-between">
        <button
          type="button"
          class="sf-btn sf-btn--ghost"
          :disabled="!canResend || busy"
          @click="resendCode"
        >
          {{
            canResend
              ? 'ارسال دوبارهٔ کد'
              : `ارسال دوباره تا ${toPersianDigits(String(cooldownSeconds))} ثانیه`
          }}
        </button>
        <button type="button" class="sf-btn sf-btn--ghost" :disabled="busy" @click="editMobile">
          <ArrowRight :size="16" />
          ویرایش شماره
        </button>
      </div>
      <p v-if="expiresInSeconds > 0" class="sf-muted" style="font-size: 0.74rem; margin-top: 6px">
        اعتبار کد تا حدود {{ toPersianDigits(String(expiresInSeconds)) }} ثانیه دیگر است.
      </p>
    </form>

    <footer
      v-if="storefront.contact_phone || storefront.contact_address"
      style="margin-top: 22px; border-top: 1px dashed var(--sf-border); padding-top: 12px; font-size: 0.8rem"
    >
      <p v-if="phoneHref" class="sf-muted" style="margin: 0">
        تلفن مجموعه:
        <a :href="phoneHref" dir="ltr">{{ storefront.contact_phone }}</a>
      </p>
      <p v-if="storefront.contact_address" class="sf-muted" style="margin: 4px 0 0">
        {{ storefront.contact_address }}
      </p>
    </footer>
  </section>
</template>
