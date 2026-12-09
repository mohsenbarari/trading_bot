<script setup lang="ts">
withDefaults(defineProps<{
  status?: string | null
  online?: boolean
  own?: boolean
}>(), {
  status: null,
  online: false,
  own: false,
})
</script>

<template>
  <p
    v-if="status"
    class="profile-presence-status"
    :class="{
      'profile-presence-status--own': own,
      online,
    }"
    data-test="profile-presence"
  >
    <span v-if="online" class="profile-presence-dot" aria-hidden="true"></span>
    {{ status }}
  </p>
</template>

<style scoped>
.profile-presence-status {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  margin: 6px 0 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size, 12px);
  font-weight: 700;
}

.profile-presence-status--own {
  position: static;
  margin: 0;
  min-width: 0;
  min-height: 1.1rem;
  font-size: var(--md-sys-typescale-label-small-size, 11px);
  line-height: 1.45;
  text-align: start;
}

.profile-presence-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-on-surface-variant);
}

.profile-presence-status.online {
  color: var(--md-ext-color-success);
}

.profile-presence-status.online .profile-presence-dot {
  background: var(--md-ext-color-success);
}

@media (prefers-reduced-motion: reduce) {
  .profile-presence-status {
    transition: none;
  }
}
</style>
