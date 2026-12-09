<script setup lang="ts">
import { computed, ref } from 'vue'
import { CheckCircle2, Compass, MoreVertical, Share, Smartphone, SquarePlus, X } from 'lucide-vue-next'
import { usePWAInstall } from '../../utils/pwaInstall'
import { detectAndroidPlatform, detectIosPlatform, detectIosSafari } from '../../utils/pwaPlatform'
import { AppButton } from '../ui'

const { isInstallable, isInstalled, installApp } = usePWAInstall()
const dismissed = ref(false)
const installing = ref(false)

const isIOS = computed(() => detectIosPlatform())
const isIOSSafari = computed(() => detectIosSafari())
const isAndroid = computed(() => detectAndroidPlatform())

const platformMode = computed<'ios' | 'android-prompt' | 'android-guide' | null>(() => {
  if (dismissed.value || isInstalled.value) return null
  if (isIOS.value) return 'ios'
  if (isInstallable.value) return 'android-prompt'
  if (isAndroid.value) return 'android-guide'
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

function dismissCard() {
  dismissed.value = true
}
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
          <h2 v-else-if="platformMode === 'android-prompt'" class="login-pwa-card__title">
            نصب نسخه اپلیکیشن
          </h2>
          <h2 v-else class="login-pwa-card__title">
            راهنمای نصب نسخه مستقل در اندروید
          </h2>
          <p class="login-pwa-card__subtitle">
            <template v-if="platformMode === 'ios'">
              بدون نیاز به اپ‌استور؛ برنامه را مانند اپ مستقل به صفحه اصلی اضافه کنید.
            </template>
            <template v-else-if="platformMode === 'android-prompt'">
              بدون نوار مرورگر و با تجربه کامل اپلیکیشن مستقل روی گوشی نصب کنید.
            </template>
            <template v-else>
              برای اجرای تمام‌صفحه و بدون نوار آدرس مرورگر:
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
        <span>برای نصب مستقیم، این صفحه را در مرورگر <strong>Safari</strong> باز کنید.</span>
      </div>

      <ol class="login-pwa-card__steps">
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <Share :size="16" />
          </span>
          <span>
            در نوار پایین مرورگر <strong>Safari</strong> روی دکمه <strong>اشتراک‌گذاری (Share)</strong> بزنید.
          </span>
        </li>
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <SquarePlus :size="16" />
          </span>
          <span>
            در منوی بازشده گزینه <strong>«افزودن به صفحه اصلی» (Add to Home Screen)</strong> را انتخاب کنید.
          </span>
        </li>
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <CheckCircle2 :size="16" />
          </span>
          <span>
            در بالا روی <strong>«افزودن» (Add)</strong> بزنید تا برنامه مانند اپلیکیشن مستقل و بدون نوار مرورگر اجرا شود.
          </span>
        </li>
      </ol>
    </template>

    <template v-else-if="platformMode === 'android-prompt'">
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

    <template v-else>
      <ol class="login-pwa-card__steps">
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <Smartphone :size="16" />
          </span>
          <span>
            صفحه را مستقیم در <strong>Google Chrome</strong> باز کنید (نه مرورگر داخلی تلگرام).
          </span>
        </li>
        <li>
          <span class="login-pwa-card__step-badge" aria-hidden="true">
            <MoreVertical :size="16" />
          </span>
          <span>
            از منوی سه‌نقطه (⋮) گزینه <strong>«نصب برنامه» (Install app)</strong> یا در بخش «افزودن به صفحه اصلی» گزینه <strong>«نصب / Install»</strong> را انتخاب کنید (نه «ایجاد میانبر / Create shortcut»).
          </span>
        </li>
      </ol>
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
</style>
