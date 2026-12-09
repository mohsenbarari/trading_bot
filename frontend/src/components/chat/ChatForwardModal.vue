<script setup lang="ts">
import { computed, ref, toRef, watch } from 'vue'
import { useOverlayA11y } from '../ui/useOverlayA11y'
import { apiFetchJson } from '../../utils/auth'
import type { ChatForwardTarget, ChatRoleKind, Conversation } from '../../types/chat'
import { getChatRoleBadgeClass } from '../../utils/chatRoleBadges'

type ForwardUser = {
  id: number
  account_name: string
  full_name?: string | null
  mobile_number: string
  avatar_file_id?: string | null
  resolved_from_accountant_id?: number | null
  chat_role_kind?: ChatRoleKind | null
  chat_role_label?: string | null
  chat_accountant_owner_name?: string | null
  chat_accountant_owner_label?: string | null
  customer_management_name?: string | null
  highlight_accountant_relation_display_name?: string | null
}

type ForwardTargetCandidate = ChatForwardTarget & {
  key: string
  isConversation: boolean
  conversationIndex: number | null
  searchText: string
  chatRoleKind?: ChatRoleKind | string | null
  chatRoleLabel?: string | null
  accountantOwnerLabel?: string | null
}

const USER_FETCH_LIMIT = 5000
const MAX_FORWARD_TARGETS = 10

const props = withDefaults(defineProps<{
  showForwardModal: boolean
  sortedConversations: Conversation[]
  includeChannels?: boolean
  includeGroups?: boolean
}>(), {
  includeChannels: false,
  includeGroups: false,
})

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'forward-to', targets: ChatForwardTarget[]): void
}>()

const searchQuery = ref('')
const dialogRef = ref<HTMLElement | null>(null)
const searchInputRef = ref<HTMLInputElement | null>(null)
const isLoading = ref(false)
const loadError = ref('')
const allUsers = ref<ForwardUser[]>([])
const selectedTargets = ref<Map<string, ChatForwardTarget>>(new Map())
const selectedTargetBadges = ref<Map<string, { kind?: ChatRoleKind | string | null; label?: string | null }>>(new Map())
const limitFlash = ref(false)
let fetchSequence = 0
let limitFlashTimer: ReturnType<typeof setTimeout> | null = null

function normalizeSearchValue(value: string | null | undefined) {
  return (value || '').trim().toLowerCase()
}

function getAvatarInitial(name: string) {
  return name ? name.charAt(0).toUpperCase() : '?'
}

function buildSearchText(parts: Array<string | null | undefined>) {
  return normalizeSearchValue(parts.filter(Boolean).join(' '))
}

function getForwardUserTitle(user: ForwardUser) {
  const customerName = (user.customer_management_name || '').trim()
  if (customerName) return customerName
  const fullName = (user.full_name || '').trim()
  return fullName || user.account_name
}

function getTargetBadge(target: ForwardTargetCandidate) {
  if (target.kind === 'channel') return 'کانال'
  if (target.kind === 'group') return 'گروه'
  if (target.chatRoleKind === 'customer') return target.chatRoleLabel || 'مشتری'
  if (target.chatRoleLabel) return target.chatRoleLabel
  return target.isConversation ? 'گفتگو' : 'کاربر'
}

function getTargetBadgeClass(target: ForwardTargetCandidate) {
  if (target.kind === 'channel') return 'kind-channel'
  if (target.kind === 'group') return 'kind-group'
  if (target.chatRoleKind === 'customer' || target.chatRoleLabel) return getChatRoleBadgeClass({
    chat_role_kind: target.chatRoleKind,
    chat_role_label: target.chatRoleLabel || (target.chatRoleKind === 'customer' ? 'مشتری' : null),
  })
  return 'kind-user'
}

const searchPlaceholder = computed(() => {
  if (props.includeChannels && props.includeGroups) {
    return 'جستجو با نام کاربری، گروه، کانال یا شماره تماس...'
  }
  if (props.includeGroups) {
    return 'جستجو با نام کاربری، گروه یا شماره تماس...'
  }
  if (props.includeChannels) {
    return 'جستجو با نام کاربری، کانال یا شماره تماس...'
  }
  return 'جستجو با نام کاربری یا شماره تماس...'
})

