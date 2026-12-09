<template>
  <div class="share-receive-root" role="main">
    <h1 class="sr-only">دریافت اشتراک</h1>
    <!-- Loading / error states (rare; modal takes over on success) -->
    <div v-if="loading" class="state-overlay">
      <AppLoadingState label="در حال آماده‌سازی" />
    </div>

    <div v-else-if="errorMsg" class="state-overlay error">
      <AppErrorState title="اشتراک‌گذاری آماده نشد" :message="errorMsg">
        <template #actions>
          <AppButton @click="goHome">بازگشت به خانه</AppButton>
        </template>
      </AppErrorState>
    </div>

    <!-- Sending progress overlay -->
    <div v-else-if="sending" class="state-overlay">
      <AppLoadingState :label="`در حال ارسال (${sentCount}/${totalSendCount})`" />
      <ul v-if="sendErrors.length" class="errors-list">
        <li v-for="(e, i) in sendErrors" :key="i">{{ e }}</li>
      </ul>
    </div>

    <!-- Final result (only shown briefly on errors before redirect) -->
    <div v-else-if="sendDone" class="state-overlay">
      <p v-if="sendErrors.length">
        ارسال با {{ sendErrors.length }} خطا انجام شد
      </p>
      <p v-else>ارسال انجام شد</p>
      <ul v-if="sendErrors.length" class="errors-list">
        <li v-for="(e, i) in sendErrors" :key="i">{{ e }}</li>
      </ul>
      <AppButton @click="goHome">بازگشت</AppButton>
    </div>

    <!-- Main UI: full-screen messenger-like target picker -->
    <ChatForwardModal
      v-else
      :showForwardModal="true"
      :sortedConversations="conversations"
      :includeChannels="true"
      :includeGroups="true"
      @close="handleClose"
      @forward-to="handleTargetsPicked"
    >
      <template #preview>
        <section class="share-preview" data-test="share-preview" aria-label="محتوای آماده اشتراک‌گذاری">
          <header class="share-preview-header">
            <span class="share-preview-title">محتوای آماده اشتراک‌گذاری</span>
            <span v-if="sharePreviews.length > 0" class="share-preview-count">
              {{ sharePreviews.length }} فایل
            </span>
          </header>

          <div v-if="sharePreviews.length > 0" class="share-preview-strip">
            <article
              v-for="preview in sharePreviews"
              :key="preview.key"
              class="share-preview-file"
            >
              <img
                v-if="preview.thumbnailUrl"
                :src="preview.thumbnailUrl"
                :alt="preview.name"
                class="share-preview-thumb"
              />
              <span v-else class="share-preview-doc" aria-hidden="true">
                <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                  <polyline points="14 2 14 8 20 8"></polyline>
                </svg>
              </span>
              <span class="share-preview-file-copy">
                <span class="share-preview-file-name">{{ preview.name }}</span>
                <span class="share-preview-file-size">{{ preview.sizeLabel }}</span>
              </span>
            </article>
          </div>

          <textarea
            v-model="editableCaption"
            class="share-caption-input"
            data-test="share-caption-input"
            aria-label="متن یا توضیح پیام"
            placeholder="توضیح دلخواه اضافه کنید..."
            rows="2"
          />
        </section>
      </template>
    </ChatForwardModal>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiFetchJson } from '../utils/auth'
import { readSharedPayload, deleteSharedPayload, type SharedPayload, type SharedFileEntry } from '../utils/shareTargetStore'
import AppButton from '../components/ui/AppButton.vue'
import AppErrorState from '../components/ui/AppErrorState.vue'
import AppLoadingState from '../components/ui/AppLoadingState.vue'
import ChatForwardModal from '../components/chat/ChatForwardModal.vue'
import type { ChatForwardTarget, Conversation, Message } from '../types/chat'
import {
  buildChatSendBody,
  buildChatSendEndpoint,
  isNamedRoomKind,
  resolveRoomConversationKey,
} from '../utils/chatRoomRouting'

const route = useRoute()
const router = useRouter()

const loading = ref(true)
const errorMsg = ref('')
const payloadKey = ref('')
const files = ref<SharedFileEntry[]>([])
const sharedTitle = ref('')
const sharedText = ref('')
const sharedUrl = ref('')

const conversations = ref<Conversation[]>([])

const sending = ref(false)
const sendDone = ref(false)
const sentCount = ref(0)
const sendErrors = ref<string[]>([])

const mergedText = computed(() => {
  const parts: string[] = []
  if (sharedTitle.value) parts.push(sharedTitle.value)
  if (sharedText.value) parts.push(sharedText.value)
  if (sharedUrl.value) parts.push(sharedUrl.value)
  return parts.join('\n').trim()
})

type SharePreviewFile = {
  key: string
  name: string
  sizeLabel: string
  thumbnailUrl: string
}

