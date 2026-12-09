<script setup lang="ts">
/**
 * Account-recovery and device-approval status steps for `/login`.
 *
 * Extracted from `LoginView.vue` without changing a single contract: every
 * branch keeps `data-auth-status-step`, `tabindex="-1"`, `aria-live="polite"`,
 * the `.ui-v2-auth-login-*` hooks, the exact Persian action labels, and the
 * hidden `<input type="file">` pickers (wired through emits so the parent still
 * owns upload state, validation, privacy copy, and reset).
 */
import { nextTick, onMounted, ref, watch } from 'vue'
import { Clock, FileCheck2, Loader2 } from 'lucide-vue-next'
import { AppButton, AppFormField, AppTextarea } from '../ui'

export type LoginRecoveryStatusStep =
  | 'waiting_approval'
  | 'recovery_waiting'
  | 'recovery_identity'
  | 'recovery_submitted'
  | 'recovery_approved'
  | 'recovery_rejected'
  | 'recovery_expired'

const props = withDefaults(
  defineProps<{
    step: LoginRecoveryStatusStep
    approvalTimer?: string
    recoveryTimer?: string
    approvalCountdown?: number
    recoveryCountdown?: number
    loading?: boolean
    pendingAuthenticatedLogin?: boolean
    caption?: string
    selectedRecoveryFileName?: string
  }>(),
  {
    approvalTimer: '00:00',
    recoveryTimer: '00:00',
    approvalCountdown: 0,
    recoveryCountdown: 0,
    loading: false,
    pendingAuthenticatedLogin: false,
    caption: '',
    selectedRecoveryFileName: '',
  },
)

const emit = defineEmits<{
  'update:caption': [value: string]
  'file-selected': [file: File | null]
  'start-recovery': []
  'return-to-otp': []
  'cancel-recovery': []
  'submit-identity': []
  'enter-approved': []
  restart: []
}>()

const statusSection = ref<HTMLElement | null>(null)
const recoveryFileInput = ref<HTMLInputElement | null>(null)
const recoveryCameraInput = ref<HTMLInputElement | null>(null)
const recoveryDocumentInput = ref<HTMLInputElement | null>(null)

function setStatusSection(element: unknown) {
  // A v-if/v-else-if chain mounts the next section before the previous one
  // unmounts, so only the newest element is authoritative for focus.
  if (element instanceof HTMLElement) statusSection.value = element
}

function focusStatus() {
  statusSection.value?.focus()
}

function resetPickers() {
  if (recoveryFileInput.value) recoveryFileInput.value.value = ''
  if (recoveryCameraInput.value) recoveryCameraInput.value.value = ''
  if (recoveryDocumentInput.value) recoveryDocumentInput.value.value = ''
}

function handleRecoveryFileInput(event: Event) {
  const input = event.target as HTMLInputElement | null
  emit('file-selected', input?.files?.[0] || null)
}

function openRecoveryPicker(kind: 'gallery' | 'camera' | 'file') {
  if (kind === 'gallery') {
    recoveryFileInput.value?.click()
    return
  }
  if (kind === 'camera') {
    recoveryCameraInput.value?.click()
    return
  }
  recoveryDocumentInput.value?.click()
}

function handleCaptionInput(value: string | number) {
  emit('update:caption', String(value))
}

defineExpose({ focusStatus, resetPickers })

function focusCurrentStatus() {
  void nextTick(() => focusStatus())
}

onMounted(focusCurrentStatus)
watch(() => props.step, focusCurrentStatus)
</script>

