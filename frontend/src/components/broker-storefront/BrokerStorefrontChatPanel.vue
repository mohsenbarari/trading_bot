<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Image as ImageIcon, Paperclip, Send, X } from 'lucide-vue-next'
import {
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppFormField,
  AppLoadingState,
  AppResponsiveDialog,
  AppStatusBadge,
  AppTextarea,
} from '../ui'
import {
  fetchAuthenticatedMediaBlobUrl,
  getBrokerChatMessages,
  getBrokerChatThreads,
  getBrokerReceiptUrl,
  sendBrokerChatMessage,
  type BrokerChatMessage,
  type BrokerChatThread,
} from '../../services/brokerStorefrontApi'

const props = withDefaults(
  defineProps<{
    initialCustomerId?: number | null
    initialCustomerName?: string | null
    initialCustomerMobile?: string | null
    incomingMessage?: BrokerChatMessage | null
    reconnectVersion?: number
  }>(),
  {
    reconnectVersion: 0,
  },
)

const emit = defineEmits<{
  'unread-changed': [count: number]
  'opened-customer-handled': []
  'active-customer-change': [customerId: number | null]
}>()

const MAX_RECEIPT_BYTES = 8 * 1024 * 1024
const RECEIPT_TYPES = ['image/png', 'image/jpeg', 'image/webp']
const CHAT_POLL_INTERVAL_MS = 4000

const threads = ref<BrokerChatThread[]>([])
const threadsLoading = ref(false)
const threadsError = ref<string | null>(null)

const activeCustomerId = ref<number | null>(null)
const fallbackCustomer = ref<{ id: number; name: string; mobile: string } | null>(null)
const messages = ref<BrokerChatMessage[]>([])
const messagesLoading = ref(false)
const messagesError = ref<string | null>(null)

const replyText = ref('')
const replyFile = ref<File | null>(null)
const chatEndRef = ref<HTMLElement | null>(null)
const replyFileName = ref('')
const replyError = ref<string | null>(null)
const replyNotice = ref<string | null>(null)
const sending = ref(false)
const receiptInputRef = ref<HTMLInputElement | null>(null)

const receiptUrls = ref<Record<string, string>>({})
const receiptDialogOpen = ref(false)
const activeReceiptUrl = ref<string | null>(null)

let threadsController: AbortController | null = null
let messagesController: AbortController | null = null
let pollTimer: ReturnType<typeof setInterval> | null = null
let pollController: AbortController | null = null
let pollInFlight = false
const receiptControllers = new Set<AbortController>()
let isUnmounted = false

const createdObjectUrls = new Set<string>()

const totalUnread = computed(() =>
  threads.value.reduce((sum, thread) => sum + Math.max(0, thread.unread_count), 0),
)

const sortedThreads = computed(() =>
  [...threads.value].sort((left, right) => {
    const leftTime = left.last_message_at ? new Date(left.last_message_at).getTime() : 0
    const rightTime = right.last_message_at ? new Date(right.last_message_at).getTime() : 0
    return rightTime - leftTime
  }),
)

const activeThread = computed(() =>
  threads.value.find((thread) => thread.customer_id === activeCustomerId.value) ?? null,
)

const activeCustomerName = computed(() => {
  if (activeThread.value) return activeThread.value.customer_name
  if (activeCustomerId.value && fallbackCustomer.value?.id === activeCustomerId.value) {
    return fallbackCustomer.value.name
  }
  return activeCustomerId.value ? `مشتری #${activeCustomerId.value}` : ''
})

const activeCustomerMobile = computed(() => {
  if (activeThread.value?.mobile_number) return activeThread.value.mobile_number
  if (activeCustomerId.value && fallbackCustomer.value?.id === activeCustomerId.value) {
    return fallbackCustomer.value.mobile
  }
  return ''
})

const sortedMessages = computed(() => [...messages.value].sort((left, right) => left.id - right.id))

const newestMessageId = computed(() => {
  const list = sortedMessages.value
  return list.length ? list[list.length - 1].id : 0
})

watch(newestMessageId, (nextId, previousId) => {
  if (nextId <= previousId) return
  void nextTick(() => {
    chatEndRef.value?.scrollIntoView?.({ behavior: 'smooth', block: 'end' })
  })
})

function emitUnread() {
  emit('unread-changed', totalUnread.value)
}

