<script setup lang="ts">
// Unified Gold M3 empty selection state (desktop 2-pane right column).
import { MessagesSquare } from 'lucide-vue-next'
</script>

<template>
  <div class="no-selection-placeholder">
    <span class="no-selection-icon" aria-hidden="true">
      <MessagesSquare :size="34" />
    </span>
    <p>لطفاً یک گفتگو را انتخاب کنید</p>
  </div>
</template>

<style scoped>
.no-selection-placeholder {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 24px;
  text-align: center;
  background-color: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface-variant);
}

.no-selection-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 72px;
  height: 72px;
  border-radius: var(--md-sys-shape-corner-extra-large);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.no-selection-placeholder p {
  margin: 0;
  padding: 8px 16px;
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface);
  color: var(--md-sys-color-on-surface);
  font-size: 14px;
  font-weight: 600;
  box-shadow: var(--md-sys-elevation-level1);
}
</style>
