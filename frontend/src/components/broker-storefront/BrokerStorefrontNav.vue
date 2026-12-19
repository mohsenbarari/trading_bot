<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import type { Component } from 'vue'
import {
  ClipboardList,
  Coins,
  LayoutDashboard,
  MessageSquareText,
  Settings,
  TrendingUp,
  Users,
} from 'lucide-vue-next'
import { vRipple } from '../../directives/ripple'

interface StorefrontNavItem {
  key: string
  label: string
  ariaLabel?: string
  icon: Component
  badge: number
}

const props = defineProps<{
  modelValue: string
  pendingOrdersCount: number
  chatUnreadCount: number
}>()

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const isDesktop = ref(false)
let desktopQuery: MediaQueryList | null = null

function handleDesktopChange(event: MediaQueryListEvent | MediaQueryList) {
  isDesktop.value = Boolean(event.matches)
}

const allItems = computed<StorefrontNavItem[]>(() => [
  { key: 'overview', label: 'پیشخوان', icon: LayoutDashboard, badge: 0 },
  { key: 'board', label: 'تابلو', icon: TrendingUp, badge: 0 },
  {
    key: 'orders',
    label: 'سفارش',
    icon: ClipboardList,
    badge: Math.max(0, props.pendingOrdersCount),
  },
  { key: 'customers', label: 'مشتری', icon: Users, badge: 0 },
  { key: 'commodities', label: 'کالاها', icon: Coins, badge: 0 },
  {
    key: 'chat',
    label: isDesktop.value ? 'فیش و چت' : 'چت',
    ariaLabel: 'فیش و چت',
    icon: MessageSquareText,
    badge: Math.max(0, props.chatUnreadCount),
  },
  {
    key: 'branding',
    label: isDesktop.value ? 'برند و تنظیمات' : 'تنظیمات',
    ariaLabel: 'برند و تنظیمات',
    icon: Settings,
    badge: 0,
  },
])

const visibleItems = computed<StorefrontNavItem[]>(() => allItems.value)

const hasVisibleActive = computed(() =>
  visibleItems.value.some((item) => item.key === props.modelValue),
)

function formatBadge(value: number): string {
  return value.toLocaleString('fa-IR')
}

function selectItem(key: string) {
  emit('update:modelValue', key)
}

function focusTabAt(container: HTMLElement | null, index: number) {
  if (!container) return
  const tabs = container.querySelectorAll<HTMLButtonElement>('[role="tab"]')
  const target = tabs[index]
  if (!target) return
  try {
    target.focus({ preventScroll: true })
  } catch {
    target.focus()
  }
}

function handleKeydown(event: KeyboardEvent, index: number) {
  const list = visibleItems.value
  if (!list.length) return
  const lastIndex = list.length - 1
  let nextIndex = index
  if (event.key === 'ArrowRight') {
    nextIndex = index <= 0 ? lastIndex : index - 1
  } else if (event.key === 'ArrowLeft') {
    nextIndex = index >= lastIndex ? 0 : index + 1
  } else if (event.key === 'ArrowDown') {
    nextIndex = index >= lastIndex ? 0 : index + 1
  } else if (event.key === 'ArrowUp') {
    nextIndex = index <= 0 ? lastIndex : index - 1
  } else if (event.key === 'Home') {
    nextIndex = 0
  } else if (event.key === 'End') {
    nextIndex = lastIndex
  } else {
    return
  }
  event.preventDefault()
  const nextItem = list[nextIndex]
  if (!nextItem) return
  const container = (event.currentTarget as HTMLElement | null)?.parentElement ?? null
  emit('update:modelValue', nextItem.key)
  void nextTick(() => focusTabAt(container, nextIndex))
}

function handleTabClick(item: StorefrontNavItem) {
  selectItem(item.key)
}

onMounted(() => {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  desktopQuery = window.matchMedia('(min-width: 960px)')
  handleDesktopChange(desktopQuery)
  if (typeof desktopQuery.addEventListener === 'function') {
    desktopQuery.addEventListener('change', handleDesktopChange)
  } else if (typeof desktopQuery.addListener === 'function') {
    desktopQuery.addListener(handleDesktopChange)
  }
})