<template>
  <div class="auth-status-panels">
    <section
      v-if="step === 'waiting_approval'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <Loader2 class="ui-v2-auth-login-spinner" :size="28" aria-hidden="true" />
        <div v-if="approvalCountdown > 0" class="ui-v2-auth-login-countdown">
          <strong>{{ approvalTimer }}</strong>
          <span>مهلت باقی‌مانده برای تأیید</span>
        </div>
      </div>
      <div class="ui-v2-auth-login-actions">
        <AppButton
          block
          variant="secondary"
          :disabled="loading || pendingAuthenticatedLogin"
          @click="emit('start-recovery')"
        >
          به دستگاه قبلی دسترسی ندارم
        </AppButton>
        <button
          type="button"
          class="ui-v2-auth-login-link"
          :disabled="pendingAuthenticatedLogin"
          @click="emit('return-to-otp')"
        >
          بازگشت به مرحله کد تأیید
        </button>
      </div>
    </section>

    <section
      v-else-if="step === 'recovery_waiting'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <Loader2 class="ui-v2-auth-login-spinner" :size="28" aria-hidden="true" />
        <div v-if="recoveryCountdown > 0" class="ui-v2-auth-login-countdown">
          <strong>{{ recoveryTimer }}</strong>
          <span>مهلت بررسی این درخواست</span>
        </div>
      </div>
      <div class="ui-v2-auth-login-actions">
        <button
          type="button"
          class="ui-v2-auth-login-link ui-v2-auth-login-link--danger"
          @click="emit('cancel-recovery')"
        >
          انصراف از درخواست بازیابی
        </button>
      </div>
    </section>

    <section
      v-else-if="step === 'recovery_identity'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <div v-if="recoveryCountdown > 0" class="ui-v2-auth-login-meta">
          <span>مهلت ارسال مدرک</span>
          <strong>{{ recoveryTimer }}</strong>
        </div>

        <div class="ui-v2-auth-login-picker-grid" aria-label="انتخاب منبع مدرک">
          <AppButton variant="secondary" @click="openRecoveryPicker('gallery')">گالری</AppButton>
          <AppButton variant="secondary" @click="openRecoveryPicker('camera')">دوربین</AppButton>
          <AppButton variant="secondary" @click="openRecoveryPicker('file')">فایل</AppButton>
        </div>

        <div class="ui-v2-auth-login-upload" role="status">
          <FileCheck2 :size="20" aria-hidden="true" />
          <span v-if="selectedRecoveryFileName">{{ selectedRecoveryFileName }}</span>
          <span v-else>هنوز فایلی انتخاب نشده است</span>
        </div>

        <AppFormField label="توضیح اختیاری">
          <template #default="{ id, describedby }">
            <AppTextarea
              :id="id"
              :model-value="caption"
              rows="3"
              placeholder="توضیح اختیاری"
              :aria-describedby="describedby"
              @update:model-value="handleCaptionInput"
            />
          </template>
        </AppFormField>

        <p class="ui-v2-auth-login-privacy">
          مدرک برای بررسی این درخواست در اختیار بررسی‌کنندگان مجاز بازیابی قرار می‌گیرد.
        </p>
      </div>

      <div class="ui-v2-auth-login-actions">
        <AppButton block :loading="loading" @click="emit('submit-identity')">
          ارسال مدرک برای بررسی
        </AppButton>
        <button
          type="button"
          class="ui-v2-auth-login-link ui-v2-auth-login-link--danger"
          @click="emit('cancel-recovery')"
        >
          انصراف از درخواست بازیابی
        </button>
      </div>
    </section>

    <section
      v-else-if="step === 'recovery_submitted'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <FileCheck2 :size="32" aria-hidden="true" />
        <div v-if="recoveryCountdown > 0" class="ui-v2-auth-login-countdown">
          <strong>{{ recoveryTimer }}</strong>
          <span>مهلت بررسی این درخواست</span>
        </div>
      </div>
    </section>

    <section
      v-else-if="step === 'recovery_approved'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <FileCheck2 :size="32" aria-hidden="true" />
      </div>
      <div class="ui-v2-auth-login-actions">
        <AppButton block :loading="loading" @click="emit('enter-approved')">
          ورود به سامانه
        </AppButton>
      </div>
    </section>

    <section
      v-else-if="step === 'recovery_rejected'"
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-actions">
        <AppButton block @click="emit('restart')">شروع دوباره</AppButton>
      </div>
    </section>

    <section
      v-else
      :ref="setStatusSection"
      data-auth-status-step
      class="ui-v2-auth-login-step ui-v2-auth-login-step--status"
      tabindex="-1"
      aria-live="polite"
    >
      <div class="ui-v2-auth-login-body">
        <Clock :size="32" aria-hidden="true" />
      </div>
      <div class="ui-v2-auth-login-actions">
        <AppButton block @click="emit('restart')">شروع دوباره</AppButton>
      </div>
    </section>

    <input
      ref="recoveryFileInput"
      type="file"
      accept="image/*"
      class="ui-v2-auth-login-hidden-input"
      @change="handleRecoveryFileInput"
    />
    <input
      ref="recoveryCameraInput"
      type="file"
      accept="image/*"
      capture="environment"
      class="ui-v2-auth-login-hidden-input"
      @change="handleRecoveryFileInput"
    />
    <input
      ref="recoveryDocumentInput"
      type="file"
      accept="image/*,.pdf,.doc,.docx,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
      class="ui-v2-auth-login-hidden-input"
      @change="handleRecoveryFileInput"
    />
  </div>
</template>

<style scoped>
/* Keeps the extracted status surface inside the existing viewport-fill flex
 * chain so the primary action stays pinned to the bottom edge
 * (`.ui-v2-auth-login-step` keeps its own flex/grid contract below). */
.auth-status-panels {
  display: flex;
  min-width: 0;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 0;
}
</style>