function threadPreview(thread: BrokerChatThread): string {
  if (thread.last_message_text) return thread.last_message_text
  if (thread.has_receipt) return '📎 رسید واریزی'
  return 'بدون پیام'
}

function formatDateTime(value: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  try {
    return new Intl.DateTimeFormat('fa-IR', {
      dateStyle: 'short',
      timeStyle: 'short',
    }).format(date)
  } catch {
    return ''
  }
}

function receiptUrl(receiptFileId: string): string | null {
  return receiptUrls.value[receiptFileId] ?? null
}

async function loadThreads() {
  threadsController?.abort()
  const controller = new AbortController()
  threadsController = controller
  threadsLoading.value = true
  threadsError.value = null
  try {
    const result = await getBrokerChatThreads(controller.signal)
    if (controller.signal.aborted) return
    threads.value = result
    emitUnread()
  } catch (caught) {
    if (controller.signal.aborted) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    threadsError.value =
      caught instanceof Error && caught.message ? caught.message : 'دریافت گفتگوها ممکن نشد.'
  } finally {
    if (threadsController === controller) threadsController = null
    if (!controller.signal.aborted) threadsLoading.value = false
  }
}

async function loadReceiptImages(list: BrokerChatMessage[]) {
  const controller = new AbortController()
  receiptControllers.add(controller)
  try {
    for (const message of list) {
      if (isUnmounted || controller.signal.aborted) break
      const receiptFileId = message.receipt_file_id
      if (!receiptFileId || receiptUrls.value[receiptFileId]) continue
      try {
        const url = await fetchAuthenticatedMediaBlobUrl(
          getBrokerReceiptUrl(receiptFileId),
          controller.signal,
        )
        if (isUnmounted || controller.signal.aborted) {
          URL.revokeObjectURL(url)
          continue
        }
        createdObjectUrls.add(url)
        receiptUrls.value = { ...receiptUrls.value, [receiptFileId]: url }
      } catch {
        // A missing/invalid receipt must never block the rest of the thread.
      }
    }
  } finally {
    receiptControllers.delete(controller)
  }
}

async function openThread(customerId: number) {
  pollController?.abort()
  messagesController?.abort()
  for (const controller of receiptControllers) {
    controller.abort()
  }
  receiptControllers.clear()
  activeCustomerId.value = customerId
  emit('active-customer-change', customerId)
  messages.value = []
  messagesError.value = null
  replyError.value = null
  replyNotice.value = null
  const controller = new AbortController()
  messagesController = controller
  messagesLoading.value = true
  try {
    const result = await getBrokerChatMessages(customerId, {}, controller.signal)
    if (controller.signal.aborted) return
    messages.value = [...result].sort((left, right) => left.id - right.id)
    await loadReceiptImages(messages.value)
    const thread = threads.value.find((row) => row.customer_id === customerId)
    if (thread && thread.unread_count > 0) {
      threads.value = threads.value.map((row) =>
        row.customer_id === customerId ? { ...row, unread_count: 0 } : row,
      )
      emitUnread()
    }
  } catch (caught) {
    if (controller.signal.aborted) return
    if (caught instanceof Error && caught.name === 'AbortError') return
    messagesError.value =
      caught instanceof Error && caught.message ? caught.message : 'دریافت پیام‌ها ممکن نشد.'
  } finally {
    if (messagesController === controller) messagesController = null
    if (!controller.signal.aborted) messagesLoading.value = false
  }
}

async function pollChatSilently() {
  if (
    isUnmounted ||
    document.visibilityState !== 'visible' ||
    pollInFlight ||
    threadsLoading.value ||
    messagesLoading.value
  ) {
    return
  }
  pollInFlight = true
  pollController = new AbortController()
  const controller = pollController
  const signal = controller.signal
  const activeId = activeCustomerId.value
  try {
    const nextThreads = await getBrokerChatThreads(signal)
    if (signal.aborted || isUnmounted) return
    const currentActiveId = activeCustomerId.value
    threads.value = nextThreads.map((thread) =>
      thread.customer_id === currentActiveId ? { ...thread, unread_count: 0 } : thread,
    )
    emitUnread()
    if (activeId !== null && activeCustomerId.value === activeId) {
      const result = await getBrokerChatMessages(activeId, {}, signal)
      if (signal.aborted || isUnmounted) return
      if (activeCustomerId.value !== activeId) return
      const knownIds = new Set(messages.value.map((row) => row.id))
      const newlyAdded = result.filter((row) => !knownIds.has(row.id))
      if (newlyAdded.length > 0) {
        messages.value = [...messages.value, ...newlyAdded].sort(
          (left, right) => left.id - right.id,
        )
        if (newlyAdded.some((row) => row.receipt_file_id)) {
          void loadReceiptImages(newlyAdded)
        }
      }
    }
  } catch {
    // Transient polling failures must not disrupt the open conversation.
  } finally {
    if (pollController === controller) pollController = null
    pollInFlight = false
  }
}

