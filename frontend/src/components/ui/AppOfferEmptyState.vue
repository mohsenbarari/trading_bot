<script setup lang="ts">
import { Search } from 'lucide-vue-next'
</script>

<template>
  <div class="empty-state" data-test="offers-empty-state">
    <div class="empty-icon">
      <Search :size="28" />
    </div>
    <p>هیچ لفظ فعالی یافت نشد.</p>
  </div>
</template>

<style scoped>
.empty-state {
  text-align: center;
  padding: 24px 16px;
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.76rem;
}

.empty-state p {
  margin: 0;
}

.empty-icon {
  width: 44px;
  height: 44px;
  background: var(--md-sys-color-primary-container);
  border-radius: var(--md-sys-shape-corner-large);
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 0 auto 8px;
  color: var(--md-sys-color-on-primary-container);
}
</style>
