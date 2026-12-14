<script setup lang="ts">
import { computed } from 'vue'
import { AlertTriangle, Ban, RefreshCw, Store } from 'lucide-vue-next'

export type StatusScreenKind = 'apex' | 'not_found' | 'suspended' | 'error'

const props = withDefaults(
  defineProps<{
    kind: StatusScreenKind
    brandName?: string | null
    baseDomain?: string | null
    message?: string | null
  }>(),
  { brandName: null, baseDomain: null, message: null },
)

defineEmits<{ (event: 'retry'): void }>()

const title = computed(() => {
  switch (props.kind) {
    case 'apex':
      return 'تالاهاب'
    case 'not_found':
      return 'وب‌اپ مورد نظر یافت نشد'
    case 'suspended':
      return 'وب‌اپ موقتاً غیرفعال است'
    default:
      return 'اتصال برقرار نشد'
  }
})

const description = computed(() => {
  switch (props.kind) {
    case 'apex':
      return 'برای ورود به وب‌اپ هر مجموعه، نشانی زیرمجموعهٔ آن مجموعه را در مرورگر باز کنید.'
    case 'not_found':
      return 'آدرسی که وارد کرده‌اید وجود ندارد یا حذف شده است.'
    case 'suspended':
      return 'این مجموعه در حال حاضر در دسترس نیست؛ لطفاً بعداً تلاش کنید.'
    default:
      return (
        props.message ||
        'ارتباط با سرور برقرار نشد. لطفاً اتصال اینترنت خود را بررسی کنید و دوباره تلاش کنید.'
      )
  }
})

const iconComponent = computed(() => {
  switch (props.kind) {
    case 'not_found':
      return Ban
    case 'apex':
      return Store
    case 'suspended':
      return AlertTriangle
    default:
      return AlertTriangle
  }
})
</script>

<template>
  <div class="sf-status-screen" dir="rtl" lang="fa">
    <section class="sf-status-card">
      <component :is="iconComponent" :size="46" :stroke-width="1.6" color="var(--sf-primary)" />
      <h1>{{ title }}</h1>
      <p>{{ description }}</p>
      <p v-if="kind === 'suspended' && brandName">{{ brandName }}</p>
      <span v-if="kind === 'apex' && baseDomain" class="sf-status-badge">{{ baseDomain }}</span>
      <div v-if="kind === 'error'" style="margin-top: 18px">
        <button type="button" class="sf-btn sf-btn--primary" @click="$emit('retry')">
          <RefreshCw :size="16" />
          تلاش دوباره
        </button>
      </div>
    </section>
  </div>
</template>
