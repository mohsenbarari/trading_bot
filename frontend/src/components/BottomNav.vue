<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import { BriefcaseBusiness, Home, MessageCircle, Menu, Store, UserRound, X } from 'lucide-vue-next'
import {
  currentUserSummary,
  isAdminRole,
  isAuthoritativeCurrentUserSummary,
  primeCurrentUserSummary,
} from '../utils/currentUser'
import { vRipple } from '../directives/ripple'
import { useNotificationStore } from '../stores/notifications'
import { isMarketRuntimeClosed, startMarketRuntimeUpdates, stopMarketRuntimeUpdates } from '../composables/useMarketRuntime'

withDefaults(defineProps<{ v2Scope?: boolean }>(), { v2Scope: false })

const route = useRoute()
const isExpanded = ref(false)
const notificationStore = useNotificationStore()

type DragPoint = { x: number; y: number }

const FAB_SIZE = 44
const FAB_DEFAULT_OFFSET = 16
const FAB_MENU_GAP = 12
const FAB_MENU_WIDTH = 160
const FAB_MENU_ITEM_HEIGHT = 43
const FAB_MENU_VERTICAL_PADDING = 16
const FAB_MENU_ITEM_GAP = 3
const VIEWPORT_MARGIN = 8
const MARKET_FAB_BOTTOM_CLEARANCE = 112

// Draggable FAB state
const fabPosition = ref<DragPoint | null>(null)
const isDragging = ref(false)
const dragStart = ref<DragPoint>({ x: 0, y: 0 })
const startPos = ref<DragPoint>({ x: 0, y: 0 })
const viewportSize = ref({ width: 0, height: 0 })

function updateViewportSize() {
  if (typeof window === 'undefined') return
  viewportSize.value = {
    width: window.innerWidth,
    height: window.innerHeight,
  }
  if (fabPosition.value) {
    fabPosition.value = clampFabPoint(fabPosition.value)
  }
}

function clampFabPoint(point: DragPoint) {
  const viewportWidth = viewportSize.value.width || window.innerWidth
  const viewportHeight = viewportSize.value.height || window.innerHeight
  const maxX = Math.max(0, viewportWidth - FAB_SIZE)
  const bottomClearance = isMarketPage.value ? MARKET_FAB_BOTTOM_CLEARANCE : 0
  const maxY = Math.max(0, viewportHeight - FAB_SIZE - bottomClearance)

  return {
    x: Math.max(0, Math.min(point.x, maxX)),
    y: Math.max(0, Math.min(point.y, maxY)),
  }
}

function getDragClientPoint(e: TouchEvent | MouseEvent) {
  if (e instanceof MouseEvent) {
    return e
  }

  return e.touches[0] ?? e.changedTouches[0] ?? null
}

function loadFabPosition() {
  const saved = localStorage.getItem('fab_position')
  if (saved) {
    try {
      const parsed = JSON.parse(saved)
      if (typeof parsed.x === 'number' && typeof parsed.y === 'number') {
        fabPosition.value = clampFabPoint(parsed)
      }
    } catch {}
  }
}

const fabStyle = computed(() => {
  if (fabPosition.value) {
    const { x, y } = clampFabPoint(fabPosition.value)
    return {
      left: `${x}px`,
      top: `${y}px`,
      bottom: 'auto',
      right: 'auto'
    }
  }
  return {}
})

function onDragStart(e: TouchEvent | MouseEvent) {
  const evt = getDragClientPoint(e)
  if (!evt) return

  updateViewportSize()
  dragStart.value = { x: evt.clientX, y: evt.clientY }
  
  if (!fabPosition.value) {
    const el = document.querySelector('.fab-container') as HTMLElement
    if (el) {
      const rect = el.getBoundingClientRect()
      startPos.value = { x: rect.left, y: rect.top }
    } else {
      startPos.value = { x: FAB_DEFAULT_OFFSET, y: window.innerHeight - FAB_DEFAULT_OFFSET - FAB_SIZE }
    }
  } else {
    startPos.value = { ...fabPosition.value }
  }
  
  isDragging.value = false
  
  if (e instanceof MouseEvent) {
    document.addEventListener('mousemove', onDragMove)
    document.addEventListener('mouseup', onDragEnd)
  } else {
    document.addEventListener('touchmove', onDragMove, { passive: false })
    document.addEventListener('touchend', onDragEnd)
  }
}

