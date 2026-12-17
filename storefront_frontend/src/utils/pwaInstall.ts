import { computed, getCurrentScope, onScopeDispose, ref } from 'vue'
import {
  detectAndroidChrome,
  detectAndroidPlatform,
  detectIosPlatform,
  detectIosSafari,
} from './pwaPlatform'

export const STOREFRONT_PWA_DISMISSED_KEY = 'sf_pwa_install_dismissed_at_v1'
export const STOREFRONT_PWA_DISMISS_TTL_MS = 24 * 60 * 60 * 1000

export interface StorefrontBeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>
  userChoice?: Promise<{ outcome: string }>
}

export type StorefrontPwaPlatformMode =
  | 'ios'
  | 'android-open-chrome'
  | 'android-prompt'
  | 'android-chrome-guide'
  | null

const DISPATCHER_SYMBOL = Symbol.for('storefront.pwaInstall.dispatcher')

let memoryDismissedAt: number | null = null

function storageGet(key: string): { available: boolean; value: string | null } {
  try {
    if (typeof localStorage === 'undefined') return { available: false, value: null }
    return { available: true, value: localStorage.getItem(key) }
  } catch {
    return { available: false, value: null }
  }
}

function storageSet(key: string, value: string): boolean {
  try {
    if (typeof localStorage === 'undefined') return false
    localStorage.setItem(key, value)
    return true
  } catch {
    return false
  }
}

function storageRemove(key: string): void {
  try {
    if (typeof localStorage === 'undefined') return
    localStorage.removeItem(key)
  } catch {
    // Storage may be unavailable in private mode; in-memory fallback still works.
  }
}

function readDismissedTimestamp(): number | null {
  const result = storageGet(STOREFRONT_PWA_DISMISSED_KEY)
  if (!result.available) return memoryDismissedAt
  if (result.value === null) {
    memoryDismissedAt = null
    return null
  }
  const parsed = Number(result.value)
  if (!Number.isFinite(parsed) || parsed <= 0) {
    memoryDismissedAt = null
    return null
  }
  memoryDismissedAt = parsed
  return parsed
}

function writeDismissedTimestamp(value: number | null): void {
  memoryDismissedAt = value
  if (value === null) {
    storageRemove(STOREFRONT_PWA_DISMISSED_KEY)
    return
  }
  storageSet(STOREFRONT_PWA_DISMISSED_KEY, String(value))
}

export function isDismissalActive(timestamp: number | null | undefined, now: number): boolean {
  if (timestamp === null || timestamp === undefined) return false
  if (!Number.isFinite(timestamp) || timestamp <= 0) return false
  if (!Number.isFinite(now)) return false
  if (timestamp > now + 60_000) return false
  return now - timestamp < STOREFRONT_PWA_DISMISS_TTL_MS
}

const deferredPrompt = ref<StorefrontBeforeInstallPromptEvent | null>(null)
const installedRef = ref(false)
const dismissedAtRef = ref<number | null>(readDismissedTimestamp())
const nowRef = ref(Date.now())
let installedByEvent = false

const subscribers = new Set<() => void>()

function notifySubscribers(): void {
  for (const subscriber of [...subscribers]) {
    try {
      subscriber()
    } catch {
      // Subscribers must never break the shared PWA event dispatcher.
    }
  }
}

function matchesDisplayMode(mode: string): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  try {
    return window.matchMedia(`(display-mode: ${mode})`).matches === true
  } catch {
    return false
  }
}

function isStandaloneDisplayMode(): boolean {
  if (typeof window === 'undefined') return false
  const standalone = (window.navigator as Navigator & { standalone?: boolean }).standalone
  if (standalone === true) return true
  return (
    matchesDisplayMode('standalone') ||
    matchesDisplayMode('fullscreen') ||
    matchesDisplayMode('minimal-ui')
  )
}

function syncInstalledFromEnvironment(): void {
  installedRef.value = installedByEvent || isStandaloneDisplayMode()
}

function handleBeforeInstallPrompt(event: Event): void {
  event.preventDefault()
  deferredPrompt.value = event as StorefrontBeforeInstallPromptEvent
  notifySubscribers()
}

function handleAppInstalled(): void {
  deferredPrompt.value = null
  installedByEvent = true
  installedRef.value = true
  notifySubscribers()
}

function handleEnvironmentOrFocus(): void {
  syncInstalledFromEnvironment()
  dismissedAtRef.value = readDismissedTimestamp()
  nowRef.value = Date.now()
  notifySubscribers()
}

function handleVisibilityChange(): void {
  syncInstalledFromEnvironment()
  if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
    dismissedAtRef.value = readDismissedTimestamp()
    nowRef.value = Date.now()
  }
  notifySubscribers()
}

let dispatcherAttached = false
let mediaQueryCleanup: (() => void) | null = null

