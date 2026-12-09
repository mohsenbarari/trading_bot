<script setup lang="ts">
import { computed, onBeforeUnmount, ref, toRef, useId, watch } from 'vue'
import AppButton from '../ui/AppButton.vue'
import AppCheckbox from '../ui/AppCheckbox.vue'
import AppFormField from '../ui/AppFormField.vue'
import AppInput from '../ui/AppInput.vue'
import { UI_DESIGN_SYSTEM_PORTAL_SCOPE_VALUE } from '../ui/uiDesignSystemScope'
import { useOverlayA11y } from '../ui/useOverlayA11y'
import { setThemeScrimCount } from '../../composables/useThemeColor'

const props = withDefaults(
  defineProps<{
    open: boolean
    subjectName: string
    busy?: boolean
    error?: string
  }>(),
  {
    busy: false,
    error: '',
  },
)

const emit = defineEmits<{
  cancel: []
  confirm: []
}>()

const containerRef = ref<HTMLElement | null>(null)
const confirmationName = ref('')
const acknowledged = ref(false)
const submissionLocked = ref(false)
const description = computed(() => 'این اقدام فقط قطع یک رابطه نیست و بازگشت خودکار ندارد.')
const portalScopeValue = computed(() => UI_DESIGN_SYSTEM_PORTAL_SCOPE_VALUE)
const safeError = computed(() =>
  props.error ? 'حذف حساب انجام نشد. لطفاً دوباره تلاش کنید.' : '',
)
const hasValidSubjectName = computed(() => props.subjectName.trim().length > 0)
const confirmationMatches = computed(
  () => hasValidSubjectName.value && confirmationName.value === props.subjectName,
)
const canConfirm = computed(
  () => confirmationMatches.value && acknowledged.value && !props.busy && !submissionLocked.value,
)
const consequencesId = useId()

const { titleId, descriptionId } = useOverlayA11y({
  open: toRef(props, 'open'),
  description,
  containerRef,
  close: () => {
    if (!props.busy) emit('cancel')
  },
})

watch([() => props.open, () => props.subjectName], ([open]) => {
  if (!open) return
  confirmationName.value = ''
  acknowledged.value = false
  submissionLocked.value = false
})

watch([() => props.busy, () => props.error], ([busy, error], [wasBusy, previousError]) => {
  if (!busy && error && (wasBusy || error !== previousError)) {
    submissionLocked.value = false
  }
})

function confirmDeletion() {
  if (!canConfirm.value) return
  submissionLocked.value = true
  emit('confirm')
}

/* ── Scrim bookkeeping (strictly balanced, never leaks on unmount) ───── */
let scrimCounted = false

function syncScrim(active: boolean) {
  if (active === scrimCounted) return
  scrimCounted = active
  setThemeScrimCount(active ? 1 : -1)
}

watch(() => props.open, (open) => syncScrim(Boolean(open)), { immediate: true })

onBeforeUnmount(() => {
  syncScrim(false)
})
</script>

<template>
  <Teleport to="body" defer>
    <Transition name="m3-sheet-scrim" appear>
      <div
        v-if="open"
        class="ui-v2-workspace-account-deletion-backdrop"
        :data-ui-system="portalScopeValue"
      >
        <Transition name="m3-dialog" appear>
          <section
            v-if="open"
            ref="containerRef"
            class="ui-v2-workspace-account-deletion-dialog"
            role="dialog"
            aria-modal="true"
            :aria-labelledby="titleId"
            :aria-describedby="`${descriptionId} ${consequencesId}`"
            :aria-busy="busy ? 'true' : undefined"
            tabindex="-1"
          >
            <header class="ui-v2-workspace-account-deletion-dialog__header">
              <h2 :id="titleId">حذف حساب {{ subjectName }}</h2>
              <p :id="descriptionId">{{ description }}</p>
            </header>

            <div class="ui-v2-workspace-account-deletion-dialog__body">
              <ul :id="consequencesId" class="ui-v2-workspace-account-deletion-dialog__consequences">
                <li>دسترسی وب‌اپ و ربات قطع می‌شود.</li>
                <li>همه نشست‌های فعال پایان می‌یابند.</li>
                <li>آفرهای فعال منقضی می‌شوند.</li>
                <li>دعوت‌های در انتظار مرتبط لغو می‌شوند.</li>
                <li>همه روابط باز مشتری و حسابدارِ متعلق یا لینک‌شده بسته می‌شوند.</li>
                <li>
                  حساب‌های فعال وابسته‌ای که این کاربر مالک آن‌هاست ممکن است به‌صورت بازگشتی حذف شوند.
                </li>
                <li>سوابق معاملات حذف نمی‌شوند.</li>
              </ul>

              <AppFormField
                :label="`برای تأیید، نام نمایش‌داده‌شده «${subjectName}» را وارد کنید.`"
                :error="
                  confirmationName && !confirmationMatches
                    ? 'نام واردشده دقیقاً با نام نمایش‌داده‌شده یکسان نیست.'
                    : undefined
                "
              >
                <template #default="{ id, describedby, invalid }">
                  <AppInput
                    :id="id"
                    v-model="confirmationName"
                    :aria-describedby="describedby"
                    :invalid="invalid"
                    :disabled="busy"
                    autocomplete="off"
                    spellcheck="false"
                  />
                </template>
              </AppFormField>

              <div class="ui-v2-workspace-account-deletion-dialog__acknowledgement">
                <AppCheckbox v-model="acknowledged" :disabled="busy">
                  پیامدهای بالا را خواندم و تأیید می‌کنم.
                </AppCheckbox>
              </div>

              <p
                v-if="busy"
                class="ui-v2-workspace-account-deletion-dialog__status"
                role="status"
                aria-live="polite"
              >
                حذف حساب در حال انجام است؛ تا اعلام نتیجه منتظر بمانید.
              </p>

              <p
                v-if="safeError"
                class="ui-v2-workspace-account-deletion-dialog__error"
                role="alert"
              >
                {{ safeError }}
              </p>
            </div>

            <footer class="ui-v2-workspace-account-deletion-dialog__actions">
              <AppButton variant="secondary" block :disabled="busy" @click="$emit('cancel')">
                بازگشت امن
              </AppButton>
              <AppButton
                variant="danger"
                block
                :loading="busy"
                :disabled="!canConfirm"
                :aria-busy="busy ? 'true' : undefined"
                @click="confirmDeletion"
              >
                حذف حساب و قطع ارتباط
              </AppButton>
            </footer>
          </section>
        </Transition>
      </div>
    </Transition>
  </Teleport>