function onDragMove(e: TouchEvent | MouseEvent) {
  const evt = getDragClientPoint(e)
  if (!evt) return

  const dx = evt.clientX - dragStart.value.x
  const dy = evt.clientY - dragStart.value.y
  
  if (!isDragging.value && (Math.abs(dx) > 5 || Math.abs(dy) > 5)) {
    isDragging.value = true
  }
  
  if (isDragging.value) {
    if (e.cancelable) e.preventDefault()
    fabPosition.value = clampFabPoint({
      x: startPos.value.x + dx,
      y: startPos.value.y + dy,
    })
  }
}

function onDragEnd() {
  document.removeEventListener('mousemove', onDragMove)
  document.removeEventListener('mouseup', onDragEnd)
  document.removeEventListener('touchmove', onDragMove)
  document.removeEventListener('touchend', onDragEnd)
  
  if (isDragging.value) {
    localStorage.setItem('fab_position', JSON.stringify(fabPosition.value))
    setTimeout(() => { isDragging.value = false }, 50)
  }
}

// Auto-collapse on the market page
const isMarketPage = computed(() => route.name === 'market')
const isMessengerPage = computed(() => route.name === 'messenger')
const showsTabBar = computed(() => !isMarketPage.value && !isMessengerPage.value)

// Close when navigating
watch(() => route.name, () => {
  isExpanded.value = false
  if (fabPosition.value) {
    fabPosition.value = clampFabPoint(fabPosition.value)
  }
})

onMounted(async () => {
  updateViewportSize()
  loadFabPosition()
  window.addEventListener('resize', updateViewportSize)
  const token = localStorage.getItem('auth_token')
  if (!token) return
  startMarketRuntimeUpdates()
  void primeCurrentUserSummary()
})

onUnmounted(() => {
  window.removeEventListener('resize', updateViewportSize)
  stopMarketRuntimeUpdates()
})

const isAccountant = computed(() => currentUserSummary.value?.is_accountant === true)
const isCustomer = computed(() => currentUserSummary.value?.is_customer === true)
const isInactiveAccount = computed(() => currentUserSummary.value?.account_status === 'inactive')
const hasResolvedUser = computed(() => isAuthoritativeCurrentUserSummary(currentUserSummary.value))
const isMarketClosed = computed(() => isMarketRuntimeClosed.value)

const baseItems = [
  { name: 'home', label: 'خانه', icon: Home, path: '/', routeNames: ['home'] },
  { name: 'market', label: 'بازار', icon: Store, path: '/market', routeNames: ['market'] },
  { name: 'messenger', label: 'پیام‌رسان', icon: MessageCircle, path: '/chat', routeNames: ['messenger'], disabled: false },
  {
    name: 'operations',
    label: 'عملیات',
    icon: BriefcaseBusiness,
    path: '/operations',
    routeNames: [
      'operations',
      'operations-customers',
      'operations-customers-detail',
      'operations-accountants',
      'operations-accountants-detail',
      'admin',
      'admin-invitations',
      'admin-channels',
      'admin-users',
      'admin-user-profile',
      'admin-commodities',
      'admin-messages',
      'admin-system',
    ],
  },
  {
    name: 'account',
    label: 'حساب',
    icon: UserRound,
    path: '/account',
    routeNames: [
      'account',
      'account-security',
      'account-storage',
      'account-notifications',
      'profile',
      'settings',
      'notifications',
    ],
  },
]

const navItems = computed(() => {
  return baseItems.filter((item) => {
    if (
      item.name === 'market' &&
      (!hasResolvedUser.value || isAccountant.value || isInactiveAccount.value)
    )
      return false
    if (
      item.name === 'operations' &&
      (!hasResolvedUser.value ||
        isAccountant.value ||
        isCustomer.value ||
        (isInactiveAccount.value && !isAdminRole(currentUserSummary.value?.role)))
    )
      return false
    return true
  })
})

const fabMenuHeight = computed(() => {
  const itemCount = navItems.value.length
  const gapCount = Math.max(0, itemCount - 1)
  return FAB_MENU_VERTICAL_PADDING + (itemCount * FAB_MENU_ITEM_HEIGHT) + (gapCount * FAB_MENU_ITEM_GAP)
})

const currentFabPoint = computed(() => {
  if (fabPosition.value) return fabPosition.value
  const viewportHeight = viewportSize.value.height || (typeof window !== 'undefined' ? window.innerHeight : 0)
  return {
    x: FAB_DEFAULT_OFFSET,
    y: Math.max(0, viewportHeight - FAB_DEFAULT_OFFSET - FAB_SIZE),
  }
})