function handleVisibilityChange() {
  if (document.visibilityState === 'visible') {
    void pollChatSilently()
  }
}

watch(
  () => props.reconnectVersion,
  () => {
    void pollChatSilently()
  },
)

function handleInitialCustomer() {
  const customerId = props.initialCustomerId
  if (!customerId) return
  if (props.initialCustomerName || props.initialCustomerMobile) {
    fallbackCustomer.value = {
      id: customerId,
      name: props.initialCustomerName || `مشتری #${customerId}`,
      mobile: props.initialCustomerMobile || '',
    }
  }
  void openThread(customerId).finally(() => {
    emit('opened-customer-handled')
  })
}

watch(
  () => props.initialCustomerId,
  () => handleInitialCustomer(),
)

onMounted(async () => {
  document.addEventListener('visibilitychange', handleVisibilityChange)
  pollTimer = setInterval(() => {
    void pollChatSilently()
  }, CHAT_POLL_INTERVAL_MS)
  await loadThreads()
  handleInitialCustomer()
})

onBeforeUnmount(() => {
  isUnmounted = true
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  pollController?.abort()
  pollController = null
  pollInFlight = false
  threadsController?.abort()
  messagesController?.abort()
  for (const controller of receiptControllers) {
    controller.abort()
  }
  receiptControllers.clear()
  threadsController = null
  messagesController = null
  emit('active-customer-change', null)
  for (const url of createdObjectUrls) {
    URL.revokeObjectURL(url)
  }
  createdObjectUrls.clear()
})

watch(
  () => props.incomingMessage,
  (message) => {
    if (!message) return
    const customerId = message.broker_customer_id
    const isCustomerMessage = message.sender_role === 'customer'
    const existingThread = threads.value.find((row) => row.customer_id === customerId)
    if (activeCustomerId.value === customerId) {
      if (!messages.value.some((row) => row.id === message.id)) {
        messages.value = [...messages.value, message].sort((left, right) => left.id - right.id)
      }
      if (existingThread) {
        threads.value = threads.value.map((row) =>
          row.customer_id === customerId
            ? {
                ...row,
                unread_count: 0,
                last_message_text: message.text ?? row.last_message_text,
                has_receipt: Boolean(message.receipt_file_id) || row.has_receipt,
                last_message_at: message.created_at ?? row.last_message_at,
              }
            : row,
        )
      } else {
        void loadThreads()
      }
      void loadReceiptImages([message])
      return
    }
    if (existingThread) {
      threads.value = threads.value.map((row) =>
        row.customer_id === customerId
          ? {
              ...row,
              unread_count: row.unread_count + (isCustomerMessage ? 1 : 0),
              last_message_text: message.text ?? row.last_message_text,
              has_receipt: Boolean(message.receipt_file_id) || row.has_receipt,
              last_message_at: message.created_at ?? row.last_message_at,
            }
          : row,
      )
      if (isCustomerMessage) emitUnread()
      return
    }
    void loadThreads()
  },
)

function clearReceiptInput() {
  if (receiptInputRef.value) {
    receiptInputRef.value.value = ''
  }
}

function handleReceiptFile(event: Event) {
  replyError.value = null
  replyNotice.value = null
  const file = (event.target as HTMLInputElement).files?.[0] ?? null
  replyFile.value = null
  replyFileName.value = ''
  if (!file) return
  if (!RECEIPT_TYPES.includes(file.type)) {
    replyError.value = 'فقط تصویر PNG، JPEG یا WebP برای رسید مجاز است.'
    clearReceiptInput()
    return
  }
  if (file.size > MAX_RECEIPT_BYTES) {
    replyError.value = 'حجم فایل رسید نباید بیشتر از ۸ مگابایت باشد.'
    clearReceiptInput()
    return
  }
  replyFile.value = file
  replyFileName.value = file.name
}

