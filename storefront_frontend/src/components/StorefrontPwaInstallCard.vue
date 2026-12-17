<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { CheckCircle2, Copy, Download, MoreHorizontal, SquarePlus } from 'lucide-vue-next'
import type { StorefrontPublicInfo } from '../services/storefrontApi'
import { useStorefrontPwaInstall } from '../utils/pwaInstall'
import {
  ANDROID_CHROME_MANUAL_STEPS,
  ANDROID_OPEN_CHROME_DESCRIPTION,
  ANDROID_OPEN_CHROME_TITLE,
  IOS_SAFARI_INSTALL_STEPS,
  IOS_SAFARI_NON_SAFARI_NOTICE,
  buildAndroidChromeIntentUrl,
} from '../utils/pwaPlatform'

const props = withDefaults(
  defineProps<{
    storefront: StorefrontPublicInfo
    placement?: 'login' | 'banner' | 'contact'
    dismissible?: boolean
  }>(),
  { placement: 'login', dismissible: true },
)

const {
  isIOSSafari,
  platformMode,
  shouldShowPrompt,
  canShowManualInstall,
  dismissInstallPrompt,
  installApp,
} = useStorefrontPwaInstall()

const visible = computed(() =>
  props.placement === 'contact' ? canShowManualInstall.value : shouldShowPrompt.value,
)

const iconFailed = ref(false)
const iconSrc = computed(() => {
  if (iconFailed.value) return '/pwa-192x192.png'
  return props.storefront.icon_192_url || props.storefront.logo_url || '/pwa-192x192.png'
})

const headingText = computed(
  () => `نصب ${props.storefront.brand_name} روی صفحهٔ اصلی`,
)

const chromeIntentUrl = computed(() => buildAndroidChromeIntentUrl())
const currentPageUrl = computed(() => {
  if (typeof window !== 'undefined' && window.location?.href) return window.location.href
  return props.storefront.full_url
})

const installing = ref(false)
async function handleInstall(): Promise<void> {
  if (installing.value) return
  installing.value = true
  try {
    await installApp()
  } finally {
    installing.value = false
  }
}

const copyState = ref<'idle' | 'copied' | 'error'>('idle')
let copyTimer: ReturnType<typeof setTimeout> | null = null
const copyButtonLabel = computed(() => {
  if (copyState.value === 'copied') return 'لینک کپی شد'
  if (copyState.value === 'error') return 'کپی انجام نشد'
  return 'کپی لینک صفحه'
})
const copyStatusText = computed(() => {
  if (copyState.value === 'copied') return 'لینک صفحه در حافظه کپی شد.'
  if (copyState.value === 'error') return 'کپی خودکار در این مرورگر ممکن نبود؛ نشانی را دستی کپی کنید.'
  return ''
})

async function copyPageLink(): Promise<void> {
  copyState.value = 'idle'
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(currentPageUrl.value)
      copyState.value = 'copied'
    } else {
      copyState.value = 'error'
    }
  } catch {
    copyState.value = 'error'
  }
  if (copyTimer !== null) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    copyState.value = 'idle'
    copyTimer = null
  }, 2000)
}