const fabMenuPlacement = computed(() => {
  const viewportWidth = viewportSize.value.width || (typeof window !== 'undefined' ? window.innerWidth : 0)
  const viewportHeight = viewportSize.value.height || (typeof window !== 'undefined' ? window.innerHeight : 0)
  const point = currentFabPoint.value
  const menuHeight = fabMenuHeight.value

  const availableAbove = point.y - VIEWPORT_MARGIN
  const availableBelow = viewportHeight - (point.y + FAB_SIZE) - VIEWPORT_MARGIN
  const opensDown = availableBelow >= menuHeight || availableBelow > availableAbove

  const availableRight = viewportWidth - point.x - VIEWPORT_MARGIN
  const availableLeft = point.x + FAB_SIZE - VIEWPORT_MARGIN
  const opensLeft = availableRight < FAB_MENU_WIDTH && availableLeft >= FAB_MENU_WIDTH

  return {
    vertical: opensDown ? 'down' : 'up',
    horizontal: opensLeft ? 'left' : 'right',
  }
})

const fabMenuStyle = computed(() => {
  const viewportHeight = viewportSize.value.height || (typeof window !== 'undefined' ? window.innerHeight : 0)
  const point = currentFabPoint.value
  const style: Record<string, string> = {}

  if (fabMenuPlacement.value.vertical === 'down') {
    style.top = `${FAB_SIZE + FAB_MENU_GAP}px`
    style.bottom = 'auto'
    style.maxHeight = `${Math.max(72, viewportHeight - point.y - FAB_SIZE - FAB_MENU_GAP - VIEWPORT_MARGIN)}px`
  } else {
    style.bottom = `${FAB_SIZE + FAB_MENU_GAP}px`
    style.top = 'auto'
    style.maxHeight = `${Math.max(72, point.y - FAB_MENU_GAP - VIEWPORT_MARGIN)}px`
  }

  if (fabMenuPlacement.value.horizontal === 'left') {
    style.right = '0'
    style.left = 'auto'
  } else {
    style.left = '0'
    style.right = 'auto'
  }

  return style
})

const fabMenuClasses = computed(() => ({
  'fab-nav--down': fabMenuPlacement.value.vertical === 'down',
  'fab-nav--up': fabMenuPlacement.value.vertical === 'up',
  'fab-nav--left': fabMenuPlacement.value.horizontal === 'left',
  'fab-nav--right': fabMenuPlacement.value.horizontal === 'right',
}))

function isActiveNavItem(item: { routeNames?: string[]; name: string }) {
  const currentRouteName = typeof route.name === 'string' ? route.name : ''
  return item.routeNames?.includes(currentRouteName) || currentRouteName === item.name
}

function toggleNav() {
  if (isDragging.value) return;
  isExpanded.value = !isExpanded.value
}

const fabButtonLabel = computed(() => (isExpanded.value ? 'بستن ناوبری' : 'باز کردن ناوبری'))
</script>

