<template>
  <div class="chat-header" dir="rtl">
    <template v-if="!isSelectionMode">
      <AppBackButton
        v-if="!isSearchActive"
        class="header-btn back-btn"
        aria-label="بازگشت"
        @click="$emit('back')"
      />
      
      <!-- Avatar + User Info (when in chat and not searching) -->
      <template v-if="selectedUserId && !isSearchActive">
        <button
          type="button"
          class="header-identity"
          :class="{ 'direct-header-identity': selectedRoomKind === 'direct' }"
          :disabled="isManagementRoom"
          :aria-label="selectedRoomKind === 'direct' ? `نمایش پروفایل ${selectedUserName}` : `مدیریت ${selectedUserName}`"
          @click="handleTitleClick"
        >
          <div
            class="header-avatar"
            :class="{
              'room-avatar': selectedRoomKind !== 'direct',
              'channel-avatar': selectedRoomKind === 'channel',
              'group-avatar': selectedRoomKind === 'group',
            }"
          >
            <img v-if="headerAvatarUrl" :src="headerAvatarUrl" :alt="selectedUserName" class="header-avatar-image" />
            <Shield v-else-if="isManagementRoom" :size="21" />
            <Megaphone v-else-if="selectedRoomKind === 'channel'" :size="21" />
            <UsersRound v-else-if="selectedRoomKind === 'group'" :size="21" />
            <template v-else>{{ getAvatarInitial(selectedUserName) }}</template>
          </div>
          <div class="header-user-info">
            <div class="header-title-row">
              <div class="header-name-meta">
                <span
                  v-if="selectedRoomKind === 'direct' && selectedChatRoleKind === 'accountant' && selectedAccountantOwnerLabel"
                  class="room-badge-small accountant-owner"
                >
                  {{ selectedAccountantOwnerLabel }}
                </span>
                <span v-if="selectedRoomKind === 'channel'" class="room-badge-small channel">کانال</span>
                <span v-else-if="selectedRoomKind === 'group' && !isManagementRoom" class="room-badge-small group">گروه</span>
                <span v-else-if="isManagementRoom" class="room-badge-small system">مدیریت</span>
                <span
                  v-if="selectedRoomKind === 'direct' && selectedChatRoleKind !== 'accountant' && selectedDirectRoleLabel"
                  class="room-badge-small direct-role"
                  :class="selectedChatRoleClass"
                >
                  {{ selectedDirectRoleLabel }}
                </span>
                <span v-if="isDeleted" class="deleted-badge-small">غیرفعال</span>
              </div>
              <span
                v-if="selectedRoomKind === 'direct' && selectedChatRoleKind === 'accountant' && selectedDirectRoleLabel"
                class="room-badge-small direct-role"
                :class="selectedChatRoleClass"
              >
                {{ selectedDirectRoleLabel }}
              </span>
              <span class="header-name">{{ selectedUserName }}</span>
            </div>
            <span class="header-status" :class="{ 'online': !isDeleted && (((selectedRoomKind === 'direct' && targetUserStatus.includes('آنلاین')) || isTyping || hasActivityStatusText)) }">
              <template v-if="isDeleted">
                حساب کاربری غیرفعال است
              </template>
              <template v-else-if="hasActivityStatusText">
                {{ activityStatusText }}
              </template>
              <template v-else-if="selectedRoomKind === 'direct' && isTyping">
                در حال نوشتن<span class="typing-dots"><span>.</span><span>.</span><span>.</span></span>
              </template>
              <template v-else>
                {{ targetUserStatus }}
              </template>
            </span>
          </div>
        </button>
      </template>
      
      <!-- Title (for conversation list) -->
      <template v-else>
        <div v-if="!isSearchActive" class="header-title">
          پیام‌ها
          <span v-if="totalUnread > 0" class="badge">{{ totalUnread }}</span>
        </div>
      </template>
      
      <!-- Search Bar Overlay -->
      <div v-if="isSearchActive" class="search-bar-container">
         <AppBackButton
           class="header-btn mobile-back-btn"
           aria-label="بازگشت"
           @click="$emit('toggle-search')"
         />
         <input 
            id="search-input"
            v-model="internalSearchQuery" 
            @input="onSearchInput" 
            aria-label="جستجو در پیام‌ها"
            placeholder="جستجو..." 
            class="header-search-input full-width-search"
         />
      </div>
      
      <!-- Spacer -->
      <div class="header-spacer"></div>
      
      <!-- Action Buttons (only in chat view) -->
      <template v-if="selectedUserId && !isSearchActive && selectedRoomKind === 'direct'">
        <button class="header-btn" type="button" aria-label="شروع تماس" v-ripple @click="$emit('call')">
          <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
             <path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"/>
          </svg>
        </button>
        <!-- Three-dot Menu -->
        <div class="header-menu-container">
            <button
              ref="menuTriggerRef"
              class="header-btn"
              type="button"
              aria-label="گزینه‌های گفتگو"
              aria-controls="chat-header-menu"
              :aria-expanded="isMenuOpen"
              v-ripple
              @click.stop="toggleMenu"
            >
              <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="1"></circle>
                <circle cx="12" cy="5" r="1"></circle>
                <circle cx="12" cy="19" r="1"></circle>
              </svg>
            </button>
            <div
              v-if="isMenuOpen"
              id="chat-header-menu"
              class="header-dropdown-menu"
              role="menu"
              @keydown.esc.stop.prevent="closeMenuAndRestoreFocus"
            >
              <div class="header-menu-section-label">اقدام اصلی</div>
              <button type="button" role="menuitem" class="header-menu-item" @click="handleMenuViewProfile">
                <span>اطلاعات فرد</span>
              </button>
              <div class="header-menu-divider"></div>
              <div class="header-menu-section-label">ارتباط</div>
              <button type="button" role="menuitem" class="header-menu-item" @click="handleMenuSearch">
                <span>جستجو</span>
                <svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor">
                  <path d="M15.5 14h-.79l-.28-.27A6.471 6.471 0 0 0 16 9.5 6.5 6.5 0 1 0 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/>
                </svg>
              </button>
            </div>
            <div v-if="isMenuOpen" class="menu-overlay" aria-hidden="true" @click="closeMenuAndRestoreFocus"></div>
        </div>
      </template>

      <template v-else-if="selectedUserId && !isSearchActive && selectedRoomKind !== 'direct'">
        <div class="header-menu-container">
          <button
            ref="menuTriggerRef"
            class="header-btn"
            type="button"
            aria-label="گزینه‌های اتاق"
            aria-controls="chat-header-menu"
            :aria-expanded="isMenuOpen"
            v-ripple
            @click.stop="toggleMenu"
          >
            <MoreVertical :size="22" />
          </button>
          <div
            v-if="isMenuOpen"
            id="chat-header-menu"
            class="header-dropdown-menu"
            role="menu"
            @keydown.esc.stop.prevent="closeMenuAndRestoreFocus"
          >
            <div class="header-menu-section-label">ارتباط</div>
            <button type="button" role="menuitem" class="header-menu-item" @click="handleMenuSearch">
              <span>جستجو</span>
              <Search :size="18" />
            </button>
            <template v-if="!isManagementRoom">
              <div class="header-menu-divider"></div>
              <div class="header-menu-section-label">مدیریت اتاق</div>
            </template>
            <button v-if="!isManagementRoom" type="button" role="menuitem" class="header-menu-item" @click="handleMenuManageRoom">
              <span>{{ selectedRoomManageLabel }}</span>
              <UsersRound :size="18" />
            </button>
          </div>
          <div v-if="isMenuOpen" class="menu-overlay" aria-hidden="true" @click="closeMenuAndRestoreFocus"></div>
        </div>
      </template>
      
      <!-- Conversation List Actions -->
      <template v-else-if="!selectedUserId && !isSearchActive">
         <button class="header-btn" type="button" aria-label="جستجو" v-ripple @click="$emit('toggle-search')">
          <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="11" cy="11" r="8"></circle>
            <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
          </svg>
        </button>
        <div class="header-menu-container">
          <button
            ref="menuTriggerRef"
            class="header-btn"
            type="button"
            aria-label="گزینه‌های بیشتر"
            aria-controls="chat-header-menu"
            :aria-expanded="isMenuOpen"
            v-ripple
            @click.stop="toggleMenu"
          >
            <MoreVertical :size="22" />
          </button>
          <div
            v-if="isMenuOpen"
            id="chat-header-menu"
            class="header-dropdown-menu"
            role="menu"
            @keydown.esc.stop.prevent="closeMenuAndRestoreFocus"
          >
            <div class="header-menu-section-label">اقدام اصلی</div>
            <button type="button" role="menuitem" class="header-menu-item" @click="handleMenuViewProfile">
              <span>پروفایل عمومی من</span>
              <UsersRound :size="18" />
            </button>
            <template v-if="canCreateGroup || canCreateChannel">
              <div class="header-menu-divider"></div>
              <div class="header-menu-section-label">مدیریت پیام‌رسان</div>
            </template>
            <button v-if="canCreateGroup" type="button" role="menuitem" class="header-menu-item" @click="handleMenuCreateGroup">
              <span>ساخت گروه جدید</span>
              <UsersRound :size="18" />
            </button>
            <button v-if="canCreateChannel" type="button" role="menuitem" class="header-menu-item" @click="handleMenuCreateChannel">
              <span>ساخت کانال</span>
              <Megaphone :size="18" />
            </button>
            <template v-if="canSendAdminBroadcast">
              <div class="header-menu-divider"></div>
              <div class="header-menu-section-label">مدیریت سیستم</div>
            </template>
            <button v-if="canSendAdminBroadcast" type="button" role="menuitem" class="header-menu-item" @click="handleMenuAdminBroadcast">
              <span>ارسال پیام مدیریت</span>
              <Shield :size="18" />
            </button>
          </div>
          <div v-if="isMenuOpen" class="menu-overlay" aria-hidden="true" @click="closeMenuAndRestoreFocus"></div>
        </div>
      </template>
    </template>
    
    <!-- Selection Mode Header -->
    <template v-else>
      <button class="header-btn" type="button" aria-label="لغو انتخاب پیام‌ها" v-ripple @click="$emit('clear-selection')">
        <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="18" y1="6" x2="6" y2="18"></line>
          <line x1="6" y1="6" x2="18" y2="18"></line>
        </svg>
      </button>
      <div class="header-title selection-count-title">
        {{ selectedMessagesCount }}
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Megaphone, MoreVertical, Search, Shield, UsersRound } from 'lucide-vue-next'
import AppBackButton from '../ui/AppBackButton.vue'
import { discardBackState, popBackState, pushBackState } from '../../composables/useBackButton'
import { buildChatFileUrl, getAvatarInitial } from '../../utils/chatFiles'
import { formatIranDateTime } from '../../utils/iranTime'
import { getChatRoleBadgeClass } from '../../utils/chatRoleBadges'
import type { ChatRoleKind } from '../../types/chat'