function clearReceiptFile() {
  replyFile.value = null
  replyFileName.value = ''
  clearReceiptInput()
}

async function sendReply() {
  const customerId = activeCustomerId.value
  if (!customerId || sending.value) return
  const text = replyText.value
  if (text.includes('<') || text.includes('>')) {
    replyError.value = 'استفاده از کاراکترهای < و > در متن پیام مجاز نیست.'
    return
  }
  if (text.length > 1000) {
    replyError.value = 'حداکثر طول پیام ۱۰۰۰ کاراکتر است.'
    return
  }
  if (!text.trim() && !replyFile.value) {
    replyError.value = 'متن پیام یا تصویر رسید را وارد کنید.'
    return
  }
  sending.value = true
  replyError.value = null
  replyNotice.value = null
  try {
    const message = await sendBrokerChatMessage(customerId, {
      text: text.trim() ? text.trim() : null,
      receipt: replyFile.value,
    })
    if (!messages.value.some((row) => row.id === message.id)) {
      messages.value = [...messages.value, message].sort((left, right) => left.id - right.id)
    }
    await loadReceiptImages([message])
    if (threads.value.some((row) => row.customer_id === customerId)) {
      threads.value = threads.value.map((row) =>
        row.customer_id === customerId
          ? {
              ...row,
              last_message_text: message.text ?? row.last_message_text,
              has_receipt: Boolean(message.receipt_file_id) || row.has_receipt,
              last_message_at: message.created_at ?? row.last_message_at,
            }
          : row,
      )
    } else {
      void loadThreads()
    }
    replyText.value = ''
    clearReceiptFile()
    replyNotice.value = 'پیام ارسال شد.'
  } catch (caught) {
    replyError.value =
      caught instanceof Error && caught.message ? caught.message : 'ارسال پیام ممکن نشد.'
  } finally {
    sending.value = false
  }
}

function openReceiptPreview(url: string) {
  activeReceiptUrl.value = url
  receiptDialogOpen.value = true
}

function closeReceiptPreview() {
  receiptDialogOpen.value = false
  activeReceiptUrl.value = null
}
</script>