async function loadForwardUsers() {
  const requestId = ++fetchSequence
  isLoading.value = true
  loadError.value = ''

  try {
    const params = new URLSearchParams()
    params.set('limit', String(USER_FETCH_LIMIT))
    params.set('chat_targets', 'true')
    const users = await apiFetchJson(`/api/users-public/search?${params.toString()}`) as ForwardUser[]
    if (requestId !== fetchSequence) return
    allUsers.value = Array.isArray(users) ? users : []
  } catch (error) {
    if (requestId !== fetchSequence) return
    loadError.value = error instanceof Error ? error.message : 'خطا در دریافت کاربران'
  } finally {
    if (requestId === fetchSequence) {
      isLoading.value = false
    }
  }
}

watch(
  () => props.showForwardModal,
  (visible) => {
    if (visible) {
      searchQuery.value = ''
      selectedTargets.value = new Map()
      selectedTargetBadges.value = new Map()
      limitFlash.value = false
      void loadForwardUsers()
      return
    }

    searchQuery.value = ''
    loadError.value = ''
    selectedTargets.value = new Map()
    selectedTargetBadges.value = new Map()
    limitFlash.value = false
    if (limitFlashTimer) {
      clearTimeout(limitFlashTimer)
      limitFlashTimer = null
    }
  },
  { immediate: true },
)

const orderedTargets = computed<ForwardTargetCandidate[]>(() => {
  const targets: ForwardTargetCandidate[] = []
  const seenIds = new Set<number>()
  const userMap = new Map(allUsers.value.map(user => [user.id, user]))

  props.sortedConversations.forEach((conversation, index) => {
    if (conversation.room_kind === 'group') {
      const chatId = conversation.chat_id
      if (!props.includeGroups || typeof chatId !== 'number' || conversation.can_send === false) return

      targets.push({
        key: `group-${chatId}`,
        kind: 'group',
        id: chatId,
        title: conversation.other_user_name,
        subtitle: 'ارسال به گروه',
        isConversation: true,
        conversationIndex: index,
        searchText: buildSearchText([conversation.other_user_name, 'گروه', 'ارسال به گروه']),
      chatRoleKind: null,
      chatRoleLabel: null,
      accountantOwnerLabel: null,
      })
      return
    }

    if (conversation.room_kind === 'channel') {
      const chatId = conversation.chat_id
      if (!props.includeChannels || typeof chatId !== 'number' || conversation.can_send === false) return

      targets.push({
        key: `channel-${chatId}`,
        kind: 'channel',
        id: chatId,
        title: conversation.other_user_name,
        subtitle: 'ارسال به کانال',
        isConversation: true,
        conversationIndex: index,
        searchText: buildSearchText([conversation.other_user_name, 'کانال', 'ارسال به کانال']),
      chatRoleKind: null,
      chatRoleLabel: null,
      accountantOwnerLabel: null,
      })
      return
    }
    if (conversation.other_user_is_deleted) return

    const user = userMap.get(conversation.other_user_id)
    const title = user ? getForwardUserTitle(user) : conversation.other_user_name
    const subtitle = user?.mobile_number || null

    targets.push({
      key: `user-${conversation.other_user_id}`,
      kind: 'user',
      id: conversation.other_user_id,
      title,
      subtitle,
      isConversation: true,
      conversationIndex: index,
      searchText: buildSearchText([title, user?.account_name, subtitle]),
      chatRoleKind: user?.chat_role_kind ?? conversation.chat_role_kind ?? null,
      chatRoleLabel: user?.chat_role_label ?? conversation.chat_role_label ?? null,
      accountantOwnerLabel: user?.chat_accountant_owner_label ?? conversation.chat_accountant_owner_label ?? null,
    })

    seenIds.add(conversation.other_user_id)
  })

  const remainingUsers = allUsers.value
    .filter(user => !seenIds.has(user.id))
    .sort((left, right) => getForwardUserTitle(left).localeCompare(getForwardUserTitle(right), 'fa'))

  remainingUsers.forEach((user) => {
    const title = getForwardUserTitle(user)
    targets.push({
      key: `user-${user.id}`,
      kind: 'user',
      id: user.id,
      title,
      subtitle: user.mobile_number,
      isConversation: false,
      conversationIndex: null,
      searchText: buildSearchText([title, user.customer_management_name, user.account_name, user.mobile_number]),
      chatRoleKind: user.chat_role_kind ?? null,
      chatRoleLabel: user.chat_role_label ?? null,
      accountantOwnerLabel: user.chat_accountant_owner_label ?? null,
    })
  })

  return targets
})

