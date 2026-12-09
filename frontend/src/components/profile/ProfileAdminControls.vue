<script setup lang="ts">
withDefaults(defineProps<{
  error?: string | null
}>(), {
  error: null,
})
</script>

<template>
  <section class="profile-section owner-profile-section" data-test="profile-admin-controls">
    <p v-if="error" class="admin-user-error" role="alert">{{ error }}</p>
    <slot />
  </section>
</template>

<style scoped>
.admin-user-error {
  margin: 0 0 0.75rem;
  padding: 0.7rem 0.85rem;
  border: 1px solid var(--md-sys-color-error);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
  font-weight: 700;
}
</style>
