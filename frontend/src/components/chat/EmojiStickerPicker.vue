<template>
  <transition name="picker-slide" :css="!disableTransition">
    <section v-show="open" class="emoji-sticker-picker" :style="pickerStyle">
      <div ref="scrollContainerRef" class="picker-grid-scroll" @scroll.passive="handleScroll">
        <header class="picker-scroll-header">
          <div class="picker-title">استیکرها و ایموجی‌ها</div>

          <div class="picker-header-actions">
            <div class="picker-count-badge" :class="{ 'limit-reached': isLimitReached }">
              {{ currentStickerCount }} / {{ maxStickerCount }}
            </div>

            <button class="picker-close" type="button" @click="setOpen(false)" aria-label="بستن پنل ایموجی">
              <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="18" y1="6" x2="6" y2="18"></line>
                <line x1="6" y1="6" x2="18" y2="18"></line>
              </svg>
            </button>
          </div>
        </header>

        <section
          v-for="category in categories"
          :key="category.id"
          :ref="(element) => setSectionRef(category.id, element as HTMLElement | null)"
          class="picker-section"
          :data-category-id="category.id"
        >
          <div class="picker-grid" role="list">
            <button
              v-for="entry in category.emojis"
              :key="entry.emoji"
              type="button"
              class="emoji-cell"
              :aria-label="entry.name"
              :title="entry.name"
              @click="handleSelect(entry)"
            >
              <span class="emoji-cell-symbol">{{ entry.emoji }}</span>
            </button>
          </div>
        </section>
      </div>

      <div class="picker-footer">
        <button
          type="button"
          class="picker-backspace"
          aria-label="حذف"
          title="حذف"
          @click="emit('backspace')"
        >
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M21 4H8l-7 8 7 8h13a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2z"></path>
            <line x1="18" y1="9" x2="12" y2="15"></line>
            <line x1="12" y1="9" x2="18" y2="15"></line>
          </svg>
        </button>

        <nav class="picker-tabs" aria-label="دسته‌بندی ایموجی‌ها">
          <button
            v-for="category in categories"
            :key="category.id"
            type="button"
            class="picker-tab"
            :class="{ active: category.id === activeCategoryId }"
            :aria-label="category.label"
            :title="category.label"
            @click="selectCategory(category.id)"
          >
            <span class="picker-tab-icon">{{ category.icon }}</span>
          </button>
        </nav>
      </div>
    </section>
  </transition>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import {
  buildFrequentEmojiCategory,
  recordEmojiStickerUsage,
  TELEGRAM_EMOJI_CATEGORIES,
  type EmojiStickerCategory,
  type EmojiStickerEntry,
} from '../../utils/emojiStickerCatalog'

const props = withDefaults(defineProps<{
  open: boolean
  currentUserId: number | null
  currentStickerCount?: number
  maxStickerCount?: number
  closeOnSelect?: boolean
  panelHeight?: number | string | null
  disableTransition?: boolean
}>(), {
  currentStickerCount: 0,
  maxStickerCount: 24,
  closeOnSelect: true,
  panelHeight: null,
  disableTransition: false,
})

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void
  (e: 'select', emoji: string): void
  (e: 'insert', emoji: string): void
  (e: 'backspace'): void
}>()

const activeCategoryId = ref('frequent')
const scrollContainerRef = ref<HTMLElement | null>(null)
const usageVersion = ref(0)
const sectionRefs = new Map<string, HTMLElement>()

const categories = computed<EmojiStickerCategory[]>(() => {
  void usageVersion.value
  return [buildFrequentEmojiCategory(props.currentUserId), ...TELEGRAM_EMOJI_CATEGORIES]
})

const isLimitReached = computed(() => props.currentStickerCount >= props.maxStickerCount)
const pickerStyle = computed(() => {
  const raw = props.panelHeight
  if (raw == null) return undefined
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw)) return undefined
    return { height: `${raw}px` }
  }
  // CSS expression string (e.g. "max(0px, calc(300px - env(keyboard-inset-height, 0px)))")
  const expr = String(raw).trim()
  if (!expr) return undefined
  return { height: expr }
})

function setSectionRef(categoryId: string, element: HTMLElement | null) {
  if (element) {
    sectionRefs.set(categoryId, element)
    return
  }

  sectionRefs.delete(categoryId)
}

function syncActiveCategoryFromScroll() {
  const container = scrollContainerRef.value
  const firstCategoryId = categories.value[0]?.id ?? 'frequent'
  if (!container) {
    activeCategoryId.value = firstCategoryId
    return
  }

  const threshold = container.scrollTop + 28
  let nextCategoryId = firstCategoryId

  for (const category of categories.value) {
    const section = sectionRefs.get(category.id)
    if (!section) continue
    if (section.offsetTop <= threshold) {
      nextCategoryId = category.id
      continue
    }
    break
  }

  activeCategoryId.value = nextCategoryId
}

function resetScrollPosition() {
  nextTick(() => {
    if (scrollContainerRef.value) {
      scrollContainerRef.value.scrollTop = 0
    }
    syncActiveCategoryFromScroll()
  })
}

function setOpen(nextValue: boolean) {
  emit('update:open', nextValue)
}