const editableCaption = ref('')
const sharePreviews = ref<SharePreviewFile[]>([])
const createdObjectUrls: string[] = []

const outgoingText = computed(() => editableCaption.value.trim())

const totalSendCount = ref(0)

function formatFileSize(size: number) {
  const bytes = Number(size) || 0
  if (bytes < 1024) return `${bytes} بایت`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} کیلوبایت`
  return `${(bytes / (1024 * 1024)).toFixed(1)} مگابایت`
}

function releaseObjectUrls() {
  while (createdObjectUrls.length > 0) {
    const url = createdObjectUrls.pop()
    if (!url) continue
    try {
      URL.revokeObjectURL(url)
    } catch {
      // Revoking is best-effort; a stale URL must never break unmount.
    }
  }
}

function buildSharePreviews(entries: SharedFileEntry[]) {
  releaseObjectUrls()
  const canCreateObjectUrl = typeof URL?.createObjectURL === 'function'
  sharePreviews.value = entries.map((entry, index) => {
    const isImage = (entry.type || '').startsWith('image/')
    let thumbnailUrl = ''
    if (isImage && canCreateObjectUrl) {
      try {
        thumbnailUrl = URL.createObjectURL(entry.blob)
        createdObjectUrls.push(thumbnailUrl)
      } catch {
        thumbnailUrl = ''
      }
    }
    return {
      key: `${index}-${entry.name}`,
      name: entry.name,
      sizeLabel: formatFileSize(entry.size),
      thumbnailUrl,
    }
  })
}

async function loadConversations() {
  try {
    // Backend returns conversations already sorted by last_message_at desc,
    // matching the messenger conversation list ordering exactly.
    const data = await apiFetchJson('/api/chat/conversations') as Conversation[]
    conversations.value = Array.isArray(data) ? data : []
  } catch {
    conversations.value = []
  }
}

onMounted(async () => {
  loading.value = true
  try {
    if (route.query.share_error) {
      errorMsg.value = 'دریافت محتوای اشتراک‌گذاری شده با خطا مواجه شد.'
      return
    }
    const key = (route.query.share_key as string) || ''
    if (!key) {
      errorMsg.value = 'لینک اشتراک‌گذاری نامعتبر است.'
      return
    }
    payloadKey.value = key
    const payload: SharedPayload | null = await readSharedPayload(key)
    if (!payload) {
      errorMsg.value = 'محتوای اشتراک‌گذاری یافت نشد یا منقضی شده است.'
      return
    }
    sharedTitle.value = payload.title || ''
    sharedText.value = payload.text || ''
    sharedUrl.value = payload.url || ''
    files.value = payload.files || []
    if (files.value.length === 0 && !mergedText.value) {
      errorMsg.value = 'محتوایی برای اشتراک‌گذاری دریافت نشد.'
      return
    }
    editableCaption.value = mergedText.value
    buildSharePreviews(files.value)
    await loadConversations()
  } finally {
    loading.value = false
  }
})

onBeforeUnmount(() => {
  releaseObjectUrls()
})

function handleClose() {
  // User cancelled the picker → go back without sending.
  if (payloadKey.value) {
    void deleteSharedPayload(payloadKey.value)
  }
  if (window.history.length > 1) router.back()
  else router.replace('/')
}

function inferMessageType(mime: string): 'image' | 'video' | 'voice' | 'document' {
  if ((mime || '').startsWith('image/')) return 'image'
  if ((mime || '').startsWith('video/')) return 'video'
  if ((mime || '').startsWith('audio/')) return 'voice'
  return 'document'
}

async function uploadOne(file: SharedFileEntry): Promise<{ file_id: string, file_name: string, mime_type: string, size: number } | null> {
  const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
  const token = localStorage.getItem('auth_token') || ''
  const fd = new FormData()
  fd.append('file', file.blob, file.name)
  try {
    const resp = await fetch(`${baseUrl}/api/chat/upload-media`, {
      method: 'POST',
      headers: token ? { 'Authorization': `Bearer ${token}` } : {},
      body: fd,
    })
    if (!resp.ok) return null
    return await resp.json()
  } catch {
    return null
  }
}

function getTargetChatQueryId(target: ChatForwardTarget) {
  if (isNamedRoomKind(target.kind)) {
    return resolveRoomConversationKey(target.kind, target.id) ?? target.id
  }
  return target.id
}

async function sendMessageRaw(target: ChatForwardTarget, type: Message['message_type'], content: string) {
  const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
  const token = localStorage.getItem('auth_token') || ''
  const conversationKey = getTargetChatQueryId(target)
  const endpoint = `${baseUrl}/api${buildChatSendEndpoint(conversationKey)}`
  const body = buildChatSendBody(conversationKey, {
    content,
    message_type: type,
  })

  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
  })
  if (!resp.ok) throw new Error(`send failed (${resp.status})`)
  return resp.json()
}

async function handleTargetsPicked(targets: ChatForwardTarget[]) {
  if (!Array.isArray(targets) || targets.length === 0) return

  const perTarget = files.value.length + (outgoingText.value ? 1 : 0)
  totalSendCount.value = perTarget * targets.length

  sending.value = true
  sentCount.value = 0
  sendErrors.value = []
  sendDone.value = false

  // Upload files once, reuse file_ids across targets.
  const uploadedFiles: Array<{ src: SharedFileEntry, meta: { file_id: string, file_name: string, mime_type: string, size: number } }> = []
  for (const f of files.value) {
    const meta = await uploadOne(f)
    if (meta) {
      uploadedFiles.push({ src: f, meta })
    } else {
      sendErrors.value.push(`آپلود فایل ناموفق: ${f.name}`)
    }
  }

  for (const target of targets) {
    for (const { src, meta } of uploadedFiles) {
      try {
        const type = inferMessageType(src.type)
        const content = JSON.stringify({
          file_id: meta.file_id,
          file_name: meta.file_name || src.name,
          mime_type: meta.mime_type || src.type,
          size: meta.size || src.size,
        })
        await sendMessageRaw(target, type, content)
      } catch {
        sendErrors.value.push(`ارسال «${src.name}» به ${target.title} ناموفق`)
      } finally {
        sentCount.value++
      }
    }
    if (outgoingText.value) {
      try {
        await sendMessageRaw(target, 'text', outgoingText.value)
      } catch {
        sendErrors.value.push(`ارسال متن به ${target.title} ناموفق`)
      } finally {
        sentCount.value++
      }
    }
  }

  if (payloadKey.value) {
    void deleteSharedPayload(payloadKey.value)
  }

  sending.value = false
  sendDone.value = true

  // If no errors, redirect to last target's chat (single) or messenger home (multi).
  if (sendErrors.value.length === 0) {
    const first = targets[0]
    if (targets.length === 1 && first) {
      router.replace({ path: '/chat', query: { user_id: String(getTargetChatQueryId(first)) } })
    } else {
      router.replace({ path: '/chat' })
    }
  }
  // On errors, the result panel stays visible until user taps "بازگشت".
}

function goHome() { router.replace('/') }
</script>

<style scoped>
.share-receive-root {
  min-height: 100dvh;
  height: 100dvh;
  background: var(--messenger-surface-page);
  color: var(--md-sys-color-on-surface);
}
.state-overlay {
  position: fixed;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 14px;
  padding: calc(24px + env(safe-area-inset-top, 0px)) 24px calc(24px + env(safe-area-inset-bottom, 0px));
  text-align: center;
  background: var(--messenger-surface-page);
  color: var(--md-sys-color-on-surface);
  direction: rtl;
  z-index: 10;
}
.state-overlay.error { color: var(--md-sys-color-error); }
.errors-list {
  list-style: disc;
  padding-inline-start: 20px;
  font-size: 13px;
  color: var(--md-ext-color-warning);
  max-width: 320px;
}

/* ── Share preview card (injected into ChatForwardModal #preview) ───────── */
.share-preview {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin: 0 16px 4px;
  padding: 12px;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface);
  direction: rtl;
}

.share-preview-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.share-preview-title {
  font-size: 13px;
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
}

.share-preview-count {
  flex-shrink: 0;
  padding: 2px 8px;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: 11px;
  font-weight: 700;
  line-height: 1.6;
}

.share-preview-strip {
  display: flex;
  align-items: stretch;
  gap: 8px;
  overflow-x: auto;
  padding-bottom: 2px;
  overscroll-behavior-x: contain;
}

.share-preview-file {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  max-width: 200px;
  padding: 6px 8px;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
}

.share-preview-thumb {
  width: 36px;
  height: 36px;
  border-radius: var(--md-sys-shape-corner-small);
  object-fit: cover;
  flex-shrink: 0;
  background: var(--md-sys-color-surface-container-high);
}

.share-preview-doc {
  width: 36px;
  height: 36px;
  border-radius: var(--md-sys-shape-corner-small);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
}

.share-preview-file-copy {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.share-preview-file-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--md-sys-color-on-surface);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.share-preview-file-size {
  font-size: 11px;
  color: var(--md-sys-color-on-surface-variant);
}

.share-caption-input {
  width: 100%;
  min-height: var(--messenger-touch-target, 48px);
  padding: 8px 10px;
  box-sizing: border-box;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  font-family: inherit;
  font-size: 16px;
  line-height: 1.7;
  resize: vertical;
  direction: rtl;
}

.share-caption-input::placeholder {
  color: var(--md-sys-color-on-surface-variant);
}

.share-caption-input:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 60%, transparent);
  outline-offset: 1px;
  border-color: var(--md-sys-color-primary);
}

@media (prefers-reduced-motion: reduce) {
  .share-preview-strip {
    scroll-behavior: auto;
  }
}
</style>
