<script setup lang="ts">
import { type Conversation } from '../../types/chat'
import { formatIranDate, formatIranTime, isTodayInIran } from '../../utils/iranTime'
import CustomerNameWithBadge from '../CustomerNameWithBadge.vue'

const props = defineProps<{
  searchResults: any[]
  searchQuery: string
  conversations: Conversation[]
  currentUserId: number | null
}>()

const emit = defineEmits<{
  (e: 'select-result', msg: any): void
}>()

function formatTime(dateStr: string) {
  if (!dateStr) return ''
  const time = formatIranTime(dateStr)
  const isToday = isTodayInIran(dateStr)
  if (isToday) return time

  const dateStrJalali = formatIranDate(dateStr, { month: 'short', day: 'numeric' })
  return `${dateStrJalali} ${time}`
}

function getOtherUserInfo(msg: any) {
  const otherId = msg.sender_id === props.currentUserId ? msg.receiver_id : msg.sender_id
  const conv = props.conversations.find(c => c.other_user_id === otherId)
  if (conv) {
    return {
      name: conv.other_user_name,
      isDeleted: conv.other_user_is_deleted,
      isCustomer: conv.chat_role_kind === 'customer',
    }
  }
  const customerName = typeof msg.sender?.customer_management_name === 'string'
    ? msg.sender.customer_management_name.trim()
    : ''
  return {
      name: msg.sender_id === props.currentUserId
        ? 'ناشناس'
        : (customerName || msg.sender_name || msg.sender?.account_name || 'ناشناس'),
      isDeleted: false,
      isCustomer: Boolean(customerName),
  }
}

type HighlightedPart = { text: string; highlight: boolean }

/**
 * P0-1: splits a raw message body into plain-text segments and highlight
 * segments. Never builds an HTML string, so untrusted content can only ever be
 * rendered through Vue text interpolation (no HTML sink at all).
 */
function getHighlightedParts(text: string | undefined): HighlightedPart[] {
  if (!text) return []
  const query = props.searchQuery
  if (!query) return [{ text, highlight: false }]

  const escapedQuery = query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  if (!escapedQuery) return [{ text, highlight: false }]

  const regex = new RegExp(escapedQuery, 'gi')
  const parts: HighlightedPart[] = []
  let cursor = 0
  for (const match of text.matchAll(regex)) {
    const index = match.index ?? 0
    if (index > cursor) {
      parts.push({ text: text.slice(cursor, index), highlight: false })
    }
    if (match[0]) {
      parts.push({ text: match[0], highlight: true })
      cursor = index + match[0].length
    }
  }
  if (cursor < text.length) {
    parts.push({ text: text.slice(cursor), highlight: false })
  }
  return parts.length ? parts : [{ text, highlight: false }]
}
</script>

<template>
  <div class="conversations-list search-global-list">
    <!-- Header -->
    <div class="search-section-header" v-if="searchResults.length > 0">
       <span class="search-header-title">پیام‌ها</span>
    </div>

    <div v-if="searchResults.length === 0" class="empty-state">
      <span aria-hidden="true">🔍</span>
      <p>نتیجه‌ای یافت نشد</p>
    </div>

    <button
      v-for="msg in searchResults"
      :key="msg.id"
      type="button"
      :aria-label="`نمایش پیام از ${getOtherUserInfo(msg).name}`"
      class="conversation-item search-result-item"
      v-ripple
      @click="emit('select-result', msg)"
    >
      <div class="conv-avatar" aria-hidden="true">
        {{ getOtherUserInfo(msg).name.charAt(0) }}
      </div>
      <div class="conv-content">
        <div class="conv-header">
          <span class="conv-name">
            <CustomerNameWithBadge
              v-if="getOtherUserInfo(msg).isCustomer"
              :name="getOtherUserInfo(msg).name"
              compact
            />
            <template v-else>{{ getOtherUserInfo(msg).name }}</template>
            <span v-if="getOtherUserInfo(msg).isDeleted" class="deleted-badge-list">غیرفعال</span>
          </span>
          <span class="conv-time">
            {{ formatTime(msg.created_at) }}
          </span>
        </div>
        <div class="conv-preview">
          <template v-for="(part, index) in getHighlightedParts(msg.content)" :key="index">
            <mark v-if="part.highlight" class="s-highlight">{{ part.text }}</mark>
            <template v-else>{{ part.text }}</template>
          </template>
        </div>
      </div>
    </button>
  </div>
</template>

<style scoped>
.conversations-list {
  flex: 1;
  overflow-y: auto;
  /* .chat-view already owns env(safe-area-inset-top); clear ChatHeader before the first row. */
  padding-top: calc(var(--messenger-header-height, 56px) + 0.5rem);
  background: var(--messenger-surface-panel, var(--md-sys-color-surface-container-low));
}

.search-section-header {
  padding: 8px 16px;
  background: var(--messenger-surface-muted, var(--md-sys-color-surface-container));
  font-size: 13px;
  font-weight: 500;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
  border-bottom: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
}

.conversation-item {
  display: flex;
  width: 100%;
  min-height: 48px;
  padding-block: 0.5rem;
  padding-inline: 16px;
  align-items: center;
  border: 0;
  border-bottom: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
  cursor: pointer;
  background: var(--messenger-surface-panel, var(--md-sys-color-surface-container-low));
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  font: inherit;
  text-align: right;
  transition: background-color var(--messenger-motion-fast, 150ms)
    var(--md-sys-motion-easing-standard, ease);
}

.conversation-item:hover {
  background: var(--messenger-action-hover-bg, color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent));
}

.conversation-item:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 42%, transparent);
  outline-offset: -3px;
}

.conv-avatar {
  width: 50px;
  height: 50px;
  min-width: 50px;
  border-radius: 50%;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 20px;
  font-weight: 500;
  margin-left: 12px;
}

.conv-content {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
}

.conv-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 4px;
}

.conv-name {
  font-weight: 600;
  font-size: 16px;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  display: flex;
  align-items: center;
  gap: 6px;
}

.conv-time {
  font-size: 12px;
  color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant));
  white-space: nowrap;
}

.conv-preview {
  font-size: 14px;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* AA-safe search highlight (no HTML injection). */
.s-highlight {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-weight: 500;
  border-radius: var(--md-sys-shape-corner-extra-small);
  padding: 0 2px;
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
  font-size: 16px;
}

.empty-state span {
  font-size: 48px;
  margin-bottom: 16px;
  opacity: 0.8;
}

.deleted-badge-list {
  font-size: 10px;
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  padding: 2px 6px;
  border-radius: var(--md-sys-shape-corner-extra-small);
}

@media (prefers-reduced-motion: reduce) {
  .conversation-item {
    transition: none;
  }
}
</style>