function selectCategory(categoryId: string) {
  activeCategoryId.value = categoryId
  nextTick(() => {
    const container = scrollContainerRef.value
    const section = sectionRefs.get(categoryId)
    if (!container || !section) return

    container.scrollTo({
      top: Math.max(section.offsetTop - 6, 0),
      behavior: 'smooth',
    })
  })
}

function handleScroll() {
  syncActiveCategoryFromScroll()
}

function handleSelect(entry: EmojiStickerEntry) {
  recordEmojiStickerUsage(props.currentUserId, entry.emoji)
  usageVersion.value += 1
  emit('select', entry.emoji)
  emit('insert', entry.emoji)

  if (props.closeOnSelect) {
    setOpen(false)
  }
}

watch(() => props.open, (isOpen) => {
  if (!isOpen) return
  usageVersion.value += 1
  activeCategoryId.value = 'frequent'
  resetScrollPosition()
})

watch(() => props.currentUserId, () => {
  usageVersion.value += 1
  activeCategoryId.value = 'frequent'
  resetScrollPosition()
})
</script>

<style scoped>
.picker-slide-enter-active,
.picker-slide-leave-active {
  transition: opacity 0.24s ease, transform 0.24s cubic-bezier(0.2, 0, 0, 1);
}

.picker-slide-enter-from,
.picker-slide-leave-to {
  opacity: 0;
  transform: translateY(14px);
}

.emoji-sticker-picker {
  position: relative;
  margin: 0 -12px 0;
  display: flex;
  flex-direction: column;
  height: min(336px, 44dvh);
  min-height: 0;
  overflow: hidden;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: 24px 24px 0 0;
  background:
    radial-gradient(circle at top right, color-mix(in srgb, var(--md-sys-color-primary) 14%, transparent), transparent 34%),
    var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level3);
  backdrop-filter: blur(18px);
  z-index: 1;
}

.picker-scroll-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px 6px;
}

.picker-header-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.picker-title {
  min-width: 0;
  font-size: 12px;
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
}

.picker-count-badge {
  min-width: 52px;
  padding: 5px 9px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-surface-container-high);
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
  color: var(--md-sys-color-on-surface-variant);
  text-align: center;
}

.picker-count-badge.limit-reached {
  color: var(--md-sys-color-error);
}

.picker-close {
  width: 28px;
  height: 28px;
  border: none;
  border-radius: 50%;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  display: flex;
  align-items: center;
  justify-content: center;
}

.picker-grid-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 0 10px 10px;
  scroll-behavior: smooth;
  overscroll-behavior: contain;
}

.picker-section + .picker-section {
  margin-top: 8px;
}

.picker-grid {
  display: grid;
  grid-template-columns: repeat(8, minmax(0, 1fr));
  gap: 6px;
  direction: ltr;
}

.emoji-cell {
  aspect-ratio: 1;
  border: none;
  border-radius: 16px;
  background: transparent;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: transform 0.16s ease, background-color 0.16s ease;
}

.emoji-cell:active,
.emoji-cell:hover {
  background: color-mix(in srgb, var(--md-sys-color-primary) 16%, transparent);
  transform: translateY(-1px);
}

.emoji-cell-symbol {
  font-size: 28px;
  line-height: 1;
}

.picker-footer {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px calc(7px + env(safe-area-inset-bottom, 0px));
  border-top: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-high);
}

.picker-backspace {
  width: 36px;
  height: 36px;
  border: none;
  border-radius: 14px;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: background-color 0.16s ease, color 0.16s ease, transform 0.16s ease;
}

.picker-backspace:hover,
.picker-backspace:active {
  background: color-mix(in srgb, var(--md-sys-color-primary) 18%, transparent);
  color: var(--md-sys-color-primary);
  transform: translateY(-1px);
}

.picker-tabs {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(9, minmax(0, 1fr));
  gap: 6px;
}

.picker-tab {
  height: 34px;
  border: none;
  border-radius: 14px;
  background: transparent;
  color: var(--md-sys-color-on-surface-variant);
  display: flex;
  align-items: center;
  justify-content: center;
  transition: background-color 0.16s ease, color 0.16s ease, transform 0.16s ease;
}

.picker-tab.active {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  box-shadow: var(--md-sys-elevation-level1);
}

.picker-tab:active,
.picker-tab:hover {
  transform: translateY(-1px);
}

.picker-tab-icon {
  font-size: 18px;
  line-height: 1;
}

@media (min-width: 640px) {
  .emoji-sticker-picker {
    height: min(360px, 48dvh);
  }

  .picker-grid {
    grid-template-columns: repeat(10, minmax(0, 1fr));
  }
}

@media (prefers-reduced-motion: reduce) {
  .picker-slide-enter-active,
  .picker-slide-leave-active,
  .emoji-cell,
  .picker-backspace,
  .picker-tab {
    transition: none;
  }

  .picker-slide-enter-from,
  .picker-slide-leave-to {
    opacity: 1;
    transform: none;
  }

  .emoji-cell:active,
  .emoji-cell:hover,
  .picker-backspace:hover,
  .picker-backspace:active,
  .picker-tab:active,
  .picker-tab:hover {
    transform: none;
  }
}
</style>