<template>
  <!-- ═══ Normal Bottom Nav (non-market, non-messenger pages) ═══ -->
  <nav
    v-if="showsTabBar"
    class="bottom-nav-wrapper"
    :class="{ 'ui-v2-bottom-nav': v2Scope }"
    aria-label="ناوبری اصلی"
  >
    <div class="bottom-nav-bar" :class="{ 'ui-v2-bottom-nav-bar': v2Scope }">
      <template v-for="item in navItems" :key="item.name">
        <div
          v-if="item.disabled"
          class="nav-item disabled"
          :class="{ 'ui-v2-bottom-nav-item': v2Scope }"
        >
          <component :is="item.icon" :size="22" />
          <span class="nav-label" :class="{ 'ui-v2-bottom-nav-label': v2Scope }">{{
            item.label
          }}</span>
          <span class="soon-dot"></span>
        </div>
        <router-link
          v-else
          v-ripple
          :to="item.path"
          class="nav-item"
          :class="{
            active: isActiveNavItem(item),
            'market-closed': item.name === 'market' && isMarketClosed,
            'ui-v2-bottom-nav-item': v2Scope,
            'ui-v2-bottom-nav-item--closed': v2Scope && item.name === 'market' && isMarketClosed,
          }"
        >
          <div
            class="nav-icon-wrap"
            :class="{
              'icon-active': isActiveNavItem(item),
              'ui-v2-bottom-nav-icon': v2Scope,
            }"
          >
            <component :is="item.icon" :size="22" :stroke-width="isActiveNavItem(item) ? 2.5 : 1.8" />
            
            <!-- Unread Badge for Messenger -->
            <div v-if="item.name === 'messenger' && notificationStore.chatUnreadCount > 0" class="nav-unread-badge" :class="{ 'has-mention': notificationStore.unreadMentionCount > 0 }">
              <span v-if="notificationStore.unreadMentionCount > 0" class="mention-at">@</span>
              {{ notificationStore.chatUnreadCount > 99 ? '99+' : notificationStore.chatUnreadCount }}
            </div>
            <!-- Unread indicator for the Account hub -->
            <div
              v-else-if="item.name === 'account' && notificationStore.appUnreadCount > 0"
              class="nav-app-unread-badge"
              aria-hidden="true"
            >
              {{ notificationStore.appUnreadCount > 99 ? '99+' : notificationStore.appUnreadCount }}
            </div>
          </div>
          <span
            class="nav-label"
            :class="{
              'nav-label--market': item.name === 'market' && isMarketClosed,
              'ui-v2-bottom-nav-label': v2Scope,
              'ui-v2-bottom-nav-label--closed': v2Scope && item.name === 'market' && isMarketClosed,
            }"
          >
            <span>{{ item.label }}</span>
            <span
              v-if="item.name === 'market' && isMarketClosed"
              class="market-closed-text"
              :class="{ 'ui-v2-bottom-nav-closed': v2Scope }"
              >بسته</span
            >
          </span>
        </router-link>
      </template>
    </div>
  </nav>

  <!-- ═══ Collapsed FAB only on market. Messenger stays immersive. ═══ -->
  <div v-else-if="isMarketPage" class="fab-container fab-container--market" :style="fabStyle">
    <!-- Overlay -->
    <transition name="fade">
      <div v-if="isExpanded" class="fab-overlay" @click="isExpanded = false"></div>
    </transition>

    <!-- Expanded nav -->
    <transition name="slide-up">
      <div
        v-if="isExpanded"
        id="app-bottom-navigation-fab-menu"
        class="fab-nav"
        :class="fabMenuClasses"
        :style="fabMenuStyle"
        role="navigation"
        aria-label="ناوبری اصلی"
      >
        <template v-for="item in navItems" :key="item.name">
          <div v-if="item.disabled" class="fab-item disabled">
            <component :is="item.icon" :size="20" />
            <span>{{ item.label }}</span>
          </div>
          <router-link
            v-else
            v-ripple
            :to="item.path"
            class="fab-item"
            :class="{ active: isActiveNavItem(item), 'market-closed': item.name === 'market' && isMarketClosed }"
            @click="isExpanded = false"
          >
            <div class="relative">
              <component :is="item.icon" :size="20" />
              <!-- Unread Badge for FAB menu -->
              <div v-if="item.name === 'messenger' && notificationStore.chatUnreadCount > 0" class="fab-unread-badge" :class="{ 'has-mention': notificationStore.unreadMentionCount > 0 }">
                 <span v-if="notificationStore.unreadMentionCount > 0" class="mention-at">@</span>
                 {{ notificationStore.chatUnreadCount > 9 ? '9+' : notificationStore.chatUnreadCount }}
              </div>
              <div
                v-else-if="item.name === 'account' && notificationStore.appUnreadCount > 0"
                class="fab-app-unread-badge"
                aria-hidden="true"
              >
                {{ notificationStore.appUnreadCount > 9 ? '9+' : notificationStore.appUnreadCount }}
              </div>
            </div>
            <span class="fab-label">
              <span>{{ item.label }}</span>
              <span v-if="item.name === 'market' && isMarketClosed" class="fab-market-closed-text">بسته</span>
            </span>
          </router-link>
        </template>
      </div>
    </transition>

    <!-- Toggle button -->
    <button 
      type="button"
      v-ripple
      class="fab-btn" 
      @click="toggleNav" 
      @mousedown="onDragStart"
      @touchstart="onDragStart"
      :class="{ 'fab-open': isExpanded }"
      :aria-label="fabButtonLabel"
      :aria-expanded="isExpanded"
      aria-controls="app-bottom-navigation-fab-menu"
    >
      <transition name="spin" mode="out-in">
        <X v-if="isExpanded" :size="20" key="close" />
        <Menu v-else :size="20" key="menu" />
      </transition>
    </button>
  </div>
</template>

<style scoped>
/* ═══════════════════════════════
   Normal Bottom Nav
   ═══════════════════════════════ */