const filteredTargets = computed(() => {
  const query = normalizeSearchValue(searchQuery.value)
  if (!query) return orderedTargets.value
  return orderedTargets.value.filter(target => target.searchText.includes(query))
})

const recentTargets = computed(() => filteredTargets.value.filter(target => target.isConversation))
const otherTargets = computed(() => filteredTargets.value.filter(target => !target.isConversation))

const selectedCount = computed(() => selectedTargets.value.size)
const canAddMore = computed(() => selectedCount.value < MAX_FORWARD_TARGETS)
const selectedList = computed(() => Array.from(selectedTargets.value.values()))

function isTargetSelected(target: ForwardTargetCandidate) {
  return selectedTargets.value.has(target.key)
}

function flashLimit() {
  limitFlash.value = true
  if (limitFlashTimer) clearTimeout(limitFlashTimer)
  limitFlashTimer = setTimeout(() => {
    limitFlash.value = false
    limitFlashTimer = null
  }, 900)
}

function toggleTarget(target: ForwardTargetCandidate) {
  const next = new Map(selectedTargets.value)
  const nextBadges = new Map(selectedTargetBadges.value)
  if (next.has(target.key)) {
    next.delete(target.key)
    nextBadges.delete(target.key)
  } else {
    if (next.size >= MAX_FORWARD_TARGETS) {
      flashLimit()
      return
    }
    next.set(target.key, {
      kind: target.kind,
      id: target.id,
      title: target.title,
      subtitle: target.subtitle,
    })
    nextBadges.set(target.key, {
      kind: target.chatRoleKind,
      label: getTargetBadge(target),
    })
  }
  selectedTargets.value = next
  selectedTargetBadges.value = nextBadges
}

function removeSelected(key: string) {
  if (!selectedTargets.value.has(key)) return
  const next = new Map(selectedTargets.value)
  const nextBadges = new Map(selectedTargetBadges.value)
  next.delete(key)
  nextBadges.delete(key)
  selectedTargets.value = next
  selectedTargetBadges.value = nextBadges
}

function confirmForward() {
  if (selectedList.value.length === 0) return
  emit('forward-to', selectedList.value)
}

const forwardDescription = computed(() =>
  selectedCount.value > 0
    ? `تا ۱۰ مقصد را انتخاب کنید (${selectedCount.value}/${MAX_FORWARD_TARGETS})`
    : 'تا ۱۰ مقصد را انتخاب کنید',
)

const { titleId, descriptionId, ariaDescriptionId } = useOverlayA11y({
  open: toRef(props, 'showForwardModal'),
  description: forwardDescription,
  containerRef: dialogRef,
  close: () => emit('close'),
  initialFocusRef: searchInputRef,
})
</script>