<template>
  <section class="broker-chat" data-testid="chat-panel">
    <div class="broker-chat__threads">
      <h3 class="broker-chat__heading">گفتگوها</h3>
      <AppLoadingState v-if="threadsLoading && !threads.length" label="در حال دریافت گفتگوها" />
      <AppErrorState
        v-else-if="threadsError"
        title="دریافت گفتگوها ممکن نشد"
        :message="threadsError"
      >
        <template #actions>
          <AppButton type="button" @click="loadThreads">تلاش دوباره</AppButton>
        </template>
      </AppErrorState>
      <AppEmptyState
        v-else-if="!sortedThreads.length"
        title="هنوز گفتگویی وجود ندارد"
        message="پیام‌ها و رسیدهای واریز مشتریان در همین بخش نمایش داده می‌شوند."
        tone="info"
      />
      <ul v-else class="broker-chat__thread-list" data-testid="chat-thread-list">
        <li v-for="thread in sortedThreads" :key="thread.customer_id">
          <button
            type="button"
            class="broker-chat__thread"
            :class="{ 'is-active': thread.customer_id === activeCustomerId }"
            data-testid="chat-thread"
            :data-customer-id="thread.customer_id"
            @click="openThread(thread.customer_id)"
          >
            <span class="broker-chat__thread-main">
              <strong>{{ thread.customer_name }}</strong>
              <span v-if="thread.mobile_number" dir="ltr">{{ thread.mobile_number }}</span>
              <span class="broker-chat__thread-preview">{{ threadPreview(thread) }}</span>
            </span>
            <span class="broker-chat__thread-side">
              <AppStatusBadge
                v-if="thread.unread_count > 0"
                tone="primary"
                data-testid="chat-thread-unread"
              >
                {{ thread.unread_count.toLocaleString('fa-IR') }}
              </AppStatusBadge>
              <span v-if="formatDateTime(thread.last_message_at)" class="broker-chat__thread-time">
                {{ formatDateTime(thread.last_message_at) }}
              </span>
            </span>
          </button>
        </li>
      </ul>
    </div>

    <div class="broker-chat__thread-panel">
      <template v-if="activeCustomerId">
        <header class="broker-chat__thread-header">
          <strong>{{ activeCustomerName }}</strong>
          <span v-if="activeCustomerMobile" dir="ltr">{{ activeCustomerMobile }}</span>
        </header>

        <AppLoadingState v-if="messagesLoading" label="در حال دریافت پیام‌ها" />
        <AppErrorState
          v-else-if="messagesError"
          title="دریافت پیام‌ها ممکن نشد"
          :message="messagesError"
        >
          <template #actions>
            <AppButton type="button" @click="openThread(activeCustomerId)">تلاش دوباره</AppButton>
          </template>
        </AppErrorState>
        <AppEmptyState
          v-else-if="!sortedMessages.length"
          title="هنوز پیامی در این گفتگو نیست"
          message="نخستین پیام یا رسید را از فرم پایین ارسال کنید."
          tone="info"
        />

        <ul v-else class="broker-chat__messages" data-testid="chat-messages">
          <li
            v-for="message in sortedMessages"
            :key="message.id"
            class="broker-chat__message"
            :class="`broker-chat__message--${message.sender_role}`"
            data-testid="chat-message"
          >
            <p v-if="message.text" class="broker-chat__message-text">{{ message.text }}</p>
            <div v-if="message.receipt_file_id" class="broker-chat__receipt">
              <button
                v-if="receiptUrl(message.receipt_file_id)"
                type="button"
                class="broker-chat__receipt-thumb"
                data-testid="chat-receipt-thumb"
                aria-label="نمایش کامل رسید"
                @click="openReceiptPreview(receiptUrl(message.receipt_file_id)!)"
              >
                <img
                  :src="receiptUrl(message.receipt_file_id)!"
                  alt="رسید واریزی مشتری"
                  loading="lazy"
                />
              </button>
              <span v-else class="broker-chat__receipt-loading" data-testid="chat-receipt-loading">
                <ImageIcon :size="16" aria-hidden="true" />
                در حال دریافت رسید...
              </span>
              <button
                v-if="receiptUrl(message.receipt_file_id)"
                type="button"
                class="broker-chat__receipt-open"
                data-testid="chat-receipt-open"
                @click="openReceiptPreview(receiptUrl(message.receipt_file_id)!)"
              >
                مشاهده اصل رسید
              </button>
            </div>
            <span class="broker-chat__message-time">{{ formatDateTime(message.created_at) }}</span>
          </li>
          <li ref="chatEndRef" aria-hidden="true" class="broker-chat__end-anchor"></li>
        </ul>


        <div class="broker-chat__reply">
          <AppFormField
            label="پاسخ به مشتری"
            hint="حداکثر ۱۰۰۰ کاراکتر؛ کاراکترهای < و > مجاز نیست."
          >
            <AppTextarea v-model="replyText" rows="3" maxlength="1000" data-testid="chat-reply" />
          </AppFormField>
          <div class="broker-chat__reply-actions">
            <label class="broker-chat__file-label">
              <Paperclip :size="16" aria-hidden="true" />
              <span>افزودن رسید</span>
              <input
                ref="receiptInputRef"
                type="file"
                accept="image/png,image/jpeg,image/webp"
                data-testid="chat-receipt-file"
                @change="handleReceiptFile"
              />
            </label>
            <span v-if="replyFileName" class="broker-chat__file-chip" dir="ltr">
              {{ replyFileName }}
              <button
                type="button"
                class="broker-chat__file-clear"
                aria-label="حذف فایل انتخاب‌شده"
                data-testid="chat-receipt-clear"
                @click="clearReceiptFile"
              >
                <X :size="14" aria-hidden="true" />
              </button>
            </span>
            <AppButton type="button" :loading="sending" data-testid="chat-send" @click="sendReply">
              <template #icon><Send :size="16" /></template>
              ارسال
            </AppButton>
          </div>
          <p v-if="replyError" class="broker-chat__error" role="alert" data-testid="chat-error">
            {{ replyError }}
          </p>
          <p v-else-if="replyNotice" class="broker-chat__notice" role="status">
            {{ replyNotice }}
          </p>
        </div>
      </template>
      <AppEmptyState
        v-else
        title="یک گفتگو را انتخاب کنید"
        message="برای مشاهده پیام‌ها و رسیدهای واریز، یکی از گفتگوهای فهرست را باز کنید."
        tone="info"
      />
    </div>

    <AppResponsiveDialog
      :open="receiptDialogOpen"
      title="رسید واریزی"
      @close="closeReceiptPreview"
    >
      <img
        v-if="activeReceiptUrl"
        :src="activeReceiptUrl"
        alt="رسید واریزی در اندازه کامل"
        class="broker-chat__receipt-full"
        data-testid="chat-receipt-dialog"
      />
    </AppResponsiveDialog>
  </section>
