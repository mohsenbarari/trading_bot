<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckCircle2, ImagePlus, Trash2 } from 'lucide-vue-next'
import {
  AppButton,
  AppConfirmDialog,
  AppFormField,
  AppInput,
  AppSectionCard,
  AppSelect,
  AppSwitch,
  AppTextarea,
} from '../ui'
import BrokerSubdomainField from './BrokerSubdomainField.vue'
import {
  createBrokerStorefront,
  deleteStorefrontLogo,
  fetchAuthenticatedMediaBlobUrl,
  updateBrokerStorefront,
  uploadStorefrontLogo,
  type BrokerStorefront,
  type StorefrontOrderApprovalMode,
  type StorefrontUpdatePayload,
} from '../../services/brokerStorefrontApi'

const props = withDefaults(
  defineProps<{
    mode: 'create' | 'edit'
    baseDomain: string
    storefront?: BrokerStorefront | null
    logoUrl?: string | null
  }>(),
  {
    storefront: null,
    logoUrl: undefined,
  },
)

const emit = defineEmits<{
  saved: [storefront: BrokerStorefront]
}>()

const MAX_LOGO_BYTES = 5 * 1024 * 1024
const LOGO_TYPES = ['image/png', 'image/jpeg', 'image/webp']
const COLOR_PATTERN = /^#[0-9a-fA-F]{6}$/

const PRESET_COLORS = [
  { value: '#8C5A00', label: 'طلایی' },
  { value: '#1B5E20', label: 'سبز' },
  { value: '#0D47A1', label: 'آبی' },
  { value: '#6A1B9A', label: 'بنفش' },
  { value: '#B71C1C', label: 'قرمز' },
  { value: '#263238', label: 'ذغالی' },
] as const

const APPROVAL_OPTIONS = [
  { value: 'manual_approval', label: 'تأیید دستی بنکدار (پیشنهادی)' },
  { value: 'auto_approve', label: 'تأیید خودکار سفارش‌ها' },
]

const subdomain = ref(props.storefront?.subdomain ?? '')
const brandName = ref(props.storefront?.brand_name ?? '')
const primaryColor = ref(props.storefront?.primary_color || '#8C5A00')
const contactPhone = ref(props.storefront?.contact_phone ?? '')
const contactAddress = ref(props.storefront?.contact_address ?? '')
const welcomeNote = ref(props.storefront?.welcome_note ?? '')
const isTradingOpen = ref(props.storefront?.is_trading_open ?? true)
const orderApprovalMode = ref<StorefrontOrderApprovalMode>(
  props.storefront?.order_approval_mode ?? 'manual_approval',
)
const orderTimeoutSeconds = ref(String(props.storefront?.order_timeout_seconds ?? 60))

const availability = ref({
  valid: props.mode === 'edit',
  available: props.mode === 'edit',
  checking: false,
  normalized: props.storefront?.subdomain ?? '',
  message: null as string | null,
})

const saving = ref(false)
const saveError = ref<string | null>(null)
const saveNotice = ref<string | null>(null)

const logoPreviewUrl = ref<string | null>(null)
const pendingLogoPreviewUrl = ref<string | null>(null)
const logoBusy = ref(false)
const logoError = ref<string | null>(null)
const logoNotice = ref<string | null>(null)
const pendingLogoFile = ref<File | null>(null)
const pendingLogoName = ref('')
const confirmRemoveLogo = ref(false)
const logoFileInputRef = ref<HTMLInputElement | null>(null)
let logoController: AbortController | null = null

const effectiveLogoPreviewUrl = computed(
  () =>
    pendingLogoPreviewUrl.value ||
    (props.logoUrl !== undefined ? props.logoUrl : logoPreviewUrl.value),
)

const isEdit = computed(() => props.mode === 'edit')
const subdomainLocked = computed(() => isEdit.value && Boolean(props.storefront?.subdomain_locked))
const subdomainLockMessage = computed(() => props.storefront?.subdomain_lock_message ?? null)

const brandNameError = computed(() => {
  const length = brandName.value.trim().length
  if (!length) return 'نام تجاری الزامی است.'
  if (length < 2 || length > 80) return 'نام تجاری باید بین ۲ تا ۸۰ کاراکتر باشد.'
  return null
})

const colorError = computed(() =>
  COLOR_PATTERN.test(primaryColor.value.trim()) ? null : 'کد رنگ باید در قالب #RRGGBB باشد.',
)