<template>
  <Teleport to="body">
    <Transition name="modal-slide">
      <div v-if="showForwardModal" class="forward-modal-overlay" @click="emit('close')">
        <div
          ref="dialogRef"
          class="forward-modal"
          role="dialog"
          aria-modal="true"
          :aria-labelledby="titleId"
          :aria-describedby="ariaDescriptionId"
          tabindex="-1"
          @click.stop
        >
          <div class="forward-modal-header">
            <div class="header-copy">
              <h3 :id="titleId">هدایت پیام</h3>
              <p :id="descriptionId">
                تا ۱۰ مقصد را انتخاب کنید
                <span v-if="selectedCount > 0" class="header-count" :class="{ 'is-flash': limitFlash }">
                  ({{ selectedCount }}/{{ MAX_FORWARD_TARGETS }})
                </span>
              </p>
            </div>
            <button type="button" class="close-btn" aria-label="بستن هدایت پیام" @click="emit('close')">✕</button>
          </div>

          <slot name="preview" />

          <div v-if="selectedList.length > 0" class="forward-modal-chips">
            <button
              v-for="target in selectedList"
              :key="target.kind + '-' + target.id"
              type="button"
              class="selected-chip"
              :aria-label="`حذف ${target.title} از مقصدها`"
              @click="removeSelected(target.kind + '-' + target.id)"
            >
              <span class="chip-title">{{ target.title }}</span>
              <span
                v-if="selectedTargetBadges.get(target.kind + '-' + target.id)?.kind === 'customer'"
                class="target-chip role-customer selected-chip-role"
              >
                {{ selectedTargetBadges.get(target.kind + '-' + target.id)?.label || 'مشتری' }}
              </span>
              <span class="chip-remove">✕</span>
            </button>
          </div>

          <div class="forward-modal-search">
            <input
              ref="searchInputRef"
              v-model="searchQuery"
              type="search"
              :placeholder="searchPlaceholder"
              :aria-label="searchPlaceholder"
              class="forward-search-input"
            />
          </div>

          <div class="forward-modal-body">
            <div v-if="isLoading" class="forward-modal-state">در حال دریافت کاربران...</div>

            <div v-else-if="loadError && filteredTargets.length === 0" class="forward-modal-state error">
              <span>{{ loadError }}</span>
              <button type="button" class="retry-btn" @click="loadForwardUsers">تلاش مجدد</button>
            </div>

            <div v-else-if="filteredTargets.length === 0" class="forward-modal-state empty">
              مقصدی یافت نشد
            </div>

            <template v-else>
              <div v-if="recentTargets.length > 0" class="forward-section">
                <div class="forward-section-title">گفتگوهای اخیر</div>
                <button
                  v-for="target in recentTargets"
                  :key="target.key"
                  type="button"
                  class="forward-target-item"
                  :class="{ 'is-selected': isTargetSelected(target), 'is-disabled': !canAddMore && !isTargetSelected(target) }"
                  @click="toggleTarget(target)"
                >
                  <div class="select-indicator" :class="{ checked: isTargetSelected(target) }">
                    <svg v-if="isTargetSelected(target)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
                      <polyline points="20 6 9 17 4 12" />
                    </svg>
                  </div>
                  <div class="target-avatar conversation">
                    {{ getAvatarInitial(target.title) }}
                  </div>
                  <div class="target-copy">
                    <div class="target-title-row">
                      <span class="target-title">{{ target.title }}</span>
                      <span class="target-chip" :class="getTargetBadgeClass(target)">{{ getTargetBadge(target) }}</span>
                      <span v-if="target.chatRoleKind === 'accountant' && target.accountantOwnerLabel" class="target-chip role-owner">{{ target.accountantOwnerLabel }}</span>
                    </div>
                    <span v-if="target.subtitle" class="target-subtitle" dir="ltr">{{ target.subtitle }}</span>
                  </div>
                </button>
              </div>

              <div v-if="otherTargets.length > 0" class="forward-section">
                <div class="forward-section-title">سایر کاربران</div>
                <button
                  v-for="target in otherTargets"
                  :key="target.key"
                  type="button"
                  class="forward-target-item"
                  :class="{ 'is-selected': isTargetSelected(target), 'is-disabled': !canAddMore && !isTargetSelected(target) }"
                  @click="toggleTarget(target)"
                >
                  <div class="select-indicator" :class="{ checked: isTargetSelected(target) }">
                    <svg v-if="isTargetSelected(target)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
                      <polyline points="20 6 9 17 4 12" />
                    </svg>
                  </div>
                  <div class="target-avatar">
                    {{ getAvatarInitial(target.title) }}
                  </div>
                  <div class="target-copy">
                    <div class="target-title-row">
                      <span class="target-title">{{ target.title }}</span>
                      <span class="target-chip" :class="getTargetBadgeClass(target)">{{ getTargetBadge(target) }}</span>
                      <span v-if="target.chatRoleKind === 'accountant' && target.accountantOwnerLabel" class="target-chip role-owner">{{ target.accountantOwnerLabel }}</span>
                    </div>
                    <span v-if="target.subtitle" class="target-subtitle" dir="ltr">{{ target.subtitle }}</span>
                  </div>
                </button>
              </div>
            </template>
          </div>

          <div class="forward-modal-footer">
            <button
              type="button"
              class="forward-send-btn"
              :disabled="selectedCount === 0"
              @click="confirmForward"
            >
              <span>هدایت به {{ selectedCount > 0 ? selectedCount : '' }} {{ selectedCount > 0 ? 'مقصد' : 'مقصد' }}</span>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="22" y1="2" x2="11" y2="13" />
                <polygon points="22 2 15 22 11 13 2 9 22 2" />
              </svg>
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.forward-modal-overlay {
  position: fixed;
  inset: 0;
  background: var(--messenger-overlay-medium);
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 0;
  z-index: 200;
}

