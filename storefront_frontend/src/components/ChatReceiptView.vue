<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ImagePlus, Loader2, Send, X } from 'lucide-vue-next'
import {
  formatDateTime,
  isValidStorefrontText,
  MAX_STOREFRONT_TEXT_LENGTH,
} from '../utils/format'
import {
  fetchAuthenticatedReceiptBlobUrl,
  sendChatMessage,
  StorefrontApiError,
  type StorefrontChatMessage,
  type StorefrontOrder,
} from '../services/storefrontApi'

const props = defineProps<{
  messages: StorefrontChatMessage[]
  relatedOrder: StorefrontOrder | null
  orderPublicIds?: Record<number, string>
  loadingOlder: boolean
  hasMore: boolean
  error: string
}>()

const emit = defineEmits<{
  (event: 'sent', message: StorefrontChatMessage): void
  (event: 'load-older'): void
  (event: 'clear-related-order'): void
}>()

const text = ref('')
const selectedFile = ref<File | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const sending = ref(false)
const errorMessage = ref('')
const fileError = ref('')
const lightboxUrl = ref<string | null>(null)
const chatEndRef = ref<HTMLElement | null>(null)
const receiptUrls = ref<Record<number, string>>({})
const receiptFailures = ref<Record<number, boolean>>({})
const controllers = new Map<number, AbortController>()
let unmounted = false

const ALLOWED_TYPES = ['image/png', 'image/jpeg', 'image/webp']
const MAX_RECEIPT_BYTES = 8 * 1024 * 1024

function orderBadgeLabel(orderId: number): string {
  const publicId = props.orderPublicIds?.[orderId]
  return publicId ? `سفارش ${publicId}` : `سفارش #${orderId}`
}

function clearSelectedFile(): void {
  selectedFile.value = null
  fileError.value = ''
  if (fileInput.value) fileInput.value.value = ''
}

function isCustomerMessage(message: StorefrontChatMessage): boolean {
  return message.sender_role === 'customer'
}

async function loadReceipt(message: StorefrontChatMessage): Promise<void> {
  const id = message.id
  const fileId = message.receipt_file_id
  if (id === null || id === undefined || !fileId) return
  if (receiptUrls.value[id] || controllers.has(id) || receiptFailures.value[id]) return
  const controller = new AbortController()
  controllers.set(id, controller)
  try {
    const url = await fetchAuthenticatedReceiptBlobUrl(fileId, controller.signal)
    if (unmounted) {
      URL.revokeObjectURL(url)
      return
    }
    receiptUrls.value = { ...receiptUrls.value, [id]: url }
  } catch {
    if (unmounted || controller.signal.aborted) return
    receiptFailures.value = { ...receiptFailures.value, [id]: true }
  } finally {
    controllers.delete(id)
  }
}

watch(
  () => props.messages,
  (messages) => {
    for (const message of messages) {
      if (message.receipt_file_id) void loadReceipt(message)
    }
  },
  { immediate: true, deep: true },
)

watch(
  () => {
    const last = props.messages[props.messages.length - 1]
    return typeof last?.id === 'number' ? last.id : 0
  },
  (nextId, previousId) => {
    if (nextId <= previousId) return
    void nextTick(() => {
      chatEndRef.value?.scrollIntoView?.({ behavior: 'smooth', block: 'end' })
    })
  },
)

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  fileError.value = ''
  const file = input.files && input.files.length > 0 ? input.files[0] : null
  if (!file) {
    selectedFile.value = null
    return
  }
  if (!ALLOWED_TYPES.includes(file.type)) {
    fileError.value = 'فقط تصویرهای PNG، JPEG یا WebP قابل ارسال هستند.'
    selectedFile.value = null
    input.value = ''
    return
  }
  if (file.size > MAX_RECEIPT_BYTES) {
    fileError.value = 'حجم تصویر فیش نباید بیشتر از ۸ مگابایت باشد.'
    selectedFile.value = null
    input.value = ''
    return
  }
  selectedFile.value = file
}

async function send(): Promise<void> {
  errorMessage.value = ''
  if (sending.value) return
  const trimmed = text.value.trim()
  if (trimmed && !isValidStorefrontText(trimmed, MAX_STOREFRONT_TEXT_LENGTH)) {
    errorMessage.value = 'متن پیام نامعتبر است؛ استفاده از کاراکترهای < و > مجاز نیست.'
    return
  }
  if (!trimmed && !selectedFile.value) {
    errorMessage.value = 'متن پیام یا تصویر فیش را وارد کنید.'
    return
  }
  sending.value = true
  try {
    const message = await sendChatMessage({
      text: trimmed || undefined,
      relatedOrderId: props.relatedOrder?.id ?? null,
      receipt: selectedFile.value,
    })
    text.value = ''
    clearSelectedFile()
    emit('sent', message)
  } catch (error) {
    errorMessage.value =
      error instanceof StorefrontApiError ? error.detail : 'ارسال پیام انجام نشد؛ دوباره تلاش کنید.'
  } finally {
    sending.value = false
  }
}

function openLightbox(url: string): void {
  lightboxUrl.value = url
}

onBeforeUnmount(() => {
  unmounted = true
  for (const controller of controllers.values()) controller.abort()
  controllers.clear()
  for (const url of Object.values(receiptUrls.value)) URL.revokeObjectURL(url)
  receiptUrls.value = {}
})
</script>