</template>

<style>
/* M3 destructive dialog: teleported to <body>, so these styles stay unscoped. */
.ui-v2-workspace-account-deletion-backdrop {
  position: fixed;
  inset: 0;
  z-index: var(--md-sys-z-dialog);
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: calc(1rem + env(safe-area-inset-top, 0px)) 1rem
    calc(1rem + env(safe-area-inset-bottom, 0px));
  background: var(--md-sys-color-scrim);
  overscroll-behavior: contain;
}

.ui-v2-workspace-account-deletion-dialog {
  box-sizing: border-box;
  position: relative;
  display: flex;
  width: min(100%, 460px);
  max-height: calc(
    100dvh - env(safe-area-inset-top, 0px) - env(safe-area-inset-bottom, 0px) - 2rem
  );
  flex-direction: column;
  overflow: hidden;
  border: 1px solid var(--md-sys-color-error);
  border-radius: var(--md-sys-shape-corner-extra-large);
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level3);
  font-family: inherit;
}

.ui-v2-workspace-account-deletion-dialog:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.ui-v2-workspace-account-deletion-dialog__header,
.ui-v2-workspace-account-deletion-dialog__body,
.ui-v2-workspace-account-deletion-dialog__actions {
  padding: 1rem;
}

.ui-v2-workspace-account-deletion-dialog__header {
  border-block-end: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-high);
}

.ui-v2-workspace-account-deletion-dialog__header :where(h2, p) {
  margin: 0;
}

.ui-v2-workspace-account-deletion-dialog__header h2 {
  color: var(--md-sys-color-error);
  font-size: 1.125rem;
  font-weight: 600;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.ui-v2-workspace-account-deletion-dialog__header p {
  margin-block-start: 0.25rem;
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.875rem;
  line-height: 1.5;
}

.ui-v2-workspace-account-deletion-dialog__body {
  display: grid;
  min-height: 0;
  gap: 0.75rem;
  overflow-y: auto;
  background: var(--md-sys-color-surface-container-high);
}

.ui-v2-workspace-account-deletion-dialog__consequences {
  display: grid;
  gap: 0.5rem;
  margin: 0;
  padding-block: 0.75rem;
  padding-inline: 2rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-surface-container);
  color: var(--md-sys-color-on-surface);
  font-size: 0.8125rem;
  line-height: 1.6;
}

.ui-v2-workspace-account-deletion-dialog__consequences li::marker {
  color: var(--md-sys-color-error);
}

.ui-v2-workspace-account-deletion-dialog__acknowledgement {
  display: flex;
  min-height: var(--ds-touch-target, 48px);
  align-items: center;
  gap: 0.5rem;
  padding: 0.5rem 0.75rem;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-small);
  background: var(--md-sys-color-surface-container);
  font-size: 0.8125rem;
  line-height: 1.6;
}

.ui-v2-workspace-account-deletion-dialog__status {
  margin: 0;
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.8125rem;
  line-height: 1.6;
}

.ui-v2-workspace-account-deletion-dialog__error {
  margin: 0;
  padding: 0.5rem 0.75rem;
  border-radius: var(--md-sys-shape-corner-small);
  background: var(--md-sys-color-error-container);
  color: var(--md-sys-color-on-error-container);
  font-size: 0.8125rem;
  line-height: 1.6;
}

.ui-v2-workspace-account-deletion-dialog__actions {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 0.5rem;
  border-block-start: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-high);
}

.ui-v2-workspace-account-deletion-dialog__actions .ui-button {
  min-height: 48px;
}
</style>