onBeforeUnmount(() => {
  if (!desktopQuery) return
  if (typeof desktopQuery.removeEventListener === 'function') {
    desktopQuery.removeEventListener('change', handleDesktopChange)
  } else if (typeof desktopQuery.removeListener === 'function') {
    desktopQuery.removeListener(handleDesktopChange)
  }
  desktopQuery = null
})
</script>

<template>
  <nav
    class="broker-nav"
    role="tablist"
    aria-label="بخش‌های وب‌اپ اختصاصی"
    data-testid="storefront-tabs"
  >
    <button
      v-for="(item, index) in visibleItems"
      :key="item.key"
      v-ripple
      type="button"
      role="tab"
      class="broker-nav__item"
      :class="{
        'is-active': modelValue === item.key,
      }"
      :aria-selected="modelValue === item.key"
      :aria-label="item.ariaLabel"
      :tabindex="modelValue === item.key || (!hasVisibleActive && index === 0) ? 0 : -1"
      :data-testid="`storefront-nav-${item.key}`"
      @click="handleTabClick(item)"
      @keydown="handleKeydown($event, index)"
    >
      <component :is="item.icon" :size="18" aria-hidden="true" />
      <span class="broker-nav__label">{{ item.label }}</span>
      <span
        v-if="item.badge > 0"
        class="broker-nav__badge"
        :aria-label="`${item.badge.toLocaleString('fa-IR')} مورد جدید`"
      >
        {{ formatBadge(item.badge) }}
      </span>
    </button>
  </nav>
</template>

<style scoped>
.broker-nav {
  display: flex;
  gap: 0.25rem;
  min-inline-size: 0;
  inline-size: 100%;
  padding: 0.25rem;
  overflow-x: auto;
  scrollbar-width: none;
  -webkit-overflow-scrolling: touch;
  scroll-snap-type: x proximity;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-nav::-webkit-scrollbar {
  display: none;
}

.broker-nav__item {
  position: relative;
  display: flex;
  flex: 0 0 auto;
  min-inline-size: 64px;
  min-block-size: 46px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.15rem;
  padding: 0.3rem 0.6rem;
  scroll-snap-align: start;
  overflow: hidden;
  border: 0;
  border-radius: var(--md-sys-shape-corner-medium);
  background: transparent;
  color: var(--md-sys-color-on-surface-variant);
  font-family: inherit;
  font-size: var(--md-sys-typescale-label-medium-size);
  line-height: 1.25;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
}

.broker-nav__item.is-active {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-weight: 700;
}

.broker-nav__item:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: -2px;
}

.broker-nav__label {
  max-inline-size: 100%;
  overflow: hidden;
  font-size: var(--md-sys-typescale-label-medium-size);
  line-height: 1.25;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.broker-nav__badge {
  position: absolute;
  inset-block-start: 0.15rem;
  inset-inline-end: 0.15rem;
  display: inline-flex;
  min-inline-size: 1.1rem;
  min-block-size: 1.1rem;
  align-items: center;
  justify-content: center;
  padding: 0 0.25rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-error);
  color: var(--md-sys-color-on-error);
  font-size: var(--md-sys-typescale-label-small-size);
  font-weight: 700;
  line-height: 1;
}

@media (min-width: 960px) {
  .broker-nav {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    padding: 0.5rem;
    overflow-x: visible;
    scroll-snap-type: none;
    border: 1px solid var(--md-sys-color-outline-variant);
    border-radius: var(--md-sys-shape-corner-large);
    background: var(--md-sys-color-surface-container-low);
  }

  .broker-nav__item {
    min-inline-size: 0;
    min-block-size: 48px;
    flex-direction: row;
    justify-content: flex-start;
    gap: 0.65rem;
    padding: 0.55rem 0.75rem;
    scroll-snap-align: none;
    text-align: start;
  }

  .broker-nav__badge {
    position: static;
    margin-inline-start: auto;
  }
}
</style>
