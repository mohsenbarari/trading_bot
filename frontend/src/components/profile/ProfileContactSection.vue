<script setup lang="ts">
import { Pencil } from 'lucide-vue-next'
import {
  AppButton,
  AppFormField,
  AppIconButton,
  AppInsetGroup,
  AppTextarea,
} from '../ui'

withDefaults(defineProps<{
  mobileNumber: string
  address?: string | null
  isOwnProfile?: boolean
  addressEditing?: boolean
  addressBusy?: boolean
  addressError?: string | null
  title?: string
}>(), {
  address: null,
  isOwnProfile: false,
  addressEditing: false,
  addressBusy: false,
  addressError: null,
  title: 'اطلاعات شخصی',
})

const addressDraft = defineModel<string>('addressDraft', { default: '' })

const emit = defineEmits<{
  'start-address-edit': []
  'cancel-address-edit': []
  'save-address': []
}>()

function requestAddressEdit() {
  emit('start-address-edit')
}

function cancelAddressEdit() {
  emit('cancel-address-edit')
}

function submitAddress() {
  emit('save-address')
}
</script>

<template>
  <AppInsetGroup class="profile-contact-section" :title="title">
    <div class="info-section">
      <div class="info-row">
        <span class="label">شماره تماس</span>
        <span class="value" dir="ltr">{{ mobileNumber }}</span>
      </div>
      <div class="info-row address-row">
        <span class="label">آدرس</span>
        <div
          v-if="!addressEditing"
          class="address-display-frame"
          :class="{ editable: isOwnProfile }"
        >
          <span class="value address-value">{{ address || 'ثبت نشده' }}</span>
          <AppIconButton
            v-if="isOwnProfile"
            class="address-edit-trigger"
            label="ویرایش آدرس"
            title="ویرایش آدرس"
            size="sm"
            @click.stop="requestAddressEdit"
          >
            <Pencil :size="16" />
          </AppIconButton>
        </div>
        <form v-else class="address-edit-form" @submit.prevent="submitAddress">
          <AppFormField label="آدرس" :error="addressError || undefined">
            <template #default="{ id, describedby, invalid }">
              <AppTextarea
                :id="id"
                v-model="addressDraft"
                rows="3"
                class="address-edit-textarea"
                :aria-describedby="describedby"
                :invalid="invalid"
                placeholder="آدرس کامل خود را وارد کنید"
              />
            </template>
          </AppFormField>
          <div class="address-edit-actions ds-native-actions ds-native-actions--split">
            <AppButton
              type="button"
              variant="secondary"
              size="sm"
              :disabled="addressBusy"
              @click.stop="cancelAddressEdit"
            >
              انصراف
            </AppButton>
            <AppButton type="submit" size="sm" :loading="addressBusy">ذخیره آدرس</AppButton>
          </div>
        </form>
      </div>
    </div>
  </AppInsetGroup>
</template>

<style scoped>
.profile-contact-section {
  width: 100%;
  min-width: 0;
}

.info-section {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-width: 0;
}

.info-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 0.75rem 1rem;
  border-block-end: 1px solid var(--md-sys-color-outline-variant);
}

.info-row:last-child {
  border-block-end: none;
}

.address-row {
  flex-direction: column;
  align-items: flex-start;
  gap: 0.5rem;
}

.label {
  color: var(--md-sys-color-on-surface-variant);
  font-size: var(--md-sys-typescale-label-large-size, 14px);
  font-weight: 700;
}

.value {
  color: var(--md-sys-color-on-surface);
  font-size: var(--md-sys-typescale-body-medium-size, 14px);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.address-value {
  white-space: pre-wrap;
}

.address-display-frame {
  position: relative;
  width: 100%;
  min-height: var(--ds-touch-target, 48px);
  display: flex;
  align-items: center;
  padding: 0.6rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
}

.address-display-frame.editable {
  padding-inline-end: 3.5rem;
}

.address-edit-trigger {
  position: absolute;
  inset-inline-end: 0.25rem;
  top: 50%;
  transform: translateY(-50%);
}

.address-edit-form {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  width: 100%;
  min-width: 0;
}

.address-edit-textarea {
  width: 100%;
  min-height: 78px;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  line-height: 1.8;
}

.address-edit-actions {
  margin-top: 0.5rem;
}
</style>
