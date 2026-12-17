import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  STOREFRONT_PWA_DISMISSED_KEY,
  STOREFRONT_PWA_DISMISS_TTL_MS,
  __resetStorefrontPwaInstallForTests,
  isDismissalActive,
  registerStorefrontServiceWorker,
  useStorefrontPwaInstall,
} from './pwaInstall'

const NAV_KEYS = [
  'userAgent',
  'platform',
  'maxTouchPoints',
  'userAgentData',
  'standalone',
  'serviceWorker',
] as const
const originalDescriptors = new Map<string, PropertyDescriptor | undefined>()
for (const key of NAV_KEYS) {
  originalDescriptors.set(key, Object.getOwnPropertyDescriptor(navigator, key))
}
const originalMatchMedia = Object.getOwnPropertyDescriptor(window, 'matchMedia')

function setNavigator(overrides: Partial<Record<(typeof NAV_KEYS)[number], unknown>>): void {
  for (const key of NAV_KEYS) {
    if (Object.prototype.hasOwnProperty.call(overrides, key)) {
      Object.defineProperty(navigator, key, { configurable: true, value: overrides[key] })
    } else {
      const descriptor = Object.getOwnPropertyDescriptor(navigator, key)
      if (descriptor) delete (navigator as unknown as Record<string, unknown>)[key]
    }
  }
}

function resetNavigator(): void {
  for (const key of NAV_KEYS) {
    const original = originalDescriptors.get(key)
    if (original) {
      Object.defineProperty(navigator, key, original)
    } else {
      const descriptor = Object.getOwnPropertyDescriptor(navigator, key)
      if (descriptor) delete (navigator as unknown as Record<string, unknown>)[key]
    }
  }
}

let standaloneMatches = false
const mediaChangeListeners: Array<() => void> = []

const matchMediaMock = vi.fn((query: string) => ({
  matches: query === '(display-mode: standalone)' ? standaloneMatches : false,
  media: query,
  onchange: null,
  addEventListener: (_type: string, listener: () => void) => {
    if (query === '(display-mode: standalone)') mediaChangeListeners.push(listener)
  },
  removeEventListener: (_type: string, _listener: () => void) => {},
  addListener: (listener: () => void) => {
    if (query === '(display-mode: standalone)') mediaChangeListeners.push(listener)
  },
  removeListener: (_listener: () => void) => {},
  dispatchEvent: () => false,
}))

const DESKTOP_CHROME_UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
const ANDROID_CHROME_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'
const IPHONE_SAFARI_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1'

function setAndroidChrome(): void {
  setNavigator({ userAgent: ANDROID_CHROME_UA, platform: 'Linux armv8l', maxTouchPoints: 5 })
}

function buildInstallPromptEvent(outcome: 'accepted' | 'dismissed') {
  const prompt = vi.fn().mockResolvedValue(undefined)
  const event = Object.assign(new Event('beforeinstallprompt', { cancelable: true }), {
    prompt,
    userChoice: Promise.resolve({ outcome }),
  })
  return { event, prompt }
}

beforeEach(() => {
  localStorage.clear()
  standaloneMatches = false
  mediaChangeListeners.length = 0
  setNavigator({
    userAgent: DESKTOP_CHROME_UA,
    platform: 'Linux x86_64',
    maxTouchPoints: 0,
    standalone: false,
  })
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: matchMediaMock as unknown as typeof window.matchMedia,
  })
  __resetStorefrontPwaInstallForTests()
})

afterEach(() => {
  localStorage.clear()
  resetNavigator()
  if (originalMatchMedia) {
    Object.defineProperty(window, 'matchMedia', originalMatchMedia)
  } else {
    delete (window as unknown as Record<string, unknown>).matchMedia
  }
})

