import { beforeEach, describe, expect, it, vi } from 'vitest'

function stubMatchMedia(matches: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches,
      media: '(display-mode: standalone)',
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }),
  })
}

function setStandalone(standalone: boolean) {
  Object.defineProperty(window.navigator as Navigator & { standalone?: boolean }, 'standalone', {
    configurable: true,
    value: standalone,
  })
}

function makeBeforeInstallPromptEvent(
  outcome: 'accepted' | 'dismissed',
  promptImplementation: () => Promise<void> = () => Promise.resolve(),
) {
  const event = new Event('beforeinstallprompt') as Event & {
    prompt: ReturnType<typeof vi.fn>
    userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
    preventDefault: ReturnType<typeof vi.fn<() => void>>
  }
  event.prompt = vi.fn(promptImplementation)
  event.userChoice = Promise.resolve({ outcome })
  event.preventDefault = vi.fn()
  return event
}

async function importFreshModule() {
  vi.resetModules()
  return import('./pwaInstall')
}

describe('pwaInstall', () => {
  beforeEach(() => {
    stubMatchMedia(false)
    setStandalone(false)
    delete (window as Window & { deferredPrompt?: unknown }).deferredPrompt
  })

  it('marks the app as installed immediately when already running standalone', async () => {
    setStandalone(true)
    const module = await importFreshModule()
    const pwa = module.usePWAInstall()

    expect(pwa.isInstalled.value).toBe(true)
  })

  it('marks the app as installed on load when the browser is already standalone', async () => {
    setStandalone(true)
    const module = await importFreshModule()
    const pwa = module.usePWAInstall()

    window.dispatchEvent(new Event('load'))

    expect(pwa.isInstalled.value).toBe(true)
  })

  it('stores beforeinstallprompt, prompts the user, and reacts to appinstalled', async () => {
    const module = await importFreshModule()
    const pwa = module.usePWAInstall()
    const installEvent = makeBeforeInstallPromptEvent('accepted')

    window.dispatchEvent(installEvent)
    expect(installEvent.preventDefault).toHaveBeenCalled()
    expect(pwa.isInstallable.value).toBe(true)
    expect((window as Window & { deferredPrompt?: unknown }).deferredPrompt).toBe(installEvent)

    await expect(pwa.installApp()).resolves.toBe(true)
    expect(installEvent.prompt).toHaveBeenCalledTimes(1)
    expect(pwa.isInstallable.value).toBe(false)
    expect((window as Window & { deferredPrompt?: unknown }).deferredPrompt).toBeNull()

    window.dispatchEvent(new Event('appinstalled'))
    expect(pwa.isInstalled.value).toBe(true)
  })

  it('dispatches pwa-install-ready when Chrome exposes the install prompt', async () => {
    const module = await importFreshModule()
    module.usePWAInstall()
    const readyListener = vi.fn()
    const installEvent = makeBeforeInstallPromptEvent('accepted')

    window.addEventListener('pwa-install-ready', readyListener, { once: true })
    window.dispatchEvent(installEvent)

    expect(readyListener).toHaveBeenCalledTimes(1)
  })

  it('returns false when there is no deferred prompt or the user dismisses it', async () => {
    const module = await importFreshModule()
    const pwa = module.usePWAInstall()

    await expect(pwa.installApp()).resolves.toBe(false)

    const installEvent = makeBeforeInstallPromptEvent('dismissed')
    window.dispatchEvent(installEvent)

    await expect(pwa.installApp()).resolves.toBe(false)
    expect(installEvent.prompt).toHaveBeenCalledTimes(1)
  })

  it('contains a rejected browser prompt and clears the single-use event', async () => {
    const module = await importFreshModule()
    const pwa = module.usePWAInstall()
    const installEvent = makeBeforeInstallPromptEvent('accepted', () =>
      Promise.reject(new Error('browser prompt unavailable')),
    )
    window.dispatchEvent(installEvent)

    await expect(pwa.installApp()).resolves.toBe(false)

    expect(installEvent.prompt).toHaveBeenCalledTimes(1)
    expect(pwa.isInstallable.value).toBe(false)
    expect((window as Window & { deferredPrompt?: unknown }).deferredPrompt).toBeNull()
  })

  it('detects standalone mode via matchMedia and accurately classifies iOS Safari, iPadOS desktop UA, and Android', async () => {
    const originalMatchMedia = window.matchMedia
    const originalUa = window.navigator.userAgent
    const originalMaxTouchPoints = window.navigator.maxTouchPoints
    const originalPlatform = window.navigator.platform

    try {
      stubMatchMedia(true)
      const module = await importFreshModule()
      const pwa = module.usePWAInstall()
      expect(pwa.isInstalled.value).toBe(true)

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value:
          'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
      })
      expect(module.detectIosPlatform()).toBe(true)
      expect(module.detectIosSafari()).toBe(true)
      expect(module.detectAndroidPlatform()).toBe(false)

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value:
          'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.0.0 Mobile/15E148 Safari/604.1',
      })
      Object.defineProperty(window.navigator, 'maxTouchPoints', { configurable: true, value: 5 })
      Object.defineProperty(window.navigator, 'platform', { configurable: true, value: 'MacIntel' })
      expect(module.detectIosPlatform()).toBe(true)
      expect(module.detectIosSafari()).toBe(false)

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value:
          'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
      })
      Object.defineProperty(window.navigator, 'maxTouchPoints', { configurable: true, value: 0 })
      expect(module.detectIosPlatform()).toBe(false)
      expect(module.detectAndroidPlatform()).toBe(true)
      expect(module.detectAndroidChrome()).toBe(true)
      expect(module.detectAndroidNonChrome()).toBe(false)
    } finally {
      Object.defineProperty(window, 'matchMedia', { configurable: true, value: originalMatchMedia })
      Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: originalUa })
      Object.defineProperty(window.navigator, 'maxTouchPoints', {
        configurable: true,
        value: originalMaxTouchPoints,
      })
      Object.defineProperty(window.navigator, 'platform', { configurable: true, value: originalPlatform })
    }
  })

  it('distinguishes Android Chrome from Samsung Internet, Firefox, Edge, Opera, Mi Browser, Brave, and WebView', async () => {
    const originalUa = window.navigator.userAgent
    const originalBrave = (window.navigator as Navigator & { brave?: unknown }).brave
    const originalUserAgentData = (window.navigator as Navigator & { userAgentData?: unknown }).userAgentData

    try {
      const module = await importFreshModule()

      const chromeUas = [
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
        'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/124 Safari/537.36',
      ]
      for (const ua of chromeUas) {
        Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: ua })
        expect(module.detectAndroidChrome()).toBe(true)
        expect(module.detectAndroidNonChrome()).toBe(false)
      }

      const nonChromeUas = [
        'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36',
        'Mozilla/5.0 (Android 14; Mobile; rv:131.0) Gecko/131.0 Firefox/131.0',
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 EdgA/131.0.0.0',
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 OPR/84.0.0.0',
        'Mozilla/5.0 (Linux; U; Android 13; en-us; Xiaomi) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/112.0.0.0 Mobile Safari/537.36 XiaoMi/MiuiBrowser/14.0',
        'Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP1A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36',
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 Telegram',
      ]
      for (const ua of nonChromeUas) {
        Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: ua })
        expect(module.detectAndroidChrome()).toBe(false)
        expect(module.detectAndroidNonChrome()).toBe(true)
      }

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value:
          'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
      })
      Object.defineProperty(window.navigator, 'brave', { configurable: true, value: { isBrave: async () => true } })
      expect(module.detectAndroidChrome()).toBe(false)
      expect(module.detectAndroidNonChrome()).toBe(true)
      Object.defineProperty(window.navigator, 'brave', { configurable: true, value: undefined })

      Object.defineProperty(window.navigator, 'userAgentData', {
        configurable: true,
        value: { brands: [{ brand: 'Samsung Internet' }, { brand: 'Chromium' }] },
      })
      expect(module.detectAndroidChrome()).toBe(false)
      expect(module.detectAndroidNonChrome()).toBe(true)
      Object.defineProperty(window.navigator, 'userAgentData', { configurable: true, value: undefined })

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
      })
      expect(module.detectAndroidChrome()).toBe(false)
      expect(module.detectAndroidNonChrome()).toBe(false)
    } finally {
      Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: originalUa })
      Object.defineProperty(window.navigator, 'brave', { configurable: true, value: originalBrave })
      Object.defineProperty(window.navigator, 'userAgentData', { configurable: true, value: originalUserAgentData })
    }
  })

  it('builds safe Chrome Android intent URLs only for http/https URLs', async () => {
    const module = await importFreshModule()
    const intentUrl = module.buildAndroidChromeIntentUrl('https://coin.gold-trade.ir/login?a=1#frag')
    expect(intentUrl).toBe(
      'intent://coin.gold-trade.ir/login?a=1#frag#Intent;scheme=https;package=com.android.chrome;S.browser_fallback_url=https%3A%2F%2Fcoin.gold-trade.ir%2Flogin%3Fa%3D1%23frag;end',
    )
    expect(module.buildAndroidChromeIntentUrl('javascript:alert(1)')).toBeNull()
    expect(module.buildAndroidChromeIntentUrl('')).toBeNull()
  })
})