<template>
  <section dir="rtl" lang="fa">
    <div class="sf-card">
      <div class="sf-card-head">
        <div class="sf-commodity-name">فیش و چت با مجموعه</div>
        <button
          v-if="hasMore"
          type="button"
          class="sf-btn sf-btn--ghost"
          :disabled="loadingOlder"
          @click="emit('load-older')"
        >
          <Loader2 v-if="loadingOlder" :size="16" />
          نمایش پیام‌های قبلی
        </button>
      </div>

      <div v-if="relatedOrder" class="sf-banner sf-banner--warning" style="margin-top: 12px">
        <div style="display: flex; justify-content: space-between; gap: 10px; align-items: center">
          <span>
            پیام شما به سفارش
            <strong dir="ltr">{{ relatedOrder.order_public_id }}</strong>
            ({{ relatedOrder.commodity_name_snapshot }}) پیوست می‌شود.
          </span>
          <button
            type="button"
            class="sf-icon-btn"
            aria-label="حذف سفارش مرتبط"
            @click="emit('clear-related-order')"
          >
            <X :size="16" />
          </button>
        </div>
      </div>

      <div v-if="error" class="sf-banner sf-banner--error" role="alert" style="margin-top: 12px">
        {{ error }}
      </div>
    </div>

    <div v-if="messages.length === 0" class="sf-card" style="margin-top: 14px">
      <div class="sf-empty">هنوز پیامی رد و بدل نشده است؛ اولین پیام را بفرستید.</div>
    </div>

    <div v-else class="sf-chat" style="margin-top: 14px">
      <article
        v-for="message in messages"
        :key="message.id ?? `${message.created_at}-${message.text ?? 'receipt'}`"
        class="sf-bubble"
        :class="{ 'sf-bubble--customer': isCustomerMessage(message) }"
      >
        <div class="sf-bubble__meta">
          <span>{{ isCustomerMessage(message) ? 'شما' : 'مجموعه' }}</span>
          <span>{{ formatDateTime(message.created_at) }}</span>
        </div>
        <div v-if="message.text" class="sf-bubble__text">{{ message.text }}</div>
        <span v-if="message.related_order_id" class="sf-bubble__order-badge" dir="ltr">
          {{ orderBadgeLabel(message.related_order_id) }}
        </span>
        <div v-if="message.receipt_file_id" style="margin-top: 6px">
          <button
            v-if="message.id !== null && receiptUrls[message.id]"
            type="button"
            class="sf-receipt-thumb"
            :aria-label="'نمایش فیش'"
            @click="openLightbox(receiptUrls[message.id])"
          >
            <img :src="receiptUrls[message.id]" alt="فیش ارسال‌شده" />
          </button>
          <span v-else-if="message.id !== null && receiptFailures[message.id]" class="sf-file-hint">
            نمایش فیش ممکن نشد.
          </span>
          <span v-else class="sf-file-hint">
            <Loader2 :size="14" />
            در حال دریافت فیش…
          </span>
        </div>
      </article>
      <div ref="chatEndRef" aria-hidden="true"></div>
    </div>

    <form class="sf-card sf-composer" style="margin-top: 14px" @submit.prevent="send">
      <div v-if="errorMessage" class="sf-banner sf-banner--error" role="alert">
        {{ errorMessage }}
      </div>
      <div v-if="fileError" class="sf-banner sf-banner--error" role="alert">
        {{ fileError }}
      </div>
      <label class="sf-field__label" for="sf-chat-text">
        پیام شما (حداکثر {{ MAX_STOREFRONT_TEXT_LENGTH }} کاراکتر)
      </label>
      <textarea
        id="sf-chat-text"
        v-model="text"
        class="sf-textarea"
        :maxlength="MAX_STOREFRONT_TEXT_LENGTH"
        placeholder="متن پیام یا توضیح فیش…"
      ></textarea>
      <div class="sf-composer__row">
        <label class="sf-btn sf-btn--ghost" style="cursor: pointer">
          <ImagePlus :size="16" />
          {{ selectedFile ? selectedFile.name : 'پیوست فیش (PNG/JPEG/WebP)' }}
          <input
            ref="fileInput"
            type="file"
            accept="image/png,image/jpeg,image/webp"
            style="display: none"
            @change="onFileChange"
          />
        </label>
        <button
          v-if="selectedFile"
          type="button"
          class="sf-icon-btn"
          aria-label="حذف فایل انتخاب‌شده"
          data-testid="clear-receipt"
          @click="clearSelectedFile"
        >
          <X :size="15" />
        </button>
        <span class="sf-file-hint">حداکثر ۸ مگابایت</span>
        <button type="submit" class="sf-btn sf-btn--primary" :disabled="sending">
          <Send :size="16" />
          {{ sending ? 'در حال ارسال…' : 'ارسال' }}
        </button>
      </div>
    </form>

    <div
      v-if="lightboxUrl"
      class="sf-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label="نمایش فیش"
      @click.self="lightboxUrl = null"
    >
      <button
        type="button"
        class="sf-icon-btn sf-lightbox__close"
        aria-label="بستن"
        @click="lightboxUrl = null"
      >
        <X :size="18" />
      </button>
      <img :src="lightboxUrl" alt="فیش ارسال‌شده" />
    </div>
  </section>
</template>