const timeoutError = computed(() => {
  if (orderApprovalMode.value !== 'manual_approval') return null
  const value = Number(orderTimeoutSeconds.value)
  if (!Number.isInteger(value) || value < 15 || value > 600) {
    return 'مهلت تأیید سفارش باید عدد صحیح بین ۱۵ تا ۶۰۰ ثانیه باشد.'
  }
  return null
})

const subdomainChanged = computed(() => {
  const current = props.storefront?.subdomain?.trim().toLowerCase() ?? ''
  return subdomain.value.trim().toLowerCase() !== current
})

const subdomainReady = computed(() => {
  if (subdomainLocked.value) return true
  if (isEdit.value && !subdomainChanged.value) return true
  return availability.value.valid && availability.value.available && !availability.value.checking
})

const canSubmit = computed(
  () =>
    !saving.value &&
    !brandNameError.value &&
    subdomainReady.value &&
    (subdomainLocked.value || subdomain.value.trim().length > 0),
)


function syncFromStorefront(storefront: BrokerStorefront | null | undefined) {
  if (!storefront) return
  subdomain.value = storefront.subdomain
  brandName.value = storefront.brand_name
  primaryColor.value = storefront.primary_color || '#8C5A00'
  contactPhone.value = storefront.contact_phone ?? ''
  contactAddress.value = storefront.contact_address ?? ''
  welcomeNote.value = storefront.welcome_note ?? ''
  isTradingOpen.value = storefront.is_trading_open
  orderApprovalMode.value = storefront.order_approval_mode
  orderTimeoutSeconds.value = String(storefront.order_timeout_seconds)
}

watch(
  () => props.storefront,
  (storefront, prev) => {
    if (!storefront) return
    if (!prev || prev.id !== storefront.id) {
      syncFromStorefront(storefront)
      return
    }
    if (prev.is_trading_open !== storefront.is_trading_open) {
      isTradingOpen.value = storefront.is_trading_open
    }
    if (storefront.subdomain_locked && subdomain.value !== storefront.subdomain) {
      subdomain.value = storefront.subdomain
    }
  },
)

function handleColorInput(event: Event) {
  primaryColor.value = (event.target as HTMLInputElement).value
}

function applyPreset(value: string) {
  primaryColor.value = value
}

function handleSubdomainInput(value: string) {
  subdomain.value = value
}

function handleAvailabilityChange(state: {
  valid: boolean
  available: boolean
  checking: boolean
  normalized: string
  message: string | null
}) {
  availability.value = state
}

function revokeLogoPreview() {
  if (logoPreviewUrl.value) {
    URL.revokeObjectURL(logoPreviewUrl.value)
    logoPreviewUrl.value = null
  }
}

function revokePendingLogoPreview() {
  if (pendingLogoPreviewUrl.value) {
    URL.revokeObjectURL(pendingLogoPreviewUrl.value)
    pendingLogoPreviewUrl.value = null
  }
}

async function loadLogoPreview() {
  logoController?.abort()
  logoController = null
  revokeLogoPreview()
  if (props.logoUrl !== undefined) {
    revokeLogoPreview()
    return
  }
  const storefront = props.storefront
  if (!isEdit.value || !storefront?.has_logo) return
  const controller = new AbortController()
  logoController = controller
  try {
    const url = await fetchAuthenticatedMediaBlobUrl(
      `/api/broker-console/storefront/logo?v=${storefront.version_id}`,
      controller.signal,
    )
    if (controller.signal.aborted) {
      URL.revokeObjectURL(url)
      return
    }
    revokeLogoPreview()
    logoPreviewUrl.value = url
  } catch (caught) {
    if (controller.signal.aborted) return
    logoError.value =
      caught instanceof Error && caught.message ? caught.message : 'نمایش لوگو ممکن نشد.'
  }
}

watch(
  () => [
    isEdit.value,
    props.storefront?.id,
    props.storefront?.has_logo,
    props.storefront?.version_id,
  ],
  () => {
    logoError.value = null
    void loadLogoPreview()
  },
  { immediate: true },
)

function clearLogoInput() {
  if (logoFileInputRef.value) {
    logoFileInputRef.value.value = ''
  }
}

