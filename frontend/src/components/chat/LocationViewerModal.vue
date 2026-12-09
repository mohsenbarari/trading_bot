<template>
  <div
    v-if="modelValue"
    ref="dialogRef"
    class="location-viewer-overlay"
    role="dialog"
    aria-modal="true"
    :aria-labelledby="titleId"
    tabindex="-1"
  >
    <div class="location-header">
      <button type="button" class="back-btn" aria-label="بستن نقشه" @click="close">
        <svg viewBox="0 0 24 24" fill="currentColor">
          <path d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"></path>
        </svg>
      </button>
      <h2 :id="titleId" class="header-title">موقعیت مکانی</h2>
      <div class="header-actions">
        <button type="button" class="external-btn" aria-label="باز کردن در برنامهٔ نقشه" title="باز کردن در برنامه نقشه" @click="openExternal">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>
            <polyline points="15 3 21 3 21 9"></polyline>
            <line x1="10" y1="14" x2="21" y2="3"></line>
          </svg>
        </button>
      </div>
    </div>
    
    <div class="map-container">
      <l-map
        ref="mapRef"
        :zoom="15"
        :center="[location.lat, location.lng]"
        :use-global-leaflet="false"
      >
        <l-tile-layer
          :url="tileUrl"
          attribution="&copy; OpenStreetMap"
        />
        <l-marker :lat-lng="[location.lat, location.lng]">
          <l-icon :icon-size="[32, 32]" :icon-anchor="[16, 32]">
            <div class="custom-marker">
              <svg viewBox="0 0 24 24" fill="var(--md-sys-color-error)">
                <path d="M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5c-1.38 0-2.5-1.12-2.5-2.5s1.12-2.5 2.5-2.5 2.5 1.12 2.5 2.5-1.12 2.5-2.5 2.5z"/>
              </svg>
            </div>
          </l-icon>
        </l-marker>
      </l-map>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, toRef } from 'vue'
import { useOverlayA11y } from '../ui/useOverlayA11y'
import 'leaflet/dist/leaflet.css'
import { LMap, LTileLayer, LMarker, LIcon } from '@vue-leaflet/vue-leaflet'

const props = defineProps<{
  modelValue: boolean
  location: { lat: number, lng: number }
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
}>()

const tileUrl = ref('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png')
const dialogRef = ref<HTMLElement | null>(null)
const { titleId } = useOverlayA11y({
  open: toRef(props, 'modelValue'),
  description: computed(() => undefined),
  containerRef: dialogRef,
  close,
})

function close() {
  emit('update:modelValue', false)
}

function openExternal() {
  window.open(`https://www.google.com/maps?q=${props.location.lat},${props.location.lng}`, '_blank')
}
</script>

<style scoped>
.location-viewer-overlay {
  position: fixed;
  top: 0;
  left: 0;
  width: 100%;
  height: 100dvh;
  z-index: 10000;
  background: var(--md-sys-color-surface);
  color: var(--md-sys-color-on-surface);
  display: flex;
  flex-direction: column;
}

.location-header {
  min-height: 56px;
  padding: env(safe-area-inset-top, 0px) 16px 0;
  background: var(--md-sys-color-surface-container-low);
  border-bottom: 1px solid var(--md-sys-color-outline-variant);
  display: flex;
  align-items: center;
  box-sizing: content-box;
  z-index: 10;
}

.back-btn, .external-btn {
  background: none;
  border: none;
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  min-width: var(--messenger-touch-target, 48px);
  min-height: var(--messenger-touch-target, 48px);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  border-radius: 50%;
  color: var(--md-sys-color-on-surface-variant);
  padding: 0;
  transition: background-color var(--messenger-motion-fast, 120ms) ease;
}

.back-btn:active, .external-btn:active {
  background-color: color-mix(in srgb, var(--md-sys-color-on-surface) 12%, transparent);
}

.back-btn:focus-visible, .external-btn:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 60%, transparent);
  outline-offset: 2px;
}

.back-btn svg { width: 24px; height: 24px; }
.external-btn svg { width: 20px; height: 20px; margin-right: -4px; }

.header-title {
  flex: 1;
  font-size: 18px;
  font-weight: 500;
  margin: 0 16px;
  color: var(--md-sys-color-on-surface);
}

.map-container {
  flex: 1;
  position: relative;
  z-index: 1;
}

.custom-marker {
  width: 32px;
  height: 32px;
  display: flex;
  justify-content: center;
  align-items: flex-end;
  filter: drop-shadow(0 2px 4px color-mix(in srgb, var(--md-sys-color-shadow) 40%, transparent));
}
.custom-marker svg {
  width: 100%;
  height: 100%;
}
:deep(.leaflet-div-icon) {
  background: transparent;
  border: none;
}

@media (prefers-reduced-motion: reduce) {
  .back-btn,
  .external-btn {
    transition: none;
  }
}
</style>