.forward-modal {
  background: var(--md-sys-color-surface-container-low);
  width: min(100%, 460px);
  max-height: min(86dvh, 760px);
  border-radius: 24px 24px 0 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: none;
}

.forward-modal-header {
  padding: calc(18px + env(safe-area-inset-top, 0px)) 18px 14px;
  border-bottom: 1px solid var(--md-sys-color-outline-variant);
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}

.header-copy h3 {
  margin: 0;
  font-size: 19px;
  color: var(--md-sys-color-on-surface);
}

.header-copy p {
  margin: 6px 0 0;
  font-size: 13px;
  color: var(--md-sys-color-on-surface-variant);
  line-height: 1.5;
}

.close-btn {
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  border: none;
  border-radius: 50%;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  font-size: 18px;
  cursor: pointer;
  flex: none;
}

.forward-modal-search {
  padding: 14px 18px;
  border-bottom: 1px solid var(--md-sys-color-outline-variant);
}

.forward-search-input {
  width: 100%;
  min-height: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  border: 1.5px solid var(--md-sys-color-outline-variant);
  border-radius: 12px;
  padding: 0 14px;
  font: inherit;
  font-size: 16px;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  outline: none;
  appearance: none;
  -webkit-appearance: none;
}

.forward-search-input:focus {
  border-color: var(--md-sys-color-primary);
  background: var(--md-sys-color-surface-container-lowest);
}

.forward-modal-body {
  flex: 1;
  overflow-y: auto;
  padding: 8px 0 14px;
}

.forward-modal-state {
  padding: 36px 20px;
  text-align: center;
  color: var(--md-sys-color-on-surface-variant);
}

.forward-modal-state.error {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
}

.retry-btn {
  border: none;
  border-radius: 999px;
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  min-height: var(--messenger-touch-target, 48px);
  padding: 0 18px;
  font: inherit;
  cursor: pointer;
}

.forward-section {
  padding-top: 4px;
}

.forward-section-title {
  padding: 10px 18px 8px;
  font-size: 12px;
  font-weight: 700;
  color: var(--md-sys-color-on-surface-variant);
}

.forward-target-item {
  width: 100%;
  min-height: var(--messenger-touch-target, 48px);
  border: none;
  background: transparent;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 18px;
  text-align: right;
  cursor: pointer;
}

.forward-target-item:hover {
  background: var(--md-sys-color-surface-container);
}

.forward-target-item.is-selected {
  background: var(--md-sys-color-primary-container);
}

.forward-target-item.is-disabled {
  opacity: 0.45;
}

.select-indicator {
  width: 22px;
  height: 22px;
  min-width: 22px;
  border-radius: 50%;
  border: 2px solid var(--md-sys-color-outline);
  background: var(--md-sys-color-surface-container-lowest);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--md-sys-color-on-primary);
  transition: background 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
}

.select-indicator.checked {
  background: var(--md-sys-color-primary);
  border-color: var(--md-sys-color-primary);
  transform: scale(1.05);
}

.select-indicator svg {
  width: 14px;
  height: 14px;
}