const props = defineProps<{
  isSelectionMode: boolean
  selectedUserId: number | null
  selectedUserName: string
  selectedAvatarFileId?: string | null
  selectedChatRoleKind?: ChatRoleKind | string | null
  selectedChatRoleLabel?: string | null
  selectedAccountantOwnerLabel?: string | null
  selectedRoomKind?: 'direct' | 'channel' | 'group' | null
  apiBaseUrl?: string
  targetUserStatus: string
  activityStatusText?: string
  isTyping: boolean
  totalUnread: number
  isSearchActive: boolean
  searchQuery: string
  searchResults: any[]
  currentSearchIndex: number
  selectedMessagesCount: number
  isDeleted?: boolean
  roomMemberCount?: number | null
  isRoomMandatory?: boolean
  isRoomSystem?: boolean
  canCreateGroup?: boolean
  canCreateChannel?: boolean
  canSendAdminBroadcast?: boolean
}>()

const emit = defineEmits<{
  (e: 'back'): void
  (e: 'view-profile'): void
  (e: 'toggle-search'): void
  (e: 'search', query: string): void
  (e: 'result-click', result: any): void
  (e: 'call'): void
  (e: 'clear-selection'): void
  (e: 'manage-room'): void
  (e: 'create-group'): void
  (e: 'create-channel'): void
  (e: 'admin-broadcast'): void
}>()