describe('isDismissalActive', () => {
  const now = 1_800_000_000_000

  it('rejects missing, invalid, non-positive and far-future timestamps', () => {
    expect(isDismissalActive(null, now)).toBe(false)
    expect(isDismissalActive(undefined, now)).toBe(false)
    expect(isDismissalActive(Number.NaN, now)).toBe(false)
    expect(isDismissalActive(0, now)).toBe(false)
    expect(isDismissalActive(-5, now)).toBe(false)
    expect(isDismissalActive(now + 61_000, now)).toBe(false)
  })

  it('treats the strict 24h window correctly', () => {
    expect(isDismissalActive(now, now)).toBe(true)
    expect(isDismissalActive(now - 1, now)).toBe(true)
    expect(isDismissalActive(now - STOREFRONT_PWA_DISMISS_TTL_MS + 1, now)).toBe(true)
    expect(isDismissalActive(now - STOREFRONT_PWA_DISMISS_TTL_MS, now)).toBe(false)
    expect(isDismissalActive(now - STOREFRONT_PWA_DISMISS_TTL_MS - 1, now)).toBe(false)
    expect(isDismissalActive(now + 30_000, now)).toBe(true)
  })
})

describe('useStorefrontPwaInstall', () => {
  it('shows the Android Chrome guide, persists dismissal and re-appears at 24h', () => {
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    expect(pwa.isAndroid.value).toBe(true)
    expect(pwa.isAndroidChrome.value).toBe(true)
    expect(pwa.platformMode.value).toBe('android-chrome-guide')
    expect(pwa.canShowManualInstall.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(true)

    const t0 = 1_800_000_000_000
    pwa.dismissInstallPrompt(t0)
    expect(localStorage.getItem(STOREFRONT_PWA_DISMISSED_KEY)).toBe(String(t0))
    expect(pwa.isDismissedToday.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)
    expect(pwa.canShowManualInstall.value).toBe(true)

    pwa.refreshPromptEligibility(t0 + STOREFRONT_PWA_DISMISS_TTL_MS - 1)
    expect(pwa.isDismissedToday.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)

    pwa.refreshPromptEligibility(t0 + STOREFRONT_PWA_DISMISS_TTL_MS)
    expect(pwa.isDismissedToday.value).toBe(false)
    expect(pwa.shouldShowPrompt.value).toBe(true)
  })

  it('restores the persisted dismissal across module resets and ignores stale future values', () => {
    const t0 = 1_800_000_000_000
    localStorage.setItem(STOREFRONT_PWA_DISMISSED_KEY, String(t0))
    __resetStorefrontPwaInstallForTests()
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    pwa.refreshPromptEligibility(t0 + 60_000)
    expect(pwa.isDismissedToday.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)

    pwa.refreshPromptEligibility(t0 + STOREFRONT_PWA_DISMISS_TTL_MS + 1)
    expect(pwa.isDismissedToday.value).toBe(false)
    expect(pwa.shouldShowPrompt.value).toBe(true)

    localStorage.setItem(
      STOREFRONT_PWA_DISMISSED_KEY,
      String(t0 + STOREFRONT_PWA_DISMISS_TTL_MS + 120_000),
    )
    pwa.refreshPromptEligibility(t0 + STOREFRONT_PWA_DISMISS_TTL_MS + 1)
    expect(pwa.isDismissedToday.value).toBe(false)
  })

  it('hides permanently when display-mode standalone changes', () => {
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    expect(pwa.shouldShowPrompt.value).toBe(true)
    expect(mediaChangeListeners.length).toBeGreaterThan(0)

    standaloneMatches = true
    for (const listener of mediaChangeListeners) listener()

    expect(pwa.isInstalled.value).toBe(true)
    expect(pwa.platformMode.value).toBeNull()
    expect(pwa.shouldShowPrompt.value).toBe(false)
    expect(pwa.canShowManualInstall.value).toBe(false)
  })

  it('hides permanently when navigator.standalone is true or appinstalled fires', () => {
    setNavigator({
      userAgent: IPHONE_SAFARI_UA,
      platform: 'iPhone',
      maxTouchPoints: 5,
      standalone: true,
    })
    const standalonePwa = useStorefrontPwaInstall()
    expect(standalonePwa.isInstalled.value).toBe(true)
    expect(standalonePwa.shouldShowPrompt.value).toBe(false)

    __resetStorefrontPwaInstallForTests()
    setNavigator({ standalone: false })
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    expect(pwa.platformMode.value).toBe('android-chrome-guide')
    expect(pwa.shouldShowPrompt.value).toBe(true)
    window.dispatchEvent(new Event('appinstalled'))
    expect(pwa.isInstalled.value).toBe(true)
    expect(pwa.platformMode.value).toBeNull()
    expect(pwa.shouldShowPrompt.value).toBe(false)
    expect(pwa.canShowManualInstall.value).toBe(false)
  })

  it('upgrades from guide to native prompt and marks installed on acceptance', async () => {
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    expect(pwa.platformMode.value).toBe('android-chrome-guide')
    const { event, prompt } = buildInstallPromptEvent('accepted')
    window.dispatchEvent(event)
    expect(event.defaultPrevented).toBe(true)
    expect(pwa.isInstallable.value).toBe(true)
    expect(pwa.platformMode.value).toBe('android-prompt')

    await expect(pwa.installApp()).resolves.toBe(true)
    expect(prompt).toHaveBeenCalledTimes(1)
    expect(pwa.isInstallable.value).toBe(false)
    expect(pwa.isInstalled.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)
  })

  it('starts the 24h dismissal when the native prompt is dismissed', async () => {
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    const { event } = buildInstallPromptEvent('dismissed')
    window.dispatchEvent(event)
    expect(pwa.isInstallable.value).toBe(true)

    await expect(pwa.installApp()).resolves.toBe(false)
    expect(pwa.isInstallable.value).toBe(false)
    expect(localStorage.getItem(STOREFRONT_PWA_DISMISSED_KEY)).not.toBeNull()
    expect(pwa.isDismissedToday.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)
  })

  it('supports installable desktop Chromium through beforeinstallprompt', () => {
    const pwa = useStorefrontPwaInstall()
    expect(pwa.platformMode.value).toBeNull()
    expect(pwa.shouldShowPrompt.value).toBe(false)

    const { event } = buildInstallPromptEvent('accepted')
    window.dispatchEvent(event)
    expect(pwa.platformMode.value).toBe('android-prompt')
    expect(pwa.shouldShowPrompt.value).toBe(true)
  })

  it('uses the iOS mode and non-Chrome Android intent mode', () => {
    setNavigator({ userAgent: IPHONE_SAFARI_UA, platform: 'iPhone', maxTouchPoints: 5 })
    const ios = useStorefrontPwaInstall()
    expect(ios.isIOS.value).toBe(true)
    expect(ios.isIOSSafari.value).toBe(true)
    expect(ios.platformMode.value).toBe('ios')
    expect(ios.shouldShowPrompt.value).toBe(true)

    __resetStorefrontPwaInstallForTests()
    setNavigator({
      userAgent:
        'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36',
      platform: 'Linux armv8l',
      maxTouchPoints: 5,
    })
    const samsung = useStorefrontPwaInstall()
    expect(samsung.isAndroidNonChrome.value).toBe(true)
    expect(samsung.platformMode.value).toBe('android-open-chrome')
    expect(samsung.shouldShowPrompt.value).toBe(true)
  })

  it('registers /sw.js with root scope and no update cache', async () => {
    const register = vi.fn().mockResolvedValue(undefined)
    setNavigator({ serviceWorker: { register } })
    await registerStorefrontServiceWorker()
    expect(register).toHaveBeenCalledWith('/sw.js', {
      scope: '/',
      updateViaCache: 'none',
    })
  })

  it('recognizes fullscreen display-mode and clears memory dismissal when storage is cleared', () => {
    setAndroidChrome()
    const pwa = useStorefrontPwaInstall()
    pwa.dismissInstallPrompt(Date.now())
    expect(pwa.isDismissedToday.value).toBe(true)

    localStorage.clear()
    window.dispatchEvent(new Event('focus'))
    expect(pwa.isDismissedToday.value).toBe(false)

    matchMediaMock.mockImplementation((query: string) => ({
      matches: query === '(display-mode: fullscreen)',
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }))
    pwa.refreshPromptEligibility()
    expect(pwa.isInstalled.value).toBe(true)
    expect(pwa.shouldShowPrompt.value).toBe(false)
  })
})

