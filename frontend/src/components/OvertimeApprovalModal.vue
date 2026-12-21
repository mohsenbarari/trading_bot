<script setup lang="ts">
import { Hourglass } from 'lucide-vue-next'
import { useOvertimeApprovalRuntime } from '../composables/useOvertimeApprovalRuntime'
import {
  M12_CANCEL_BUTTON,
  M15_CANCELLED,
  M21_REQUESTER_QUEUED,
} from '../constants/offerOvertimeCopy'
import AppBottomSheet from './ui/AppBottomSheet.vue'
import AppButton from './ui/AppButton.vue'

const {
  approve,
  cancel,
  loading,
  ownerApproveLabel,
  ownerCountdownLabel,
  ownerError,
  ownerOfferText,
  ownerQuantityLine,
  ownerRejectLabel,
  ownerSubtitle,
  ownerTitle,
  ownerVisible,
  reject,
  requesterCountdownLabel,
  requesterMessage,
  requesterTerminalNotice,
  requesterVisible,
} = useOvertimeApprovalRuntime()
</script>

<template>
  <AppBottomSheet
    :open="ownerVisible"
    :title="ownerTitle"
    :show-close="false"
    :close-on-backdrop="false"
    :close-on-escape="false"
    :busy="loading"
    initial-focus="container"
    trap-programmatic-focus
    backdrop-class="overtime-owner-layer"
    panel-class="overtime-owner-sheet"
    body-class="overtime-owner-body"
    actions-class="overtime-owner-actions"
  >
    <div class="overtime-owner-icon" aria-hidden="true">
      <Hourglass class="w-7 h-7" />
    </div>
    <p v-if="ownerSubtitle" class="overtime-subtitle">{{ ownerSubtitle }}</p>
    <pre v-if="ownerOfferText" class="overtime-offer-text">{{ ownerOfferText }}</pre>
    <p v-if="ownerQuantityLine" class="overtime-quantity">{{ ownerQuantityLine }}</p>
    <div class="overtime-countdown" aria-live="polite">{{ ownerCountdownLabel }}</div>
    <p v-if="ownerError" class="overtime-error" role="alert">{{ ownerError }}</p>
    <template #actions>
      <AppButton type="button" variant="danger" :disabled="loading" @click="reject">
        {{ ownerRejectLabel }}
      </AppButton>
      <AppButton type="button" :disabled="loading" :loading="loading" @click="approve">
        {{ ownerApproveLabel }}
      </AppButton>
    </template>
  </AppBottomSheet>

  <Teleport to="body">
    <transition name="fade">
      <div
        v-if="requesterVisible"
        class="overtime-requester-banner"
        role="status"
        aria-live="polite"
      >
        <div class="overtime-requester-card">
          <template v-if="requesterTerminalNotice">
            <p>{{ requesterTerminalNotice || M15_CANCELLED }}</p>
          </template>
          <template v-else>
            <p>
              <template v-if="requesterMessage">{{ requesterMessage }}</template>
              <span v-else class="overtime-requester-countdown">
                {{ requesterCountdownLabel || M21_REQUESTER_QUEUED }}
              </span>
            </p>
            <AppButton type="button" variant="secondary" :disabled="loading" @click="cancel">
              {{ M12_CANCEL_BUTTON }}
            </AppButton>
          </template>
        </div>
      </div>
    </transition>
  </Teleport>
</template>

<style>
/*
 * `AppBottomSheet` teleports its backdrop, panel, body and footer outside this
 * component's subtree, so hooks passed through its class props never receive
 * this SFC's scope id. They must therefore live in an unscoped block to apply
 * at all (z-index, 2-column action grid, M3 surface tones).
 */
.overtime-owner-layer {
  z-index: var(--md-sys-z-overtime, 140);
}

.overtime-owner-sheet {
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level3);
}

.overtime-owner-body {
  color: var(--md-sys-color-on-surface);
}

.overtime-owner-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0.75rem;
}
</style>

<style scoped>
.overtime-owner-icon {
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

.overtime-subtitle {
  margin: 0 0 0.6rem;
  text-align: center;
  font-size: var(--ds-font-xs, 0.8rem);
  color: var(--md-sys-color-on-surface-variant);
}

.overtime-offer-text {
  margin: 0;
  padding: 0.85rem;
  border-radius: var(--md-sys-shape-corner-medium, 12px);
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface);
  font-size: var(--ds-font-sm);
  line-height: 1.6;
  white-space: pre-wrap;
  text-align: right;
  font-family: inherit;
}

.overtime-quantity {
  margin: 0.75rem 0 0;
  text-align: center;
  font-size: var(--ds-font-sm);
  color: var(--md-sys-color-primary);
  font-weight: 700;
}

.overtime-countdown {
  margin-top: 0.75rem;
  text-align: center;
  font-family: var(--ds-font-mono);
  font-variant-numeric: tabular-nums;
  font-size: var(--ds-font-sm);
  color: var(--md-sys-color-on-surface-variant);
}

.overtime-error {
  margin: 0.75rem 0 0;
  text-align: center;
  font-size: var(--ds-font-sm);
  color: var(--md-sys-color-error);
}

.overtime-requester-banner {
  position: fixed;
  inset-inline: 0;
  bottom: calc(5.25rem + var(--ds-safe-area-bottom, 0px));
  z-index: calc(var(--md-sys-z-overtime, 140) - 1);
  display: flex;
  justify-content: center;
  padding-inline: 16px;
  pointer-events: none;
}

.overtime-requester-card {
  width: 100%;
  max-width: 28rem;
  pointer-events: auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  padding: 0.85rem 1rem;
  border-radius: var(--md-sys-shape-corner-large, 16px);
  background: var(--md-sys-color-inverse-surface);
  color: var(--md-sys-color-inverse-on-surface);
  box-shadow: var(--md-sys-elevation-level3);
}

.overtime-requester-card p {
  margin: 0;
  font-size: var(--ds-font-sm);
  line-height: 1.5;
}

.overtime-requester-countdown {
  display: inline-block;
  margin-inline-start: 0.4rem;
  font-family: var(--ds-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--md-sys-color-inverse-primary);
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.18s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  .fade-enter-active,
  .fade-leave-active {
    transition: none;
  }
}
</style>