.forward-modal-chips {
  padding: 10px 14px 0;
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.selected-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: var(--messenger-touch-target, 48px);
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--md-sys-color-primary);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  max-width: 200px;
}

.selected-chip .chip-title {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.selected-chip .chip-remove {
  font-size: 11px;
  opacity: 0.75;
}

.header-count {
  color: var(--md-sys-color-primary);
  font-weight: 700;
  margin-right: 4px;
  transition: color 0.2s ease;
}

.header-count.is-flash {
  color: var(--md-sys-color-error);
  animation: limit-shake 0.4s ease;
}

@keyframes limit-shake {
  0%, 100% { transform: translateX(0); }
  25% { transform: translateX(-3px); }
  75% { transform: translateX(3px); }
}

.forward-modal-footer {
  padding: 12px 16px calc(12px + env(safe-area-inset-bottom, 0px));
  border-top: 1px solid var(--messenger-border-subtle);
  background: var(--messenger-surface-panel);
}

.forward-send-btn {
  width: 100%;
  height: 48px;
  border: none;
  border-radius: 999px;
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  font: inherit;
  font-weight: 700;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  transition: opacity 0.15s ease, transform 0.08s ease;
}

.forward-send-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

@media (prefers-reduced-motion: reduce) {
  .forward-send-btn:not(:disabled):active {
    transform: none;
  }

  .header-count.is-flash {
    animation: none;
  }

  .forward-modal-overlay,
  .forward-modal,
  .forward-target-item,
  .close-btn,
  .select-indicator,
  .selected-chip,
  .modal-slide-enter-active,
  .modal-slide-leave-active {
    transition-duration: var(--messenger-motion-reduced, 1ms);
    transition-delay: 0ms;
    animation: none;
  }
}

.forward-send-btn:not(:disabled):active {
  transform: scale(0.98);
}

.forward-send-btn svg {
  width: 18px;
  height: 18px;
  transform: scaleX(-1); /* point toward right in RTL */
}

.target-avatar {
  width: 46px;
  height: 46px;
  min-width: 46px;
  border-radius: 50%;
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 17px;
  font-weight: 700;
}

.target-avatar.conversation {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.target-copy {
  min-width: 0;
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
}

.target-title-row {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
}

.target-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--md-sys-color-on-surface);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.target-subtitle {
  font-size: 13px;
  color: var(--md-sys-color-on-surface-variant);
}

.target-chip {
  flex: none;
  border-radius: 999px;
  background: var(--md-ext-color-info-container);
  color: var(--md-ext-color-on-info-container);
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 700;
}

.target-chip.role-accountant {
  background: color-mix(in srgb, var(--md-sys-color-primary) 12%, transparent);
  color: var(--md-sys-color-primary);
}

.target-chip.role-customer {
  background: color-mix(in srgb, var(--md-sys-color-primary) 12%, transparent);
  color: var(--md-sys-color-primary);
}

.target-chip.role-colleague {
  background: color-mix(in srgb, var(--md-sys-color-outline) 14%, transparent);
  color: var(--md-sys-color-on-surface-variant);
}

.target-chip.role-owner {
  background: color-mix(in srgb, var(--md-sys-color-primary) 14%, transparent);
  color: var(--md-sys-color-primary);
}

.modal-slide-enter-active,
.modal-slide-leave-active {
  transition: opacity 0.25s ease;
}

.modal-slide-enter-active .forward-modal,
.modal-slide-leave-active .forward-modal {
  transition: transform 0.25s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.25s ease;
}

.modal-slide-enter-from,
.modal-slide-leave-to {
  opacity: 0;
}

.modal-slide-enter-from .forward-modal {
  transform: translateY(40px) scale(0.96);
  opacity: 0;
}

.modal-slide-leave-to .forward-modal {
  transform: translateY(16px) scale(0.98);
  opacity: 0;
}

@media (max-width: 640px) {
  .forward-modal-overlay {
    padding: 0;
  }

  .forward-modal {
    width: 100%;
    max-height: 92dvh;
    border-radius: 24px 24px 0 0;
  }
}
</style>