function attachDispatcher(): void {
  if (dispatcherAttached || typeof window === 'undefined') return
  dispatcherAttached = true
  window.addEventListener('beforeinstallprompt', handleBeforeInstallPrompt)
  window.addEventListener('appinstalled', handleAppInstalled)
  window.addEventListener('load', handleEnvironmentOrFocus)
  window.addEventListener('focus', handleEnvironmentOrFocus)
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  }
  if (typeof window.matchMedia === 'function') {
    try {
      const query = window.matchMedia('(display-mode: standalone)')
      if (query && typeof query.addEventListener === 'function') {
        query.addEventListener('change', handleEnvironmentOrFocus)
        mediaQueryCleanup = () => query.removeEventListener('change', handleEnvironmentOrFocus)
      } else if (query && typeof query.addListener === 'function') {
        const legacy = query as MediaQueryList & {
          addListener: (listener: (event: MediaQueryListEvent) => void) => void
          removeListener: (listener: (event: MediaQueryListEvent) => void) => void
        }
        legacy.addListener(handleEnvironmentOrFocus)
        mediaQueryCleanup = () => legacy.removeListener(handleEnvironmentOrFocus)
      }
    } catch {
      mediaQueryCleanup = null
    }
  }
}

function detachDispatcher(): void {
  if (!dispatcherAttached || typeof window === 'undefined') return
  dispatcherAttached = false
  window.removeEventListener('beforeinstallprompt', handleBeforeInstallPrompt)
  window.removeEventListener('appinstalled', handleAppInstalled)
  window.removeEventListener('load', handleEnvironmentOrFocus)
  window.removeEventListener('focus', handleEnvironmentOrFocus)
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  }
  if (mediaQueryCleanup) {
    try {
      mediaQueryCleanup()
    } catch {
      // Ignore cleanup failures on detached media query lists.
    }
    mediaQueryCleanup = null
  }
}

if (typeof window !== 'undefined') {
  const scope = window as unknown as Record<symbol, unknown>
  if (!scope[DISPATCHER_SYMBOL]) {
    scope[DISPATCHER_SYMBOL] = true
    attachDispatcher()
  }
}

export async function registerStorefrontServiceWorker(): Promise<void> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return
  if (typeof window === 'undefined') return
  const host = window.location?.hostname
  const secureContext =
    window.isSecureContext === true || host === 'localhost' || host === '127.0.0.1'
  if (!secureContext) return
  try {
    await navigator.serviceWorker.register('/sw.js', {
      scope: '/',
      updateViaCache: 'none',
    })
  } catch {
    // Service worker registration is best-effort and must never block the app.
  }
}

export function useStorefrontPwaInstall() {
  syncInstalledFromEnvironment()

  const isInstallable = computed(() => deferredPrompt.value !== null)
  const isInstalled = computed(() => installedRef.value)
  const isIOS = computed(() => detectIosPlatform())
  const isIOSSafari = computed(() => detectIosSafari())
  const isAndroid = computed(() => detectAndroidPlatform())
  const isAndroidChrome = computed(() => detectAndroidChrome())
  const isAndroidNonChrome = computed(() => isAndroid.value && !isAndroidChrome.value)
  const isDismissedToday = computed(() =>
    isDismissalActive(dismissedAtRef.value, nowRef.value),
  )

  const platformMode = computed<StorefrontPwaPlatformMode>(() => {
    if (isInstalled.value) return null
    if (isIOS.value) return 'ios'
    if (isAndroidNonChrome.value) return 'android-open-chrome'
    if (isInstallable.value) return 'android-prompt'
    if (isAndroidChrome.value) return 'android-chrome-guide'
    return null
  })

  const shouldShowPrompt = computed(
    () => !isInstalled.value && !isDismissedToday.value && platformMode.value !== null,
  )

  const canShowManualInstall = computed(
    () => !isInstalled.value && platformMode.value !== null,
  )

  function dismissInstallPrompt(now: number = Date.now()): void {
    writeDismissedTimestamp(now)
    dismissedAtRef.value = now
    nowRef.value = now
    notifySubscribers()
  }

  function refreshPromptEligibility(now: number = Date.now()): void {
    syncInstalledFromEnvironment()
    dismissedAtRef.value = readDismissedTimestamp()
    nowRef.value = now
  }

  async function installApp(): Promise<boolean> {
    const prompt = deferredPrompt.value
    if (!prompt) return false
    try {
      await prompt.prompt()
      const choice = await prompt.userChoice
      if (choice?.outcome === 'accepted') {
        installedByEvent = true
        installedRef.value = true
        return true
      }
      if (choice?.outcome === 'dismissed') {
        dismissInstallPrompt()
      }
      return false
    } catch {
      return false
    } finally {
      deferredPrompt.value = null
      notifySubscribers()
    }
  }

  const subscriber = () => {
    syncInstalledFromEnvironment()
    dismissedAtRef.value = readDismissedTimestamp()
  }
  subscribers.add(subscriber)
  if (getCurrentScope()) {
    onScopeDispose(() => {
      subscribers.delete(subscriber)
    })
  }

  return {
    isInstallable,
    isInstalled,
    isIOS,
    isIOSSafari,
    isAndroid,
    isAndroidChrome,
    isAndroidNonChrome,
    isDismissedToday,
    platformMode,
    shouldShowPrompt,
    canShowManualInstall,
    dismissInstallPrompt,
    refreshPromptEligibility,
    installApp,
  }
}

export function __resetStorefrontPwaInstallForTests(): void {
  detachDispatcher()
  deferredPrompt.value = null
  installedByEvent = false
  installedRef.value = false
  memoryDismissedAt = null
  dismissedAtRef.value = readDismissedTimestamp()
  nowRef.value = Date.now()
  subscribers.clear()
  attachDispatcher()
}
