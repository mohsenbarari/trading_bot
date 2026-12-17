<script setup lang="ts">
import type { EntryNoticeInfo } from '../services/storefrontApi'

defineProps<{
  open: boolean
  brandName: string
  entryNotice: EntryNoticeInfo
}>()

const emit = defineEmits<{
  (event: 'confirm'): void
}>()
</script>

<template>
  <div
    v-if="open"
    class="sf-entry-modal"
    dir="rtl"
    lang="fa"
    role="alertdialog"
    aria-modal="true"
    aria-labelledby="sf-entry-notice-title"
    data-testid="entry-notice-modal"
  >
    <section class="sf-entry-modal__card">
      <div class="sf-entry-modal__brand">{{ brandName }}</div>
      <h2 id="sf-entry-notice-title" class="sf-entry-modal__title">
        اطلاعیه معاملات امروز
      </h2>

      <div class="sf-entry-dates">
        <div class="sf-entry-date-card" data-testid="entry-notice-tomorrow">
          <div class="sf-entry-date-card__label">معاملات فردا</div>
          <div class="sf-entry-date-card__weekday">{{ entryNotice.tomorrow.weekday }}</div>
          <div class="sf-entry-date-card__date tabular-nums">
            {{ entryNotice.tomorrow.jalali_date }}
          </div>
        </div>
        <div class="sf-entry-date-card" data-testid="entry-notice-day-after">
          <div class="sf-entry-date-card__label">معاملات پس‌فردا</div>
          <div class="sf-entry-date-card__weekday">{{ entryNotice.day_after.weekday }}</div>
          <div class="sf-entry-date-card__date tabular-nums">
            {{ entryNotice.day_after.jalali_date }}
          </div>
        </div>
      </div>

      <p v-if="entryNotice.cash_cutoff_time" class="sf-entry-modal__cutoff">
        مهلت ثبت سفارش نقدی: تا ساعت {{ entryNotice.cash_cutoff_time }}
      </p>

      <div
        v-if="entryNotice.message"
        class="sf-entry-modal__message"
        data-testid="entry-notice-message"
      >
        {{ entryNotice.message }}
      </div>

      <button
        type="button"
        class="sf-btn sf-btn--primary sf-btn--block"
        data-testid="entry-notice-confirm"
        @click="emit('confirm')"
      >
        تأیید و مشاهده تابلو قیمت
      </button>
    </section>
  </div>
</template>