onBeforeUnmount(() => {
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>

<template>
  <section
    v-if="visible"
    class="sf-pwa-card sf-card"
    :class="`sf-pwa-card--${placement}`"
    dir="rtl"
    lang="fa"
  >
    <div class="sf-pwa-card__head">
      <img
        class="sf-pwa-card__icon"
        :src="iconSrc"
        :alt="storefront.brand_name"
        width="48"
        height="48"
        @error="iconFailed = true"
      />
      <div class="sf-pwa-card__heading">
        <div class="sf-pwa-card__title">{{ headingText }}</div>
        <p class="sf-pwa-card__subtitle">
          دسترسی سریع‌تر به تابلو قیمت و سفارش‌ها با یک لمس.
        </p>
      </div>
      <button
        v-if="dismissible"
        type="button"
        class="sf-pwa-card__close"
        data-testid="sf-pwa-dismiss"
        aria-label="بستن پیشنهاد نصب"
        @click="dismissInstallPrompt()"
      >
        ×
      </button>
    </div>

    <div class="sf-pwa-card__body">
      <template v-if="platformMode === 'android-prompt'">
        <p class="sf-pwa-card__text">
          با یک لمس، وب‌اپ این مجموعه روی صفحهٔ اصلی دستگاه نصب می‌شود.
        </p>
        <div class="sf-pwa-card__actions">
          <button
            type="button"
            class="sf-btn sf-btn--primary sf-pwa-card__btn"
            data-testid="sf-pwa-install-btn"
            :disabled="installing"
            @click="handleInstall"
          >
            <Download :size="16" />
            نصب اپلیکیشن
          </button>
          <button
            v-if="dismissible"
            type="button"
            class="sf-btn sf-btn--ghost sf-pwa-card__btn"
            data-testid="sf-pwa-later-btn"
            @click="dismissInstallPrompt()"
          >
            بعداً
          </button>
        </div>
      </template>

      <template v-else-if="platformMode === 'android-open-chrome'">
        <p class="sf-pwa-card__text">
          <strong>{{ ANDROID_OPEN_CHROME_TITLE }}</strong>
        </p>
        <p class="sf-pwa-card__text">{{ ANDROID_OPEN_CHROME_DESCRIPTION }}</p>
        <div class="sf-pwa-card__actions">
          <a
            v-if="chromeIntentUrl"
            :href="chromeIntentUrl"
            class="sf-btn sf-btn--primary sf-pwa-card__btn"
            data-testid="sf-pwa-open-chrome-btn"
          >
            باز کردن در Chrome
          </a>
          <button
            type="button"
            class="sf-btn sf-pwa-card__btn"
            data-testid="sf-pwa-copy-link-btn"
            @click="copyPageLink"
          >
            <Copy :size="16" />
            {{ copyButtonLabel }}
          </button>
          <button
            v-if="dismissible"
            type="button"
            class="sf-btn sf-btn--ghost sf-pwa-card__btn"
            data-testid="sf-pwa-later-btn"
            @click="dismissInstallPrompt()"
          >
            بعداً
          </button>
        </div>
        <p v-if="copyStatusText" class="sf-pwa-card__status" role="status">
          {{ copyStatusText }}
        </p>
      </template>

      <template v-else-if="platformMode === 'android-chrome-guide'">
        <p class="sf-pwa-card__text">
          برای نصب وب‌اپ در Chrome این دو مرحله را انجام دهید:
        </p>
        <ol class="sf-pwa-steps">
          <li
            v-for="(step, index) in ANDROID_CHROME_MANUAL_STEPS"
            :key="index"
            class="sf-pwa-step"
          >
            <span class="sf-pwa-step__badge">{{ index + 1 }}</span>
            <span class="sf-pwa-step__text">{{ step }}</span>
          </li>
        </ol>
        <div v-if="dismissible" class="sf-pwa-card__actions">
          <button
            type="button"
            class="sf-btn sf-btn--ghost sf-pwa-card__btn"
            data-testid="sf-pwa-later-btn"
            @click="dismissInstallPrompt()"
          >
            بعداً
          </button>
        </div>
      </template>

      <template v-else-if="platformMode === 'ios'">
        <div v-if="!isIOSSafari" class="sf-pwa-notice">
          <p>{{ IOS_SAFARI_NON_SAFARI_NOTICE }}</p>
          <button
            type="button"
            class="sf-btn sf-pwa-card__btn"
            data-testid="sf-pwa-copy-link-btn"
            @click="copyPageLink"
          >
            <Copy :size="16" />
            {{ copyButtonLabel }}
          </button>
          <p v-if="copyStatusText" class="sf-pwa-card__status" role="status">
            {{ copyStatusText }}
          </p>
        </div>
        <p class="sf-pwa-card__text">
          برای افزودن به صفحهٔ اصلی آیفون یا آیپد این سه مرحله را انجام دهید:
        </p>
        <ol class="sf-pwa-steps">
          <li
            v-for="(step, index) in IOS_SAFARI_INSTALL_STEPS"
            :key="step.id"
            class="sf-pwa-step"
          >
            <span class="sf-pwa-step__badge">{{ index + 1 }}</span>
            <span class="sf-pwa-step__icon" aria-hidden="true">
              <MoreHorizontal v-if="step.icon === 'menu'" :size="18" />
              <SquarePlus v-else-if="step.icon === 'add'" :size="18" />
              <CheckCircle2 v-else :size="18" />
            </span>
            <span class="sf-pwa-step__text">{{ step.text }}</span>
          </li>
        </ol>
        <div v-if="dismissible" class="sf-pwa-card__actions">
          <button
            type="button"
            class="sf-btn sf-btn--ghost sf-pwa-card__btn"
            data-testid="sf-pwa-later-btn"
            @click="dismissInstallPrompt()"
          >
            بعداً
          </button>
        </div>
      </template>
    </div>
  </section>
</template>