function handleLogoFileChange(event: Event) {
  logoError.value = null
  logoNotice.value = null
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  pendingLogoFile.value = null
  pendingLogoName.value = ''
  revokePendingLogoPreview()
  if (!file) return
  if (!LOGO_TYPES.includes(file.type)) {
    logoError.value = 'فقط تصویر PNG، JPEG یا WebP مجاز است.'
    clearLogoInput()
    return
  }
  if (file.size > MAX_LOGO_BYTES) {
    logoError.value = 'حجم لوگو نباید بیشتر از ۵ مگابایت باشد.'
    clearLogoInput()
    return
  }
  pendingLogoFile.value = file
  pendingLogoName.value = file.name
  if (typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
    pendingLogoPreviewUrl.value = URL.createObjectURL(file)
  }
}

async function submitLogoUpload() {
  const file = pendingLogoFile.value
  if (!file || logoBusy.value) return
  logoBusy.value = true
  logoError.value = null
  logoNotice.value = null
  try {
    const updated = await uploadStorefrontLogo(file)
    pendingLogoFile.value = null
    pendingLogoName.value = ''
    revokePendingLogoPreview()
    clearLogoInput()
    logoNotice.value = 'لوگو با موفقیت به‌روزرسانی شد.'
    emit('saved', updated)
  } catch (caught) {
    logoError.value =
      caught instanceof Error && caught.message ? caught.message : 'بارگذاری لوگو ممکن نشد.'
  } finally {
    logoBusy.value = false
  }
}

async function confirmLogoRemoval() {
  if (logoBusy.value) return
  logoBusy.value = true
  logoError.value = null
  logoNotice.value = null
  try {
    const updated = await deleteStorefrontLogo()
    revokeLogoPreview()
    revokePendingLogoPreview()
    pendingLogoFile.value = null
    pendingLogoName.value = ''
    clearLogoInput()
    logoNotice.value = 'لوگو حذف شد.'
    confirmRemoveLogo.value = false
    emit('saved', updated)
  } catch (caught) {
    logoError.value = caught instanceof Error && caught.message ? caught.message : 'حذف لوگو ممکن نشد.'
  } finally {
    logoBusy.value = false
  }
}

function buildUpdatePayload(): StorefrontUpdatePayload {
  const payload: StorefrontUpdatePayload = {
    brand_name: brandName.value.trim(),
    primary_color: primaryColor.value.trim(),
    contact_phone: contactPhone.value.trim() || null,
    contact_address: contactAddress.value.trim() || null,
    welcome_note: welcomeNote.value.trim() || null,
  }
  if (!subdomainLocked.value && subdomainChanged.value) {
    payload.subdomain = subdomain.value.trim().toLowerCase()
  }
  payload.is_trading_open = isTradingOpen.value
  payload.order_approval_mode = orderApprovalMode.value
  payload.order_timeout_seconds = Number(orderTimeoutSeconds.value) || 60
  return payload
}

async function handleSubmit() {
  if (!canSubmit.value) return
  if (brandNameError.value) {
    saveError.value = brandNameError.value
    return
  }
  if (colorError.value) {
    saveError.value = colorError.value
    return
  }
  if (timeoutError.value) {
    saveError.value = timeoutError.value
    return
  }
  if (!subdomainReady.value) {
    saveError.value = 'ابتدا ساب‌دامنه معتبر و قابل ثبت انتخاب کنید.'
    return
  }

  saving.value = true
  saveError.value = null
  saveNotice.value = null
  try {
    const result = isEdit.value
      ? await updateBrokerStorefront(buildUpdatePayload())
      : await createBrokerStorefront({
          subdomain: subdomain.value.trim().toLowerCase(),
          brand_name: brandName.value.trim(),
          primary_color: primaryColor.value.trim(),
          contact_phone: contactPhone.value.trim() || null,
          contact_address: contactAddress.value.trim() || null,
          welcome_note: welcomeNote.value.trim() || null,
        })
    saveNotice.value = isEdit.value ? 'تنظیمات وب‌اپ ذخیره شد.' : 'وب‌اپ اختصاصی شما ساخته شد.'
    emit('saved', result)
  } catch (caught) {
    saveError.value = caught instanceof Error && caught.message ? caught.message : 'ذخیره تغییرات ممکن نشد.'
  } finally {
    saving.value = false
  }
}

onBeforeUnmount(() => {
  logoController?.abort()
  logoController = null
  revokeLogoPreview()
  revokePendingLogoPreview()
})
</script>



