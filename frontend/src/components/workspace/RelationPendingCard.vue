<script setup lang="ts">
import AppButton from '../ui/AppButton.vue'
import AppStatusBadge from '../ui/AppStatusBadge.vue'
import WorkspaceNotice from './WorkspaceNotice.vue'

type CardClassValue = string | string[] | Record<string, boolean>

const props = withDefaults(
  defineProps<{
    title: string
    mobileNumber?: string
    smsStatusMessage?: string
    copiedSurface?: 'bot' | 'web' | null
    hasRegistrationLink?: boolean
    hasBotLink?: boolean
    hasWebLink?: boolean
    feedback?: { tone: 'success' | 'danger'; message: string } | null
    deadlineLabel?: string
    detailLabel?: string
    cancelLabel?: string
    feedbackTitle?: string
    cardClass?: CardClassValue
    disabled?: boolean
  }>(),
  {
    mobileNumber: '',
    smsStatusMessage: '',
    copiedSurface: null,
    hasRegistrationLink: false,
    hasBotLink: false,
    hasWebLink: false,
    feedback: null,
    deadlineLabel: '',
    detailLabel: 'بررسی دعوت',
    cancelLabel: 'لغو دعوت',
    feedbackTitle: 'بازخورد دعوت',
    cardClass: '',
    disabled: false,
  },
)

const emit = defineEmits<{
  'copy-bot': []
  'copy-web': []
  'cancel-invitation': []
  'select-detail': []
}>()

const botCopyLabel = () => (props.copiedSurface === 'bot' ? 'کپی شد' : 'کپی لینک تلگرام')
const webCopyLabel = () => (props.copiedSurface === 'web' ? 'کپی شد' : 'کپی لینک وب')
</script>

<template>
  <article class="relation-pending-card" :class="cardClass" data-test="relation-pending-card">
    <header class="relation-pending-card__header">
      <div class="relation-pending-card__copy">
        <h3 class="relation-pending-card__title">
          <slot name="title">{{ title }}</slot>
        </h3>
        <p v-if="mobileNumber" class="relation-pending-card__mobile" dir="ltr">
          {{ mobileNumber }}
        </p>
        <p v-if="deadlineLabel" class="relation-pending-card__deadline">{{ deadlineLabel }}</p>
      </div>
      <AppStatusBadge tone="warning">در انتظار ثبت‌نام</AppStatusBadge>
    </header>

    <div class="relation-pending-card__actions">
      <AppButton
        size="sm"
        variant="primary"
        :disabled="disabled"
        @click="emit('select-detail')"
      >
        {{ detailLabel }}
      </AppButton>
      <AppButton
        v-if="hasBotLink"
        size="sm"
        variant="secondary"
        :disabled="disabled"
        @click="emit('copy-bot')"
      >
        {{ botCopyLabel() }}
      </AppButton>
      <AppButton
        v-if="hasWebLink || hasRegistrationLink"
        size="sm"
        variant="secondary"
        :disabled="disabled"
        @click="emit('copy-web')"
      >
        {{ webCopyLabel() }}
      </AppButton>
      <AppButton
        size="sm"
        variant="ghost"
        :disabled="disabled"
        @click="emit('cancel-invitation')"
      >
        {{ cancelLabel }}
      </AppButton>
    </div>

    <WorkspaceNotice
      v-if="smsStatusMessage"
      tone="warning"
      title="وضعیت پیامک دعوت"
      :message="smsStatusMessage"
    />
    <WorkspaceNotice
      v-if="feedback"
      :tone="feedback.tone"
      role="status"
      :title="feedbackTitle"
      :message="feedback.message"
    />
  </article>
</template>

<style scoped>
.relation-pending-card {
  display: grid;
  gap: 0.75rem;
  padding: 0.9rem 1rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
}

.relation-pending-card__header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.5rem;
}

.relation-pending-card__copy {
  min-inline-size: 0;
  display: grid;
  gap: 0.2rem;
}

.relation-pending-card__title {
  margin: 0;
  font-size: var(--md-sys-typescale-title-small-size);
  line-height: var(--md-sys-typescale-title-small-line);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
  overflow-wrap: anywhere;
}

.relation-pending-card__mobile {
  margin: 0;
  font-family: var(--md-sys-typescale-font-mono, ui-monospace, monospace);
  font-size: var(--md-sys-typescale-body-small-size);
  letter-spacing: 0.04em;
  color: var(--md-sys-color-on-surface-variant);
  unicode-bidi: isolate;
}

.relation-pending-card__deadline {
  margin: 0;
  font-size: var(--md-sys-typescale-body-small-size);
  line-height: var(--md-sys-typescale-body-small-line);
  color: var(--md-sys-color-on-surface-variant);
}

.relation-pending-card__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.relation-pending-card__actions :deep(.ui-button) {
  min-block-size: 48px;
}

@media (max-width: 430px) {
  .relation-pending-card__actions {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