.bottom-nav-wrapper {
  position: fixed;
  bottom: 0;
  inset-inline: 0;
  z-index: var(--md-sys-z-nav, 40);
  padding: 0;
  pointer-events: none;
}

.bottom-nav-bar {
  max-width: none;
  margin: 0;
  min-height: var(--md-sys-nav-bar-height, 80px);
  display: flex;
  align-items: center;
  justify-content: space-around;
  gap: 0.25rem;
  padding: 0.35rem 0.5rem calc(0.35rem + var(--ds-safe-area-bottom, 0px));
  border-radius: 0;
  background: var(--md-sys-color-surface-container);
  border: 0;
  border-top: 1px solid var(--md-sys-color-outline-variant);
  box-shadow: none;
  pointer-events: auto;
}

.nav-item {
  min-width: var(--ds-touch-target, 48px);
  min-height: var(--ds-touch-target, 48px);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.2rem;
  padding: 0.25rem 0.5rem;
  border-radius: var(--md-sys-shape-corner-full);
  text-decoration: none;
  color: var(--md-sys-color-on-surface-variant);
  transition:
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    background-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard);
  -webkit-tap-highlight-color: transparent;
  position: relative;
  cursor: pointer;
}
.nav-item * {
  pointer-events: none;
}
.nav-item.active { color: var(--md-sys-color-on-surface); }
.nav-item.disabled { opacity: 0.38; cursor: default; }
.nav-item:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.nav-icon-wrap {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 64px;
  height: 32px;
  border-radius: var(--md-sys-shape-corner-full);
  transition:
    background-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard);
}
.icon-active {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
}

.nav-label {
  display: flex;
  flex-direction: column;
  align-items: center;
  min-height: 0.9rem;
  font-size: var(--ds-font-xs);
  font-weight: 650;
  line-height: 1.2;
}

.nav-label--market {
  gap: 0.05rem;
}

.market-closed-text {
  color: var(--md-sys-color-error);
  font-size: 0.56rem;
  font-weight: 800;
}

.nav-item.market-closed .nav-icon-wrap {
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
}

.nav-item.market-closed.active {
  color: var(--md-sys-color-error);
}

.soon-dot {
  position: absolute;
  top: 4px;
  left: 50%;
  transform: translateX(8px);
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--md-sys-color-primary);
}

/* ═══ Unread Badges ═══ */
.nav-unread-badge,
.nav-app-unread-badge {
  position: absolute;
  top: 0;
  inset-inline-end: 10px;
  background: var(--md-sys-color-error);
  color: var(--md-sys-color-on-error);
  font-size: 0.65rem;
  font-weight: 700;
  min-width: 16px;
  height: 16px;
  border-radius: var(--md-sys-shape-corner-full);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0 4px;
  border: 2px solid var(--md-sys-color-surface-container);
  z-index: 1;
}

.nav-app-unread-badge {
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
}

.nav-unread-badge.has-mention,
.fab-unread-badge.has-mention {
  background: var(--md-sys-color-tertiary) !important;
  color: var(--md-sys-color-on-tertiary);
  animation: pulse-mention 2s infinite;
}

.mention-at {
  font-size: 0.6rem;
  margin-inline-end: 1px;
  font-weight: 800;
}

@keyframes pulse-mention {
  0% {
    transform: scale(1);
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-sys-color-tertiary) 70%, transparent);
  }
  70% {
    transform: scale(1.05);
    box-shadow: 0 0 0 6px color-mix(in srgb, var(--md-sys-color-tertiary) 0%, transparent);
  }
  100% {
    transform: scale(1);
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-sys-color-tertiary) 0%, transparent);
  }
}

.fab-unread-badge,
.fab-app-unread-badge {
  position: absolute;
  top: -6px;
  inset-inline-end: -8px;
  background: var(--md-sys-color-error);
  color: var(--md-sys-color-on-error);
  font-size: 0.6rem;
  font-weight: 700;
  min-width: 14px;
  height: 14px;
  border-radius: var(--md-sys-shape-corner-full);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0 3px;
  border: 1px solid var(--md-sys-color-surface-container-high);
  z-index: 1;
}

.fab-app-unread-badge {
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
}

.relative {
  position: relative;
}

