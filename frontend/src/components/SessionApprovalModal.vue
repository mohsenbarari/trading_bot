<script setup lang="ts">
import { computed, onBeforeUnmount, useId, watch } from 'vue'
import { X, Check, Smartphone, ShieldAlert, Image } from 'lucide-vue-next'
import type { CSSProperties } from 'vue'
import { setSessionApprovalBlocking } from '../composables/authenticatedOverlayPriority'
import { useSessionApprovalRuntime } from '../composables/useSessionApprovalRuntime'
import { setSecurityLayerActive } from '../utils/securityLayerState'
import AppBottomSheet from './ui/AppBottomSheet.vue'
import AppButton from './ui/AppButton.vue'

/**
 * `v2Portal` is kept as a documented no-op for existing callers
 * (`AppAuthenticatedShell`). Stage 3 renders one unified M3 sheet into the M3
 * portal scope, so the security layer, focus trap and forced-choice rules no
 * longer depend on which shell mounted the dialog.
 */
withDefaults(defineProps<{ v2Portal?: boolean }>(), { v2Portal: false })

const dialogInstanceId = useId()
const dialogInstructionId = `${dialogInstanceId}-session-approval-instruction`
const portalMotionStyle: CSSProperties = {
  transitionDuration: 'var(--ui-v2-motion-state)',
  transitionProperty: 'opacity',
}
const sessionBackdropAttrs: Record<string, string> = {
  'data-ui-v2-motion': 'essential',
}

const {
  approve,
  approveRecovery,
  countdown,
  loading,
  openRecoveryThread,
  pendingRecovery,
  pendingRequest,
  reject,
  rejectRecovery,
  requestRecoveryIdentity,
  showModal,
} = useSessionApprovalRuntime()

const isRecoveryPrompt = computed(() => Boolean(pendingRecovery.value))
const isIdentitySubmittedPrompt = computed(
  () => pendingRecovery.value?.prompt_type === 'identity_submitted',
)
const dialogTitle = computed(() => {
  if (isIdentitySubmittedPrompt.value) return 'مدرک هویتی دریافت شد'
  if (isRecoveryPrompt.value) return 'درخواست بازیابی نشست'
  return 'درخواست ورود جدید'
})
const dialogDescription = computed(
  () => pendingRecovery.value?.message || 'آیا اجازه ورود از این دستگاه را می‌دهید؟',
)
const dialogInstruction =
  'برای ادامه، یکی از گزینه‌های امنیتی را انتخاب کنید. این پنجره بدون انتخاب بسته نمی‌شود.'
const requesterIp = computed(
  () => pendingRecovery.value?.requester_ip || pendingRequest.value?.device_ip || '—',
)
const requesterDevice = computed(
  () =>
    pendingRecovery.value?.requester_device_name ||
    pendingRequest.value?.device_name ||
    'دستگاه ناشناس',
)
const countdownLabel = computed(() => {
  if (countdown.value <= 0) return ''
  return `${Math.floor(countdown.value / 60)
    .toString()
    .padStart(2, '0')}:${(countdown.value % 60).toString().padStart(2, '0')}`
})
const sheetOpen = computed(() => Boolean(showModal.value))
const actionLayoutClass = computed(() =>
  isIdentitySubmittedPrompt.value
    ? 'session-approval-actions'
    : isRecoveryPrompt.value
      ? 'session-approval-actions session-approval-actions--triple'
      : 'session-approval-actions session-approval-actions--split',
)

const SECURITY_LAYER_ID = 'session-approval'
watch(
  showModal,
  (active) => {
    setSessionApprovalBlocking(Boolean(active))
    setSecurityLayerActive(SECURITY_LAYER_ID, Boolean(active))
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  setSessionApprovalBlocking(false)
  setSecurityLayerActive(SECURITY_LAYER_ID, false)
})
</script>

