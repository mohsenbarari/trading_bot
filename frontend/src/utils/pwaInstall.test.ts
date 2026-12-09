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
})