const isMenuOpen = ref(false)
const menuTriggerRef = ref<HTMLButtonElement | null>(null)
const internalSearchQuery = ref(props.searchQuery)
const menuBackStateActive = ref(false)
let closingMenuFromBack = false

watch(() => props.searchQuery, (newVal) => {
  internalSearchQuery.value = newVal
})

const roomMemberCountText = computed(() => {
  const count = Number(props.roomMemberCount || 0)
  if (props.selectedRoomKind === 'direct' || count <= 0) return ''
  return `${count.toLocaleString('fa-IR')} عضو`
})

const hasActivityStatusText = computed(() => Boolean(props.activityStatusText && props.activityStatusText.trim()))

const isManagementRoom = computed(() => props.selectedRoomKind === 'group' && props.isRoomSystem === true)

const selectedRoomManageLabel = computed(() => (
  props.selectedRoomKind === 'group' ? 'مدیریت گروه' : 'مدیریت کانال'
))

const headerAvatarUrl = computed(() => buildChatFileUrl(props.selectedAvatarFileId ?? null, props.apiBaseUrl ?? ''))

const selectedChatRoleClass = computed(() => getChatRoleBadgeClass({
  chat_role_kind: props.selectedChatRoleKind,
  chat_role_label: props.selectedChatRoleLabel,
}))