<template>
  <form class="branding-panel" novalidate @submit.prevent="handleSubmit">
    <AppSectionCard
      :title="isEdit ? 'برند و هویت وب‌اپ' : 'ساخت وب‌اپ اختصاصی'"
      :description="
        isEdit
          ? 'نام تجاری، ساب‌دامنه و اطلاعات تماس وب‌اپ مشتریان شما.'
          : 'ساب‌دامنه و نام تجاری وب‌اپ اختصاصی خود را انتخاب کنید.'
      "
    >
      <div class="branding-panel__fields">
        <BrokerSubdomainField
          :model-value="subdomain"
          :base-domain="baseDomain"
          :locked="subdomainLocked"
          :lock-message="subdomainLockMessage"
          :current-subdomain="storefront?.subdomain ?? null"
          @update:model-value="handleSubdomainInput"
          @availability-change="handleAvailabilityChange"
        />

        <AppFormField
          v-slot="{ id, describedby, invalid }"
          label="نام تجاری وب‌اپ"
          hint="۲ تا ۸۰ کاراکتر؛ همین نام در سربرگ وب‌اپ مشتریان نمایش داده می‌شود."
          :error="brandName ? brandNameError ?? undefined : undefined"
        >
          <AppInput
            :id="id"
            v-model="brandName"
            :aria-describedby="describedby"
            :invalid="invalid"
            maxlength="80"
            data-testid="brand-name"
          />
        </AppFormField>

        <AppFormField label="رنگ اصلی برند" :error="colorError ?? undefined">
          <div class="branding-panel__color-row">
            <input
              type="color"
              class="branding-panel__color-native"
              :value="COLOR_PATTERN.test(primaryColor.trim()) ? primaryColor.trim() : '#8C5A00'"
              aria-label="انتخاب رنگ اصلی"
              data-testid="primary-color-native"
              @input="handleColorInput"
            />
            <AppInput
              dir="ltr"
              maxlength="7"
              placeholder="#8C5A00"
              data-testid="primary-color"
              :model-value="primaryColor"
              @update:model-value="primaryColor = String($event)"
            />
          </div>
          <div class="branding-panel__presets" role="group" aria-label="رنگ‌های آماده برند">
            <button
              v-for="preset in PRESET_COLORS"
              :key="preset.value"
              type="button"
              class="branding-panel__swatch"
              :style="{ background: preset.value }"
              :aria-label="`رنگ ${preset.label}`"
              :aria-pressed="primaryColor.trim().toLowerCase() === preset.value.toLowerCase()"
              @click="applyPreset(preset.value)"
            >
              <CheckCircle2
                v-if="primaryColor.trim().toLowerCase() === preset.value.toLowerCase()"
                :size="18"
                aria-hidden="true"
              />
            </button>
          </div>
          <div
            class="branding-panel__mini-preview"
            :style="{
              '--brand-preview-color': COLOR_PATTERN.test(primaryColor.trim())
                ? primaryColor.trim()
                : '#8C5A00',
            }"
            aria-hidden="true"
          >
            <span class="branding-panel__mini-dot"></span>
            <span>{{ brandName || 'نام تجاری شما' }}</span>
          </div>
        </AppFormField>

        <AppFormField label="تلفن تماس" hint="اختیاری؛ برای نمایش به مشتریان وب‌اپ.">
          <AppInput v-model="contactPhone" dir="ltr" inputmode="tel" data-testid="contact-phone" />
        </AppFormField>

        <AppFormField label="آدرس مجموعه" hint="اختیاری؛ نشانی تماس یا فروشگاه.">
          <AppTextarea v-model="contactAddress" rows="2" data-testid="contact-address" />
        </AppFormField>

        <AppFormField label="پیام خوش‌آمدگویی" hint="اختیاری؛ در صفحه اول وب‌اپ مشتریان نمایش داده می‌شود.">
          <AppTextarea v-model="welcomeNote" rows="3" maxlength="500" data-testid="welcome-note" />
        </AppFormField>
      </div>
    </AppSectionCard>

    <AppSectionCard
      v-if="isEdit"
      title="لوگوی وب‌اپ"
      description="با هر ابعادی (مربعی، افقی یا عمودی) به‌صورت خودکار و بدون برش به آیکون استاندارد اپ تبدیل می‌شود؛ حداکثر ۵ مگابایت (PNG، JPEG یا WebP)."
    >
      <div class="branding-panel__logo">
        <div class="branding-panel__logo-preview">
          <img
            v-if="effectiveLogoPreviewUrl"
            :src="effectiveLogoPreviewUrl"
            alt="لوگوی فعلی وب‌اپ"
            data-testid="logo-preview"
          />
          <ImagePlus v-else :size="28" aria-hidden="true" data-testid="logo-placeholder" />
        </div>
        <div
          v-if="effectiveLogoPreviewUrl"
          class="branding-panel__icon-masks"
          aria-hidden="true"
          data-testid="logo-mask-previews"
        >
          <div class="branding-panel__mask-item">
            <span class="branding-panel__mask-frame branding-panel__mask-frame--squircle">
              <img :src="effectiveLogoPreviewUrl" alt="" />
            </span>
            <span>آیفون / وب</span>
          </div>
          <div class="branding-panel__mask-item">
            <span class="branding-panel__mask-frame branding-panel__mask-frame--circle">
              <img :src="effectiveLogoPreviewUrl" alt="" />
            </span>
            <span>اندروید</span>
          </div>
        </div>
        <div class="branding-panel__logo-actions">
          <label class="branding-panel__file-label">
            <span>انتخاب فایل لوگو</span>
            <input
              ref="logoFileInputRef"
              type="file"
              accept="image/png,image/jpeg,image/webp"
              data-testid="logo-file"
              @change="handleLogoFileChange"
            />
          </label>
          <span v-if="pendingLogoName" class="branding-panel__file-name" dir="ltr">
            {{ pendingLogoName }}
          </span>
          <div class="branding-panel__logo-buttons">
            <AppButton
              type="button"
              size="sm"
              :disabled="!pendingLogoFile"
              :loading="logoBusy"
              data-testid="logo-upload"
              @click="submitLogoUpload"
            >
              بارگذاری لوگو
            </AppButton>
            <AppButton
              v-if="storefront?.has_logo"
              type="button"
              size="sm"
              variant="danger"
              :disabled="logoBusy"
              data-testid="logo-remove"
              @click="confirmRemoveLogo = true"
            >
              <template #icon><Trash2 :size="16" /></template>
              حذف لوگو
            </AppButton>
          </div>
        </div>
      </div>
      <p v-if="logoError" class="branding-panel__error" role="alert">{{ logoError }}</p>
      <p v-else-if="logoNotice" class="branding-panel__success" role="status">{{ logoNotice }}</p>
    </AppSectionCard>

    <AppSectionCard v-if="isEdit" title="قواعد معامله و سفارش">
      <div class="branding-panel__fields">
        <AppSwitch
          :model-value="isTradingOpen"
          label="پذیرش سفارش فعال باشد"
          description="با خاموش شدن این گزینه، ثبت سفارش جدید در وب‌اپ مشتریان متوقف می‌شود."
          data-testid="trading-open"
          @update:model-value="isTradingOpen = $event"
        />

        <AppFormField label="شیوه تأیید سفارش‌ها">
          <AppSelect
            :model-value="orderApprovalMode"
            :options="APPROVAL_OPTIONS"
            data-testid="approval-mode"
            @update:model-value="orderApprovalMode = $event as StorefrontOrderApprovalMode"
          />
        </AppFormField>

        <AppFormField
          label="مهلت تأیید سفارش (ثانیه)"
          hint="برای تأیید دستی؛ بین ۱۵ تا ۶۰۰ ثانیه."
          :error="orderApprovalMode === 'manual_approval' ? timeoutError ?? undefined : undefined"
        >
          <AppInput
            type="number"
            min="15"
            max="600"
            step="1"
            dir="ltr"
            data-testid="order-timeout"
            :model-value="orderTimeoutSeconds"
            @update:model-value="orderTimeoutSeconds = String($event)"
          />
        </AppFormField>
      </div>
    </AppSectionCard>

    <p v-if="saveError" class="branding-panel__error" role="alert" data-testid="branding-error">
      {{ saveError }}
    </p>
    <p v-else-if="saveNotice" class="branding-panel__success" role="status" data-testid="branding-notice">
      {{ saveNotice }}
    </p>

    <AppButton
      type="submit"
      block
      :disabled="!canSubmit"
      :loading="saving"
      data-testid="branding-submit"
      @click.prevent="handleSubmit"
    >
      {{ isEdit ? 'ذخیره تنظیمات وب‌اپ' : 'ساخت وب‌اپ اختصاصی' }}
    </AppButton>

    <AppConfirmDialog
      :open="confirmRemoveLogo"
      title="حذف لوگوی وب‌اپ"
      message="با حذف لوگو، وب‌اپ مشتریان بدون تصویر برند نمایش داده می‌شود."
      confirm-label="حذف لوگو"
      tone="danger"
      :busy="logoBusy"
      @confirm="confirmLogoRemoval"
      @cancel="confirmRemoveLogo = false"
    />
  </form>
