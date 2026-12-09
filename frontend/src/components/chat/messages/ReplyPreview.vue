<script setup lang="ts">
defineProps<{
  reply: {
    id: number
    sender_id: number
    content: string
    message_type: string
  }
  currentUserId: number | null
  selectedUserName: string
  isSent: boolean
}>()

defineEmits<{
  (event: 'scroll-to', messageId: number): void
}>()

function getReplyPreviewText(messageType: string, content: string) {
  if (messageType === 'image') return '🖼️ تصویر'
  if (messageType === 'video') return '📹 ویدیو'
  if (messageType === 'voice') return '🎤 پیام صوتی'
  if (messageType === 'sticker') return '😊 استیکر'
  if (messageType === 'location') return '📍 موقعیت'
  return content
}
</script>

<template>
  <button
    type="button"
    class="reply-context"
    :class="{ 'is-sent': isSent }"
    :aria-label="`رفتن به پیام نقل‌شده از ${reply.sender_id === currentUserId ? 'شما' : selectedUserName}`"
    @click.stop="$emit('scroll-to', reply.id)"
  >
    <div class="reply-content">
      <span class="reply-author">
        {{ reply.sender_id === currentUserId ? 'شما' : selectedUserName }}
      </span>
      <span class="reply-text">
        {{ getReplyPreviewText(reply.message_type, reply.content) }}
      </span>
    </div>
  </button>
</template>

<style scoped>
.reply-context {
  width: 100%;
  border-top: 0;
  border-bottom: 0;
  border-left: 0;
  border-right: 0;
  border-inline-start: 3px solid var(--md-sys-color-primary);
  color: inherit;
  font: inherit;
  text-align: right;
  background: color-mix(in srgb, var(--md-sys-color-primary) 10%, transparent);
  border-radius: 4px;
  padding: 4px 8px;
  margin-bottom: 6px;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  max-width: 100%;
  overflow: hidden;
}

.reply-context:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 42%, transparent);
  outline-offset: 2px;
}

.reply-context.is-sent {
  border-inline-start: 3px solid var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary));
  background: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 14%, transparent);
}

.reply-content {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.reply-author {
  font-size: 13px;
  font-weight: 500;
  color: var(--md-sys-color-primary);
}

.reply-context.is-sent .reply-author {
  color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary));
}

.reply-text {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.88;
  display: block;
  max-width: 100%;
}
</style>