/* ═══ Adaptive M3 layout: Navigation Rail from 1024px up ═══ */
@media (min-width: 1024px) {
  .bottom-nav-wrapper {
    top: 0;
    bottom: 0;
    inset-inline-start: 0;
    inset-inline-end: auto;
    width: var(--md-sys-nav-rail-width, 88px);
  }

  .bottom-nav-bar {
    flex-direction: column;
    justify-content: flex-start;
    align-items: center;
    padding-top: 1.5rem;
    padding-bottom: calc(var(--ds-safe-area-bottom, 0px) + 1.5rem);
    gap: 0.75rem;
    height: 100%;
    background: var(--md-sys-color-surface-container-low);
    border-top: 0;
    border-inline-end: 1px solid var(--md-sys-color-outline-variant);
  }

  .nav-item {
    width: 100%;
  }

  .nav-icon-wrap {
    width: 56px;
    height: 32px;
  }
}

/* ═══════════════════════════════
   FAB (Market Page)
   ═══════════════════════════════ */
.fab-container {
  position: fixed;
  bottom: 1rem;
  left: 1rem;
  z-index: var(--md-sys-z-fab, 45);
  touch-action: none;
  user-select: none;
}

.fab-container--market {
  bottom: calc(7rem + var(--ds-safe-area-bottom, 0px));
}

.fab-overlay {
  position: fixed;
  inset: 0;
  background: var(--md-sys-color-scrim);
  z-index: -1;
}

.fab-btn {
  width: var(--ds-native-row-min-height, 48px);
  height: var(--ds-native-row-min-height, 48px);
  border-radius: var(--md-sys-shape-corner-large, 16px);
  border: none;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  box-shadow: var(--md-sys-elevation-level3);
  transition:
    background-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    transform var(--md-sys-motion-duration-short2) var(--md-sys-motion-easing-emphasized);
  -webkit-tap-highlight-color: transparent;
  touch-action: none;
}

.fab-container--market .fab-btn {
  width: 44px;
  height: 44px;
}
.fab-btn:active {
  transform: scale(0.9);
}
.fab-btn:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}
.fab-open {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.fab-nav {
  position: absolute;
  z-index: var(--md-sys-z-menu, 60);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  border-radius: var(--md-sys-shape-corner-large, 16px);
  padding: 0.5rem;
  box-shadow: var(--md-sys-elevation-level3);
  border: 1px solid var(--md-sys-color-outline-variant);
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  min-width: 140px;
  max-width: calc(100vw - 16px);
  overflow-y: auto;
  overscroll-behavior: contain;
}

.fab-nav--up.fab-nav--right {
  transform-origin: bottom left;
}

.fab-nav--up.fab-nav--left {
  transform-origin: bottom right;
}

.fab-nav--down.fab-nav--right {
  transform-origin: top left;
}

.fab-nav--down.fab-nav--left {
  transform-origin: top right;
}

.fab-item {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  padding: 0.6rem 0.75rem;
  border-radius: var(--md-sys-shape-corner-full);
  text-decoration: none;
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.8rem;
  font-weight: 600;
  transition:
    background-color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard),
    color var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-standard);
  -webkit-tap-highlight-color: transparent;
  cursor: pointer;
}
.fab-item * {
  pointer-events: none;
}
.fab-item:active {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 12%, transparent);
}
.fab-item:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}
.fab-item.active {
  color: var(--md-sys-color-on-secondary-container);
  background: var(--md-sys-color-secondary-container);
}
.fab-item.market-closed {
  color: var(--md-sys-color-error);
}
.fab-item.market-closed.active {
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
}
.fab-item.disabled {
  opacity: 0.38;
  cursor: default;
}

.fab-label {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  min-width: 0;
}

.fab-market-closed-text {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0.1rem 0.36rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  font-size: 0.66rem;
  font-weight: 800;
}

/* ═══ Transitions ═══ */
.fade-enter-active, .fade-leave-active {
  transition: opacity 0.2s;
}
.fade-enter-from, .fade-leave-to {
  opacity: 0;
}

.slide-up-enter-active {
  transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.slide-up-leave-active {
  transition: all 0.2s ease-in;
}
.slide-up-enter-from {
  opacity: 0;
  transform: translateY(10px) scale(0.95);
}
.slide-up-enter-from.fab-nav--down {
  transform: translateY(-10px) scale(0.95);
}
.slide-up-leave-to {
  opacity: 0;
  transform: translateY(10px) scale(0.95);
}
.slide-up-leave-to.fab-nav--down {
  transform: translateY(-10px) scale(0.95);
}

.spin-enter-active, .spin-leave-active {
  transition: all 0.2s;
}
.spin-enter-from {
  opacity: 0;
  transform: rotate(-90deg);
}
.spin-leave-to {
  opacity: 0;
  transform: rotate(90deg);
}
</style>
