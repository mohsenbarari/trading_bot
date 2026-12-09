<script setup lang="ts">
import CustomerNameWithBadge from '../CustomerNameWithBadge.vue'

defineProps<{
  managementName?: string | null
  tierLabel?: string | null
}>()
</script>

<template>
  <div class="customer-context-row" data-test="customer-context-row">
    <CustomerNameWithBadge
      v-if="managementName"
      :name="managementName"
      compact
      data-test="customer-context-name-badge"
    />
    <span v-else class="customer-context-badge" data-test="customer-context-badge">مشتری</span>
    <span v-if="tierLabel" class="customer-context-tier" data-test="customer-context-tier">{{ tierLabel }}</span>
  </div>
</template>

<style scoped>
.customer-context-row {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 5px;
  flex-wrap: wrap;
}

.customer-context-badge,
.customer-context-tier {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 999px;
  padding: 2px 7px;
  font-size: 10.5px;
  font-weight: 800;
  line-height: 1;
}

.customer-context-badge {
  color: var(--md-ext-color-on-warning-container);
  background: var(--md-ext-color-warning-container);
  border: 1px solid color-mix(in srgb, var(--md-ext-color-warning) 42%, transparent);
}

.customer-context-tier {
  color: var(--md-ext-color-on-info-container);
  background: var(--md-ext-color-info-container);
  border: 1px solid color-mix(in srgb, var(--md-ext-color-info) 42%, transparent);
}
</style>
