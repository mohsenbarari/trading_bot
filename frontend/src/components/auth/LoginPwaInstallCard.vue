<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  Check,
  CheckCircle2,
  Compass,
  Copy,
  ExternalLink,
  MoreHorizontal,
  SquarePlus,
  X,
} from 'lucide-vue-next'
import { usePWAInstall } from '../../utils/pwaInstall'
import {
  ANDROID_OPEN_CHROME_DESCRIPTION,
  ANDROID_OPEN_CHROME_TITLE,
  buildAndroidChromeIntentUrl,
  detectAndroidNonChrome,
  detectIosPlatform,
  detectIosSafari,
} from '../../utils/pwaPlatform'
import { AppButton } from '../ui'

const { isInstallable, isInstalled, installApp } = usePWAInstall()
const dismissed = ref(false)
const installing = ref(false)
const copiedLink = ref(false)
let copyResetTimer: ReturnType<typeof setTimeout> | undefined

const isIOS = computed(() => detectIosPlatform())
const isIOSSafari = computed(() => detectIosSafari())
const isAndroidNonChrome = computed(() => detectAndroidNonChrome())
const chromeIntentUrl = computed(() =>
  typeof window !== 'undefined' ? buildAndroidChromeIntentUrl(window.location.href) : null,
)

const platformMode = computed<'ios' | 'android-open-chrome' | 'android-prompt' | null>(() => {
  if (dismissed.value || isInstalled.value) return null
  if (isIOS.value) return 'ios'
  if (isAndroidNonChrome.value) return 'android-open-chrome'
  if (isInstallable.value) return 'android-prompt'
  return null
})

async function handleInstallClick() {
  if (installing.value) return
  installing.value = true
  try {
    await installApp()
  } finally {
    installing.value = false
  }
}

async function copyCurrentUrl() {
  if (typeof window === 'undefined') return
  try {
    await navigator.clipboard?.writeText(window.location.href)
    copiedLink.value = true
    if (copyResetTimer !== undefined) clearTimeout(copyResetTimer)
    copyResetTimer = setTimeout(() => {
      copiedLink.value = false
    }, 2500)
  } catch {
    copiedLink.value = false
  }
}

function dismissCard() {
  dismissed.value = true
}

onBeforeUnmount(() => {
  if (copyResetTimer !== undefined) clearTimeout(copyResetTimer)
})
</script>

<template>
  <section
    v-if="platformMode"
    class="login-pwa-card"
    data-test="login-pwa-install-card"
    :data-pwa-platform="platformMode"
    aria-label="راهنمای نصب نسخه اپلیکیشن"
  >
    <header class="login-pwa-card__header">
      <div class="login-pwa-card__brand">
        <div class="login-pwa-card__icon-wrap" aria-hidden="true">
          <img src="/pwa-192x192.png" alt="" width="40" height="40" />
        </div>
        <div class="login-pwa-card__titles">
          <h2 v-if="platformMode === 'ios'" class="login-pwa-card__title">
            نصب نسخه اپلیکیشن روی آیفون و آیپد
          </h2>
          <h2 v-else-if="platformMode === 'android-open-chrome'" class="login-pwa-card__title">
            {{ ANDROID_OPEN_CHROME_TITLE }}
          </h2>
          <h2 v-else class="login-pwa-card__title">
            نصب نسخه اپلیکیشن
          </h2>
          <p class="login-pwa-card__subtitle">
            <template v-if="platformMode === 'ios'">
              بدون نیاز به اپ‌استور؛ طبق آخرین نسخه Safari برنامه را به صفحه اصلی اضافه کنید.
            </template>
            <template v-else-if="platformMode === 'android-open-chrome'">
              {{ ANDROID_OPEN_CHROME_DESCRIPTION }}
            </template>
            <template v-else>
              با یک لمس و بدون نوار مرورگر روی گوشی نصب کنید.
            </template>
          </p>
        </div>
      </div>

      <button
        type="button"
        class="login-pwa-card__close"
        aria-label="بستن راهنمای نصب"
        data-test="login-pwa-dismiss"
        @click="dismissCard"
      >
        <X :size="18" aria-hidden="true" />
      </button>
    </header>

    <template v-if="platformMode === 'ios'">
      <div v-if="!isIOSSafari" class="login-pwa-card__notice" role="note">
        <Compass :size="16" aria-hidden="true" />
        <span>برای نصب نسخه اپلیکیشن، این صفحه را در مرورگر <strong>Safari</strong> باز کنید.</span>
      </div>

      <ol class="login-pwa-card__steps">
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <MoreHorizontal :size="16" />
          </span>
          <span>
            در نوار پایین مرورگر <strong>Safari</strong> روی دکمه <strong>منو (•••)</strong> و سپس
            <strong>اشتراک‌گذاری (Share)</strong> بزنید (در چیدمان کلاسیک، مستقیماً آیکون اشتراک‌گذاری را لمس کنید).
          </span>
        </li>
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <SquarePlus :size="16" />
          </span>
          <span>
            در منوی بازشده روی <strong>«مشاهده بیشتر» (View More)</strong> بزنید یا صفحه را پایین بکشید و
            <strong>«افزودن به صفحه اصلی» (Add to Home Screen)</strong> را انتخاب کنید.
          </span>
        </li>
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <CheckCircle2 :size="16" />
          </span>
          <span>
            مطمئن شوید گزینه <strong>«Open as Web App»</strong> روشن است و در بالا روی
            <strong>«افزودن» (Add)</strong> بزنید تا برنامه مانند اپلیکیشن مستقل اجرا شود.
          </span>
        </li>
      </ol>
    </template>

    <template v-else-if="platformMode === 'android-open-chrome'">
      <div class="login-pwa-card__actions">
        <a
          v-if="chromeIntentUrl"
          :href="chromeIntentUrl"
          class="login-pwa-card__chrome-btn"
          data-test="login-pwa-open-chrome-btn"
        >
          <ExternalLink :size="16" aria-hidden="true" />
          <span>باز کردن در Chrome</span>
        </a>
        <AppButton
          type="button"
          variant="secondary"
          block
          data-test="login-pwa-copy-link-btn"
          @click="copyCurrentUrl"
        >
          <template #icon>
            <Check v-if="copiedLink" :size="16" aria-hidden="true" />
            <Copy v-else :size="16" aria-hidden="true" />
          </template>
          {{ copiedLink ? 'لینک کپی شد' : 'کپی لینک صفحه' }}
        </AppButton>
        <span v-if="copiedLink" class="login-pwa-card__copy-status" role="status" aria-live="polite">
          آدرس صفحه در حافظه کپی شد.
        </span>
      </div>
    </template>

    <template v-else>
      <AppButton
        type="button"
        block
        :loading="installing"
        data-test="login-pwa-install-btn"
        @click="handleInstallClick"
      >
        نصب برنامه
      </AppButton>
    </template>
  </section>