</template>


<style scoped>
.broker-chat {
  display: grid;
  grid-template-columns: minmax(0, 280px) minmax(0, 1fr);
  gap: 1rem;
  min-width: 0;
}

@media (max-width: 767px) {
  .broker-chat {
    grid-template-columns: minmax(0, 1fr);
  }
}

.broker-chat__threads,
.broker-chat__thread-panel {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.75rem;
  padding: 0.9rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
}

.broker-chat__heading {
  margin: 0;
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-title-small-size);
}

.broker-chat__thread-list {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-chat__thread {
  display: flex;
  inline-size: 100%;
  min-height: 48px;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  padding: 0.55rem 0.65rem;
  border: 1px solid transparent;
  border-radius: var(--md-sys-shape-corner-medium);
  background: transparent;
  color: inherit;
  cursor: pointer;
  text-align: start;
}

.broker-chat__thread.is-active {
  border-color: var(--md-sys-color-primary);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.broker-chat__thread-main {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0.15rem;
}

.broker-chat__thread-main span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-chat__thread-preview {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-inline-size: 200px;
}

.broker-chat__thread-side {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 0.25rem;
}

.broker-chat__thread-time {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
}

.broker-chat__thread-header {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.5rem;
  padding-block-end: 0.5rem;
  border-block-end: 1px solid var(--md-sys-color-outline-variant);
}

.broker-chat__thread-header span {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-chat__messages {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.broker-chat__message {
  display: flex;
  max-inline-size: 85%;
  flex-direction: column;
  gap: 0.35rem;
  padding: 0.6rem 0.75rem;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-high);
}

.broker-chat__end-anchor {
  list-style: none;
  height: 1px;
  padding: 0;
  margin: 0;
}

.broker-chat__message--broker {
  align-self: flex-start;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.broker-chat__message--customer {
  align-self: flex-end;
}

.broker-chat__message-text {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-chat__message-time {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-small-size);
}

.broker-chat__receipt {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
}

.broker-chat__receipt-thumb {
  display: inline-flex;
  max-inline-size: 200px;
  padding: 0;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  overflow: hidden;
  background: transparent;
  cursor: pointer;
}

.broker-chat__receipt-thumb img {
  inline-size: 100%;
  block-size: auto;
  max-block-size: 200px;
  object-fit: contain;
}

.broker-chat__receipt-loading {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-body-small-size);
}

.broker-chat__receipt-open {
  min-height: 48px;
  border: none;
  background: transparent;
  color: var(--md-sys-color-primary);
  cursor: pointer;
  font-size: var(--md-sys-typescale-label-large-size);
  text-align: start;
}


.broker-chat__reply {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  margin-block-start: auto;
}

.broker-chat__reply-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.broker-chat__file-label {
  display: inline-flex;
  min-height: 48px;
  align-items: center;
  gap: 0.35rem;
  padding: 0.4rem 0.8rem;
  border: 1px dashed var(--md-sys-color-outline);
  border-radius: var(--md-sys-shape-corner-medium);
  color: var(--md-sys-color-primary);
  cursor: pointer;
  font-size: var(--md-sys-typescale-label-large-size);
}

.broker-chat__file-label input {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

.broker-chat__file-label:focus-within {
  outline: 3px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.broker-chat__file-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.3rem 0.55rem;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
  font-size: var(--md-sys-typescale-label-medium-size);
  overflow-wrap: anywhere;
}

.broker-chat__file-clear {
  display: inline-flex;
  inline-size: 32px;
  block-size: 32px;
  align-items: center;
  justify-content: center;
  border: none;
  border-radius: var(--md-sys-shape-corner-full);
  background: transparent;
  color: inherit;
  cursor: pointer;
}

.broker-chat__error {
  margin: 0;
  color: var(--md-sys-color-error);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-chat__notice {
  margin: 0;
  color: var(--md-ext-color-success);
  font-size: var(--md-sys-typescale-body-medium-size);
}

.broker-chat__receipt-full {
  max-inline-size: 100%;
  block-size: auto;
  border-radius: var(--md-sys-shape-corner-medium);
}
</style>