<template>
  <AppBottomSheet
    :open="sheetOpen"
    :title="dialogTitle"
    :description="dialogDescription"
    :show-close="false"
    :close-on-backdrop="false"
    :close-on-escape="false"
    :busy="loading"
    initial-focus="container"
    trap-programmatic-focus
    :described-by-extra="dialogInstructionId"
    header-class="ui-v2-session-header session-approval-header"
    backdrop-class="ui-v2-session-layer session-approval-layer"
    :backdrop-style="portalMotionStyle"
    :backdrop-attrs="sessionBackdropAttrs"
    panel-class="ui-v2-session-card session-approval-sheet"
    body-class="ui-v2-session-body session-approval-body"
    :actions-class="actionLayoutClass"
  >
    <div class="session-approval-icon" aria-hidden="true">
      <Image
        v-if="isIdentitySubmittedPrompt"
        class="w-7 h-7 ui-v2-session-icon session-approval-icon__glyph"
      />
      <ShieldAlert
        v-else-if="isRecoveryPrompt"
        class="w-7 h-7 ui-v2-session-icon session-approval-icon__glyph"
      />
      <Smartphone v-else class="w-7 h-7 ui-v2-session-icon session-approval-icon__glyph" />
    </div>

    <div class="ui-v2-session-summary session-approval-summary">
      <div class="session-approval-summary__row">
        <span class="session-approval-summary__value dir-ltr">{{ requesterIp }}</span>
        <span class="session-approval-summary__label">آی‌پی</span>
      </div>
      <div class="session-approval-summary__row">
        <span class="session-approval-summary__value">{{ requesterDevice }}</span>
        <span class="session-approval-summary__label">دستگاه</span>
      </div>
      <div v-if="pendingRecovery?.user_name" class="session-approval-summary__row">
        <span class="session-approval-summary__value">{{ pendingRecovery.user_name }}</span>
        <span class="session-approval-summary__label">کاربر</span>
      </div>
    </div>

    <p :id="dialogInstructionId" class="session-approval-instruction">
      {{ dialogInstruction }}
    </p>
    <div v-if="countdownLabel" class="session-approval-countdown">{{ countdownLabel }}</div>

    <template #actions>
      <AppButton
        v-if="isIdentitySubmittedPrompt"
        type="button"
        class="ui-v2-session-action ui-v2-session-action--primary"
        :disabled="loading"
        :loading="loading"
        @click="openRecoveryThread"
      >
        <template #icon>
          <Image class="w-4 h-4" />
        </template>
        مشاهده تصویر کارت شناسایی
      </AppButton>
      <template v-else-if="isRecoveryPrompt">
        <AppButton
          type="button"
          variant="danger"
          class="ui-v2-session-action ui-v2-session-action--danger"
          :disabled="loading"
          @click="rejectRecovery"
        >
          <template #icon>
            <X class="w-4 h-4" />
          </template>
          رد
        </AppButton>
        <AppButton
          type="button"
          variant="secondary"
          class="ui-v2-session-action ui-v2-session-action--secondary"
          :disabled="loading"
          @click="requestRecoveryIdentity"
        >
          <template #icon>
            <Image class="w-4 h-4" />
          </template>
          درخواست مدرک
        </AppButton>
        <AppButton
          type="button"
          class="ui-v2-session-action ui-v2-session-action--success"
          :disabled="loading"
          :loading="loading"
          @click="approveRecovery"
        >
          <template #icon>
            <Check class="w-4 h-4" />
          </template>
          تایید
        </AppButton>
      </template>
      <template v-else>
        <AppButton
          type="button"
          variant="danger"
          class="ui-v2-session-action ui-v2-session-action--danger"
          :disabled="loading"
          @click="reject"
        >
          <template #icon>
            <X class="w-4 h-4" />
          </template>
          رد
        </AppButton>
        <AppButton
          type="button"
          class="ui-v2-session-action ui-v2-session-action--success"
          :disabled="loading"
          :loading="loading"
          @click="approve"
        >
          <template #icon>
            <Check class="w-4 h-4" />
          </template>
          تایید
        </AppButton>
      </template>
    </template>
  </AppBottomSheet>
</template>

<style>
/*
 * The sheet internals are teleported outside this component's subtree, so the
 * hooks passed through `AppBottomSheet`'s class props need an unscoped block
 * to apply at all (security z-index, M3 surface tones, action grids).
 */
.session-approval-layer {
  z-index: var(--md-sys-z-security, 160);
}

.session-approval-sheet {
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level3);
}

.session-approval-header h2 {
  color: var(--md-sys-color-on-surface);
  font-size: var(--ds-font-lg);
  font-weight: 800;
}

.session-approval-header p {
  color: var(--md-sys-color-on-surface-variant);
}

.session-approval-body {
  color: var(--md-sys-color-on-surface);
}

.session-approval-actions {
  display: grid;
  gap: 0.75rem;
}

.session-approval-actions--split {
  grid-template-columns: 1fr 1fr;
}

.session-approval-actions--triple {
  grid-template-columns: 1fr;
}

@media (min-width: 640px) {
  .session-approval-actions--triple {
    grid-template-columns: 1fr 1fr 1fr;
  }
}
</style>

<style scoped>
.session-approval-icon {
  width: 3.5rem;
  height: 3.5rem;
  margin: 0 auto 0.75rem;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.session-approval-summary {
  display: grid;
  gap: 0.5rem;
  padding: 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium, 12px);
  background: var(--md-sys-color-surface-container);
}

.session-approval-summary__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  min-height: 1.5rem;
}

.session-approval-summary__label {
  color: var(--md-sys-color-on-surface-variant);
  font-weight: 700;
}

.session-approval-summary__value {
  color: var(--md-sys-color-on-surface);
  font-size: var(--ds-font-sm);
}

.session-approval-instruction,
.session-approval-countdown {
  margin: 0.85rem 0 0;
  text-align: center;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--ds-font-sm);
  line-height: 1.7;
}

.session-approval-countdown {
  font-family: var(--ds-font-mono);
  font-variant-numeric: tabular-nums;
}
</style>
