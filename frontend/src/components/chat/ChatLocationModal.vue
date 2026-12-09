<script setup lang="ts">
import { computed, ref } from 'vue'
import { useOverlayA11y } from '../ui/useOverlayA11y'
import 'leaflet/dist/leaflet.css'
import { LMap, LTileLayer, LMarker, LIcon } from '@vue-leaflet/vue-leaflet'

const emit = defineEmits<{
  (e: 'close'): void
}>()

const props = defineProps<{
  location: {
    lat?: number
    lng?: number
    latitude?: number
    longitude?: number
  } | null
}>()

const normalizedLocation = computed(() => {
  if (!props.location) {
    return null
  }

  const lat = Number(props.location.lat ?? props.location.latitude)
  const lng = Number(props.location.lng ?? props.location.longitude)
  if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
    return null
  }

  return { lat, lng }
})

const locationKey = computed(() => (
  normalizedLocation.value
    ? `${normalizedLocation.value.lat}:${normalizedLocation.value.lng}`
    : 'location-empty'
))

const tileUrl = computed(() => 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png')

const dialogRef = ref<HTMLElement | null>(null)
const isOpen = computed(() => Boolean(normalizedLocation.value))
const { titleId } = useOverlayA11y({
  open: isOpen,
  description: computed(() => undefined),
  containerRef: dialogRef,
  close: () => emit('close'),
})

function openExternalMap() {
  if (!normalizedLocation.value) return
  window.open(`https://www.google.com/maps?q=${normalizedLocation.value.lat},${normalizedLocation.value.lng}`, '_blank')
}

</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="normalizedLocation" class="location-overlay" @click="emit('close')">
        <div
          ref="dialogRef"
          class="location-content"
          role="dialog"
          aria-modal="true"
          :aria-labelledby="titleId"
          tabindex="-1"
          @click.stop
        >
          <div class="location-header">
            <h2 :id="titleId" class="location-title" style="flex:1">موقعیت مکانی</h2>

            <button type="button" class="header-btn" aria-label="باز کردن در برنامهٔ نقشه" title="باز کردن در برنامه‌ی دیگر" @click="openExternalMap">
               <svg viewBox="0 0 24 24" width="20" height="20" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
                 <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line>
               </svg>
            </button>
            <button type="button" class="header-btn" aria-label="بستن نقشه" @click="emit('close')">
              <svg viewBox="0 0 24 24" width="24" height="24" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
            </button>
          </div>
          <div class="map-container">
            <l-map
              :key="locationKey"
              :zoom="15"
              :center="[normalizedLocation.lat, normalizedLocation.lng]"
              :use-global-leaflet="false"
              class="location-map"
              :options="{ zoomControl: true }"
            >
              <l-tile-layer :url="tileUrl"></l-tile-layer>
              <!--
                The pin is a real Leaflet marker so it stays glued to the exact
                coordinates while the map pans and zooms. A CSS-fixed overlay
                would drift away from the geographic centre.
              -->
              <l-marker :lat-lng="[normalizedLocation.lat, normalizedLocation.lng]">
                <l-icon :icon-size="[36, 48]" :icon-anchor="[18, 48]" class-name="location-map-pin-icon">
                  <svg
                    class="location-map-pin"
                    viewBox="0 0 36 48"
                    width="36"
                    height="48"
                    fill="var(--md-sys-color-error)"
                    aria-hidden="true"
                    focusable="false"
                  >
                    <path d="M18 0C8.06 0 0 8.06 0 18c0 13.5 18 30 18 30s18-16.5 18-30C36 8.06 27.94 0 18 0zm0 27a9 9 0 1 1 0-18 9 9 0 0 1 0 18z"/>
                  </svg>
                </l-icon>
              </l-marker>
            </l-map>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.location-overlay {
  position: fixed;
  top: 0;
  left: 0;
  width: 100%;
  height: 100dvh;
  background: var(--messenger-overlay-strong);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: calc(12px + env(safe-area-inset-top, 0px)) 12px calc(12px + env(safe-area-inset-bottom, 0px));
  box-sizing: border-box;
  z-index: 10000;
  backdrop-filter: blur(4px);
}
.location-content {
  position: relative;
  width: 90vw;
  max-width: 500px;
  height: 70dvh;
  max-height: min(600px, calc(100dvh - 24px));
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: 12px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: var(--md-sys-elevation-level4);
}
.location-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 4px;
  padding: 8px 12px;
  background: var(--md-sys-color-surface-container);
  border-bottom: 1px solid var(--md-sys-color-outline-variant);
}
.location-title {
  margin: 0;
  font-weight: 600;
  font-size: 16px;
  color: var(--md-sys-color-on-surface);
}
.header-btn {
  background: none;
  border: none;
  color: var(--md-sys-color-on-surface-variant);
  cursor: pointer;
  padding: 0;
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  min-width: var(--messenger-touch-target, 48px);
  min-height: var(--messenger-touch-target, 48px);
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 8px;
  transition: background var(--messenger-motion-fast, 120ms) ease;
}
.header-btn:hover {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent);
}
.header-btn:active {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 14%, transparent);
}
.header-btn:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 60%, transparent);
  outline-offset: 2px;
}
.map-container {
  flex: 1;
  position: relative;
  width: 100%;
  height: 100%;
}
.location-map {
  width: 100%;
  height: 100%;
  z-index: 0;
}
:deep(.location-map-pin-icon) {
  background: transparent;
  border: none;
  filter: drop-shadow(0 2px 4px color-mix(in srgb, var(--md-sys-color-shadow) 40%, transparent));
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity var(--messenger-motion-standard, 180ms) ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  .fade-enter-active,
  .fade-leave-active,
  .header-btn {
    transition: none;
  }
}
</style>