</template>


<style scoped>
.branding-panel {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.branding-panel__fields {
  display: flex;
  flex-direction: column;
  gap: 1rem;
}

.branding-panel__commission {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.branding-panel__commission h4 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.branding-panel__commission-hint,
.branding-panel__commission-empty {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.branding-panel__commission-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 0.75rem;
}

.branding-panel__commission-preview {
  display: block;
  margin-block-start: 0.25rem;
  color: var(--md-sys-color-primary);
  font-size: var(--md-sys-typescale-body-small-size);
}

.branding-panel__days {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.branding-panel__day {
  min-block-size: 40px;
  padding: 0.35rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-lowest);
  color: var(--md-sys-color-on-surface-variant);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-medium-size);
  font-weight: 600;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.branding-panel__day.is-active {
  border-color: transparent;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-weight: 700;
}

.branding-panel__day:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.branding-panel__time-row,
.branding-panel__settlement-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 0.75rem;
}

.branding-panel__settlement-col {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.75rem;
  padding: 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
}

.branding-panel__settlement-col h4 {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.branding-panel__suggestion {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  padding: 0.7rem 0.8rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-lowest);
}

.branding-panel__suggestion-copy {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.2rem;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.branding-panel__suggestion-copy strong {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-label-large-size);
}

.branding-panel__color-row {
  display: flex;
  align-items: center;
  gap: 0.65rem;
}

.branding-panel__color-native {
  inline-size: 48px;
  block-size: 48px;
  padding: 0;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: transparent;
}

.branding-panel__presets {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  margin-block-start: 0.6rem;
}

.branding-panel__swatch {
  display: inline-flex;
  inline-size: 48px;
  block-size: 48px;
  align-items: center;
  justify-content: center;
  border: 2px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-full);
  color: #ffffff;
  cursor: pointer;
}