const selectedDirectRoleLabel = computed(() => {
  const label = (props.selectedChatRoleLabel || '').trim()
  if (label) return label
  return props.selectedChatRoleKind === 'customer' ? 'مشتری' : ''
})

const onSearchInput = () => {
  emit('search', internalSearchQuery.value)
}

const toggleMenu = () => {
  isMenuOpen.value = !isMenuOpen.value
}

const closeMenu = () => {
  isMenuOpen.value = false
}

const closeMenuAndRestoreFocus = () => {
  closeMenu()
  void nextTick(() => menuTriggerRef.value?.focus())
}

function onDocumentMenuKeydown(event: KeyboardEvent) {
  if (!isMenuOpen.value || event.key !== 'Escape') return
  event.preventDefault()
  closeMenuAndRestoreFocus()
}

onMounted(() => {
  document.addEventListener('keydown', onDocumentMenuKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onDocumentMenuKeydown)
})

const closeMenuForAction = () => {
  if (menuBackStateActive.value) {
    menuBackStateActive.value = false
    discardBackState()
  }
  isMenuOpen.value = false
}

watch(isMenuOpen, (isOpen) => {
  if (isOpen) {
    if (!menuBackStateActive.value) {
      menuBackStateActive.value = true
      pushBackState(() => {
        menuBackStateActive.value = false
        closingMenuFromBack = true
        closeMenu()
        closingMenuFromBack = false
      })
    }
    return
  }

  if (menuBackStateActive.value) {
    menuBackStateActive.value = false
    if (!closingMenuFromBack) {
      popBackState()
    }
  }
})

watch(
  () => [props.selectedUserId, props.isSearchActive, props.isSelectionMode] as const,
  () => {
    if (isMenuOpen.value) {
      closeMenu()
    }
  },
)

const handleMenuSearch = () => {
  closeMenuForAction()
  emit('toggle-search')
}

const handleMenuViewProfile = () => {
  closeMenuForAction()
  emit('view-profile')
}

const handleMenuManageRoom = () => {
  if (isManagementRoom.value) {
    closeMenuForAction()
    return
  }
  closeMenuForAction()
  emit('manage-room')
}

const handleMenuCreateGroup = () => {
  if (props.canCreateGroup === false) {
    closeMenuForAction()
    return
  }
  closeMenuForAction()
  emit('create-group')
}

const handleMenuCreateChannel = () => {
  closeMenuForAction()
  emit('create-channel')
}

const handleMenuAdminBroadcast = () => {
  closeMenuForAction()
  emit('admin-broadcast')
}

const handleTitleClick = () => {
  if (props.selectedRoomKind === 'direct') {
    emit('view-profile')
    return
  }
  if (props.selectedRoomKind === 'group' || props.selectedRoomKind === 'channel') {
    if (isManagementRoom.value) return
    emit('manage-room')
  }
}

function formatDateForSeparator(dateString: string) {
  return formatIranDateTime(dateString, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}
</script>

<style scoped>
.chat-header {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  box-sizing: border-box;
  height: auto;
  min-height: calc(var(--messenger-header-height, 56px) + env(safe-area-inset-top, 0px));
  padding-top: env(safe-area-inset-top, 0px);
  padding-inline: 8px;
  padding-bottom: 0;
  z-index: 1000;
  display: flex;
  align-items: center;
  background: color-mix(in srgb, var(--md-sys-color-surface) 92%, transparent);
  backdrop-filter: saturate(180%) blur(16px);
  -webkit-backdrop-filter: saturate(180%) blur(16px);
  box-shadow: none;
  border-bottom: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
  gap: 8px;
  direction: rtl;
}

.header-btn {
  background: transparent;
  border: none;
  cursor: pointer;
  padding: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
  transition: background var(--messenger-motion-standard, 250ms) var(--md-sys-motion-easing-standard, ease);
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  flex-shrink: 0;
}

.header-btn svg { width: 24px; height: 24px; }
.header-btn:hover { background: var(--messenger-action-hover-bg, color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent)); }
.header-btn:active { background: color-mix(in srgb, var(--md-sys-color-on-surface) 14%, transparent); }
.header-btn:focus-visible,
.header-identity:focus-visible,
.header-menu-item:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--messenger-accent, var(--md-sys-color-primary)) 42%, transparent);
  outline-offset: 2px;
}

.header-identity {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: var(--messenger-touch-target, 48px);
  min-width: 0;
  flex: 1;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: inherit;
}

.header-identity:disabled {
  opacity: 1;
  cursor: default;
}

.header-avatar {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  font-weight: 600;
  flex-shrink: 0;
  cursor: pointer;
}

.header-avatar.room-avatar {
  cursor: pointer;
}