</template>

<style scoped>
.login-pwa-card {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  margin-top: 1rem;
  padding: 0.9rem 1rem;
  border-radius: var(--md-sys-shape-corner-large, 16px);
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  box-shadow: var(--md-sys-elevation-level1);
}

.login-pwa-card__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.6rem;
}

.login-pwa-card__brand {
  display: flex;
  align-items: center;
  gap: 0.7rem;
  min-width: 0;
}

.login-pwa-card__icon-wrap {
  flex: 0 0 auto;
  width: 40px;
  height: 40px;
  border-radius: var(--md-sys-shape-corner-medium, 12px);
  overflow: hidden;
  border: 1px solid var(--md-sys-color-outline-variant);
  background: var(--md-sys-color-surface-container);
}

.login-pwa-card__icon-wrap img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.login-pwa-card__titles {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  min-width: 0;
}

.login-pwa-card__title {
  margin: 0;
  font-size: var(--ds-font-sm, 0.9rem);
  font-weight: 800;
  line-height: 1.4;
  color: var(--md-sys-color-on-surface);
}

.login-pwa-card__subtitle {
  margin: 0;
  font-size: var(--ds-font-xs, 0.78rem);
  line-height: 1.55;
  color: var(--md-sys-color-on-surface-variant);
}

.login-pwa-card__close {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 48px;
  min-height: 48px;
  margin: -0.35rem -0.35rem 0 0;
  border: 0;
  border-radius: var(--md-sys-shape-corner-full, 9999px);
  background: transparent;
  color: var(--md-sys-color-on-surface-variant);
  cursor: pointer;
}

.login-pwa-card__close:hover {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent);
}

.login-pwa-card__close:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.login-pwa-card__notice {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  padding: 0.55rem 0.75rem;
  border-radius: var(--md-sys-shape-corner-medium, 12px);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  font-size: var(--ds-font-xs, 0.78rem);
  line-height: 1.55;
}

.login-pwa-card__steps {
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.login-pwa-card__steps li {
  display: flex;
  align-items: flex-start;
  gap: 0.55rem;
  font-size: var(--ds-font-xs, 0.8rem);
  line-height: 1.65;
  color: var(--md-sys-color-on-surface-variant);
}

.login-pwa-card__step-badge {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: var(--md-sys-shape-corner-small, 8px);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.login-pwa-card__actions {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.login-pwa-card__chrome-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
  width: 100%;
  min-height: 48px;
  padding: 0.65rem 1rem;
  border-radius: var(--ui-v2-radius-control, var(--md-sys-shape-corner-medium, 12px));
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  font-size: var(--ds-font-sm, 0.9rem);
  font-weight: 700;
  text-decoration: none;
}

.login-pwa-card__chrome-btn:hover {
  background: color-mix(in srgb, var(--md-sys-color-primary) 92%, var(--md-sys-color-on-primary));
}

.login-pwa-card__chrome-btn:focus-visible {
  outline: 2px solid var(--md-sys-color-primary);
  outline-offset: 2px;
}

.login-pwa-card__copy-status {
  font-size: var(--ds-font-xs, 0.78rem);
  color: var(--md-sys-color-primary);
  text-align: center;
}
</style>