.branding-panel__swatch:focus-visible {
  outline: 3px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.branding-panel__mini-preview {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin-block-start: 0.75rem;
  padding: 0.6rem 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-high);
  border-inline-start: 5px solid var(--brand-preview-color);
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.branding-panel__mini-dot {
  inline-size: 12px;
  block-size: 12px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--brand-preview-color);
}

.branding-panel__logo {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem;
  align-items: center;
}

.branding-panel__logo-preview {
  display: inline-flex;
  inline-size: 96px;
  block-size: 96px;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
}

.branding-panel__logo-preview img {
  inline-size: 100%;
  block-size: 100%;
  object-fit: contain;
}

.branding-panel__icon-masks {
  display: flex;
  align-items: center;
  gap: 0.65rem;
}

.branding-panel__mask-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 0.25rem;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.branding-panel__mask-frame {
  display: inline-flex;
  inline-size: 48px;
  block-size: 48px;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-high);
}

.branding-panel__mask-frame--squircle {
  border-radius: var(--md-sys-shape-corner-medium);
}

.branding-panel__mask-frame--circle {
  border-radius: var(--md-sys-shape-corner-full);
}

.branding-panel__mask-frame img {
  inline-size: 100%;
  block-size: 100%;
  object-fit: contain;
}

.branding-panel__logo-actions {
  display: flex;
  flex: 1 1 220px;
  min-width: 0;
  flex-direction: column;
  gap: 0.6rem;
}

.branding-panel__file-label {
  display: inline-flex;
  min-height: 48px;
  align-items: center;
  justify-content: center;
  padding: 0.5rem 1rem;
  border: 1px dashed var(--md-sys-color-outline);
  border-radius: var(--md-sys-shape-corner-medium);
  color: var(--md-sys-color-primary);
  cursor: pointer;
  font-size: var(--md-sys-typescale-label-large-size);
}

.branding-panel__file-label input {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

.branding-panel__file-label:focus-within {
  outline: 3px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.branding-panel__file-name {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
  overflow-wrap: anywhere;
}

.branding-panel__logo-buttons {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.branding-panel__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.branding-panel__success {
  margin: 0;
  color: var(--md-ext-color-success);
  font-size: var(--md-sys-typescale-body-medium-size);
}
</style>

