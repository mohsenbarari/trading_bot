<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Copy, Download, LogOut, MapPin, Phone, ShieldCheck } from 'lucide-vue-next'
import { formatPercent, formatQuantity, normalizeAsciiDigits, toPersianDigits } from '../utils/format'
import { approvalModeDescription, approvalModeLabel } from '../utils/labels'
import type { StorefrontCustomer, StorefrontPublicInfo } from '../services/storefrontApi'

const props = withDefaults(
  defineProps<{
    storefront: StorefrontPublicInfo
    customer: StorefrontCustomer
    installAvailable?: boolean
    installDismissed?: boolean
  }>(),
  { installAvailable: false, installDismissed: false },
)

const emit = defineEmits<{
  (event: 'logout'): void
  (event: 'install'): void
  (event: 'dismiss-install'): void
}>()

const copied = ref(false)
const copyError = ref('')
let copyTimer: ReturnType<typeof setTimeout> | null = null

const phoneHref = computed(() => {
  const digits = normalizeAsciiDigits(props.storefront.contact_phone ?? '').replace(/[^\d+]/g, '')
  return digits.length >= 4 ? `tel:${digits}` : null
})

const isIosSafari = computed(() => {
  if (typeof navigator === 'undefined') return false
  const ua = navigator.userAgent
  const isIos = /iPad|iPhone|iPod/.test(ua)
  const isStandalone =
    typeof window !== 'undefined' &&
    (window.matchMedia?.('(display-mode: standalone)').matches ||
      (window.navigator as unknown as { standalone?: boolean }).standalone === true)
  return isIos && !isStandalone
})

const effectiveCommission = computed(
  () => props.customer.effective_commission_rate ?? props.customer.commission_rate,
)

async function copyPhone(): Promise<void> {
  const phone = props.storefront.contact_phone
  if (!phone) return
  copyError.value = ''
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(phone)
      copied.value = true
      if (copyTimer !== null) clearTimeout(copyTimer)
      copyTimer = setTimeout(() => {
        copied.value = false
        copyTimer = null
      }, 1800)
      return
    }
    copyError.value = 'کپی خودکار در این مرورگر پشتیبانی نمی‌شود.'
  } catch {
    copyError.value = 'کپی شمارهٔ تماس انجام نشد.'
  }
}

onBeforeUnmount(() => {
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>


<template>
  <section dir="rtl" lang="fa">
    <div class="sf-card">
      <div class="sf-commodity-name">{{ storefront.brand_name }}</div>
      <p v-if="storefront.welcome_note" class="sf-muted" style="margin: 6px 0 0; font-size: 0.88rem">
        {{ storefront.welcome_note }}
      </p>
      <div class="sf-bounds" style="margin-top: 12px; flex-direction: column; gap: 8px">
        <span v-if="phoneHref">
          <Phone :size="14" style="vertical-align: -2px" />
          <a :href="phoneHref" class="tabular-nums" dir="ltr">{{ storefront.contact_phone }}</a>
          <button
            type="button"
            class="sf-btn sf-btn--ghost"
            style="padding: 2px 10px; margin-inline-start: 8px; font-size: 0.76rem"
            @click="copyPhone"
          >
            <Copy :size="13" />
            {{ copied ? 'کپی شد' : 'کپی' }}
          </button>
        </span>
        <span v-if="storefront.contact_address">
          <MapPin :size="14" style="vertical-align: -2px" />
          {{ storefront.contact_address }}
        </span>
      </div>
      <p v-if="copyError" class="sf-muted" style="font-size: 0.76rem; margin: 6px 0 0">
        {{ copyError }}
      </p>

      <div class="sf-banner" style="margin-top: 14px">
        <strong>{{ approvalModeLabel(storefront.order_approval_mode) }}</strong>
        <p style="margin: 4px 0 0; font-size: 0.8rem">
          {{ approvalModeDescription(storefront.order_approval_mode) }}
          <template v-if="storefront.order_approval_mode !== 'auto_approve'">
            مهلت بررسی سفارش‌ها {{ toPersianDigits(String(storefront.order_timeout_seconds)) }} ثانیه است.
          </template>
        </p>
      </div>
    </div>

    <div class="sf-card">
      <div class="sf-commodity-name">حساب کاربری شما</div>
      <dl class="sf-order-meta">
        <div>
          <dt>نام</dt>
          <dd>{{ customer.full_name }}</dd>
        </div>
        <div>
          <dt>موبایل</dt>
          <dd class="tabular-nums" dir="ltr">{{ customer.mobile_number }}</dd>
        </div>
        <div>
          <dt>کمیسیون مؤثر</dt>
          <dd class="tabular-nums">{{ formatPercent(effectiveCommission) }}</dd>
        </div>
        <div>
          <dt>حداقل معامله</dt>
          <dd class="tabular-nums">{{ formatQuantity(customer.min_trade_quantity) }}</dd>
        </div>
        <div>
          <dt>حداکثر معامله</dt>
          <dd class="tabular-nums">{{ formatQuantity(customer.max_trade_quantity) }}</dd>
        </div>
        <div>
          <dt>سقف معاملات روزانه</dt>
          <dd class="tabular-nums">
            {{ customer.max_daily_trades === null ? 'نامحدود' : formatQuantity(customer.max_daily_trades) }}
          </dd>
        </div>
      </dl>
      <p class="sf-banner sf-banner--warning" style="margin-top: 14px; font-size: 0.8rem">
        <ShieldCheck :size="14" style="vertical-align: -2px" />
        در نسخه فعلی صرفاً تاریخچه معاملات نمایش داده می‌شود؛ مانده حساب ریالی/طلایی در فازهای بعدی اضافه خواهد شد.
      </p>
    </div>

    <div v-if="installAvailable && !installDismissed" class="sf-card">
      <div class="sf-commodity-name">نصب وب‌اپ روی دستگاه</div>
      <p class="sf-muted" style="font-size: 0.84rem; margin: 6px 0 12px">
        برای دسترسی سریع‌تر، وب‌اپ این مجموعه را روی صفحهٔ اصلی دستگاه نصب کنید.
      </p>
      <div style="display: flex; gap: 8px; flex-wrap: wrap">
        <button type="button" class="sf-btn sf-btn--primary" @click="emit('install')">
          <Download :size="16" />
          نصب وب‌اپ
        </button>
        <button type="button" class="sf-btn sf-btn--ghost" @click="emit('dismiss-install')">
          بعداً
        </button>
      </div>
    </div>

    <div v-else-if="isIosSafari" class="sf-card">
      <div class="sf-commodity-name">نصب روی آیفون / آیپد</div>
      <p class="sf-muted" style="font-size: 0.84rem; margin: 6px 0 0">
        در سافاری روی دکمهٔ اشتراک‌گذاری بزنید و گزینهٔ «Add to Home Screen» را انتخاب کنید.
      </p>
    </div>

    <div class="sf-card">
      <button type="button" class="sf-btn sf-btn--block" @click="emit('logout')">
        <LogOut :size="16" />
        خروج از حساب
      </button>
    </div>
  </section>
</template>