.header-avatar.channel-avatar {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
}

.header-avatar.group-avatar {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
  cursor: pointer;
}

.header-avatar svg {
  stroke-width: 2.2;
}

.header-avatar-image {
  width: 100%;
  height: 100%;
  object-fit: cover;
  border-radius: 50%;
}

.header-user-info {
  display: flex;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
  flex: 1 1 auto;
  align-items: flex-start;
  padding-inline-start: 4px;
  cursor: pointer;
}

.header-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  direction: ltr;
  width: 100%;
  justify-content: flex-end;
}

.header-name {
  font-size: 16px;
  font-weight: 600;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
  flex: 0 1 auto;
  text-align: right;
}

.header-name-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 0 1 auto;
  overflow: hidden;
  justify-content: flex-end;
}

.header-status {
  font-size: 13px;
  color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant));
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  width: 100%;
  text-align: right;
}

.header-status.online { color: var(--md-sys-color-primary); }
.header-spacer { display: none; }
.header-title {
  font-size: 17px;
  font-weight: 600;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  flex: 1;
}

.badge {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
  padding: 2px 8px;
  font-size: 12px;
  font-weight: bold;
}

.deleted-badge-small {
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  border: 1px solid color-mix(in srgb, var(--md-sys-color-error) 32%, transparent);
  font-size: 10px;
  padding: 2px 6px;
  border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
  flex: 0 0 auto;
}

.room-badge-small {
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 999px;
  padding: 2px 6px;
  font-size: 10px;
  font-weight: 700;
  line-height: 1.2;
  flex: 0 0 auto;
}

.room-badge-small.channel {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.room-badge-small.group {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.room-badge-small.system {
  background: var(--md-sys-color-tertiary-container);
  color: var(--md-sys-color-on-tertiary-container);
}

.room-badge-small.direct-role {
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
}

.room-badge-small.direct-role.role-accountant {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.room-badge-small.direct-role.role-customer {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.room-badge-small.accountant-owner {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.search-bar-container {
  display: flex;
  align-items: center;
  flex: 1;
  gap: 8px;
  background: var(--messenger-surface-panel, var(--md-sys-color-surface-container-low));
  width: 100%;
}

.header-search-input {
  flex: 1;
  min-height: var(--ds-control-min-height, 48px);
  height: var(--ds-control-min-height, 48px);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  border: none;
  border-radius: var(--md-sys-shape-corner-medium);
  padding: 0 var(--ds-control-padding-inline, 0.875rem);
  font-size: 16px;
  font-family: inherit;
  outline: none;
  appearance: none;
  -webkit-appearance: none;
  width: 100%;
  direction: rtl;
}

.header-menu-container { position: relative; }
.header-dropdown-menu {
  position: absolute;
  top: 100%;
  inset-inline-end: 0;
  background: var(--messenger-surface-panel, var(--md-sys-color-surface-container-low));
  border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
  border: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
  box-shadow: var(--messenger-shadow-panel, var(--md-sys-elevation-level2));
  min-width: 196px;
  padding: 6px;
  z-index: 1001;
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
}
.header-menu-item {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: var(--messenger-touch-target, 48px);
  padding: 10px 14px;
  border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
  cursor: pointer;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  font-size: 14px;
  font-weight: 700;
  border: 0;
  background: transparent;
  font-family: inherit;
  text-align: right;
}
.header-menu-item:hover,
.header-menu-item:focus-visible { background: var(--messenger-action-hover-bg, color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent)); }
.header-menu-item svg { color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant)); }

.header-menu-divider {
  height: 1px;
  margin: 6px 4px;
  background: var(--md-sys-color-outline-variant);
}

.header-menu-section-label {
  padding: 4px 10px 2px;
  font-size: 11px;
  font-weight: 700;
  color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant));
  letter-spacing: 0.2px;
}

.selection-count-title {
  flex: 1;
  margin-right: 16px;
}

.menu-overlay {
  position: fixed;
  top: 0; left: 0; right: 0; bottom: 0;
  z-index: 1000;
}

/* Typing Indicator Animation */
.typing-dots { margin-left: 2px; }
.typing-dots span {
  animation: typing 1.4s infinite;
  animation-fill-mode: both;
}
.typing-dots span:nth-child(2) { animation-delay: 0.2s; }
.typing-dots span:nth-child(3) { animation-delay: 0.4s; }
@keyframes typing {
  0% { opacity: 0.2; }
  20% { opacity: 1; }
  100% { opacity: 0.2; }
}

@media (prefers-reduced-motion: reduce) {
  .typing-dots span {
    animation: none;
  }
}
</style>
