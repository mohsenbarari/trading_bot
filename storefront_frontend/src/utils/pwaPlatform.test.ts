import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  ANDROID_CHROME_MANUAL_STEPS,
  ANDROID_OPEN_CHROME_DESCRIPTION,
  ANDROID_OPEN_CHROME_TITLE,
  IOS_SAFARI_INSTALL_STEPS,
  IOS_SAFARI_NON_SAFARI_NOTICE,
  buildAndroidChromeIntentUrl,
  detectAndroidChrome,
  detectAndroidNonChrome,
  detectAndroidPlatform,
  detectIosPlatform,
  detectIosSafari,
} from './pwaPlatform'

const NAV_KEYS = ['userAgent', 'platform', 'maxTouchPoints', 'userAgentData'] as const
const originalDescriptors = new Map<string, PropertyDescriptor | undefined>()
for (const key of NAV_KEYS) {
  originalDescriptors.set(key, Object.getOwnPropertyDescriptor(navigator, key))
}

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

const IPHONE_SAFARI_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1'
const IPHONE_CRIOS_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/120.0.6099.119 Mobile/15E148 Safari/604.1'
const IPHONE_FXIOS_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) FxiOS/120.0 Mobile/15E148 Safari/605.1.15'
const IPAD_DESKTOP_UA =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15'
const ANDROID_CHROME_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'
const ANDROID_SAMSUNG_UA =
  'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36'
const ANDROID_WEBVIEW_UA =
  'Mozilla/5.0 (Linux; Android 13; Pixel 6 Build/TQ3A.230901.001; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36'
const ANDROID_EDGE_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36 EdgA/120.0.2210.115'
const ANDROID_FIREFOX_UA =
  'Mozilla/5.0 (Android 14; Mobile; rv:121.0) Gecko/121.0 Firefox/121.0'
const ANDROID_OPERA_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Mobile Safari/537.36 OPR/80.0.2254.123456'
const ANDROID_HUAWEI_UA =
  'Mozilla/5.0 (Linux; Android 12; ELS-NX9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/99.0.4844.88 HuaweiBrowser/13.0.1.302 Mobile Safari/537.36'
const ANDROID_XIAOMI_UA =
  'Mozilla/5.0 (Linux; Android 13; 2211133G) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/112.0.0.0 Mobile Safari/537.36 XiaoMi/MiuiBrowser/17.3.1'
const ANDROID_INSTAGRAM_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36 Instagram 300.0.0.0 Android'
const ANDROID_TELEGRAM_UA =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36 Telegram-Android/10.5.0'

beforeEach(() => {
  setNavigator({
    userAgent: 'Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0 Safari/537.36',
    platform: 'Linux x86_64',
    maxTouchPoints: 0,
  })
})

afterEach(() => {
  resetNavigator()
})

describe('detectIosPlatform and detectIosSafari', () => {
  it('detects iOS Safari', () => {
    setNavigator({ userAgent: IPHONE_SAFARI_UA, platform: 'iPhone', maxTouchPoints: 5 })
    expect(detectIosPlatform()).toBe(true)
    expect(detectIosSafari()).toBe(true)
    expect(detectAndroidPlatform()).toBe(false)
  })

  it('excludes iOS Chrome and Firefox from Safari detection', () => {
    setNavigator({ userAgent: IPHONE_CRIOS_UA, platform: 'iPhone', maxTouchPoints: 5 })
    expect(detectIosPlatform()).toBe(true)
    expect(detectIosSafari()).toBe(false)

    setNavigator({ userAgent: IPHONE_FXIOS_UA, platform: 'iPhone', maxTouchPoints: 5 })
    expect(detectIosPlatform()).toBe(true)
    expect(detectIosSafari()).toBe(false)
  })

  it('detects iPadOS desktop-mode MacIntel with touch points', () => {
    setNavigator({ userAgent: IPAD_DESKTOP_UA, platform: 'MacIntel', maxTouchPoints: 5 })
    expect(detectIosPlatform()).toBe(true)
    expect(detectIosSafari()).toBe(true)

    setNavigator({ userAgent: IPAD_DESKTOP_UA, platform: 'MacIntel', maxTouchPoints: 0 })
    expect(detectIosPlatform()).toBe(false)
  })

  it('excludes MSStream and desktop Macs', () => {
    setNavigator({
      userAgent: `${IPHONE_SAFARI_UA} MSStream`,
      platform: 'iPhone',
      maxTouchPoints: 5,
    })
    expect(detectIosPlatform()).toBe(false)

    setNavigator({ userAgent: IPAD_DESKTOP_UA, platform: 'MacIntel', maxTouchPoints: 0 })
    expect(detectIosPlatform()).toBe(false)
  })
})

describe('Android detection', () => {
  it('detects Android Chrome', () => {
    setNavigator({ userAgent: ANDROID_CHROME_UA, platform: 'Linux armv8l', maxTouchPoints: 5 })
    expect(detectAndroidPlatform()).toBe(true)
    expect(detectAndroidChrome()).toBe(true)
    expect(detectAndroidNonChrome()).toBe(false)
  })

  it('treats Samsung, WebView, Edge, Firefox, Opera, Huawei, Xiaomi, Instagram and Telegram as non-Chrome', () => {
    const nonChromeAgents = [
      ANDROID_SAMSUNG_UA,
      ANDROID_WEBVIEW_UA,
      ANDROID_EDGE_UA,
      ANDROID_FIREFOX_UA,
      ANDROID_OPERA_UA,
      ANDROID_HUAWEI_UA,
      ANDROID_XIAOMI_UA,
      ANDROID_INSTAGRAM_UA,
      ANDROID_TELEGRAM_UA,
    ]
    for (const userAgent of nonChromeAgents) {
      setNavigator({ userAgent, platform: 'Linux armv8l', maxTouchPoints: 5 })
      expect(detectAndroidPlatform()).toBe(true)
      expect(detectAndroidChrome()).toBe(false)
      expect(detectAndroidNonChrome()).toBe(true)
    }
  })

  it('uses userAgentData brands to reject non-Chrome browsers', () => {
    setNavigator({
      userAgent: ANDROID_CHROME_UA,
      platform: 'Linux armv8l',
      maxTouchPoints: 5,
      userAgentData: { brands: [{ brand: 'Brave' }] },
    })
    expect(detectAndroidChrome()).toBe(false)

    setNavigator({
      userAgent: ANDROID_CHROME_UA,
      platform: 'Linux armv8l',
      maxTouchPoints: 5,
      userAgentData: { brands: [{ brand: 'Google Chrome' }, { brand: 'Chromium' }] },
    })
    expect(detectAndroidChrome()).toBe(true)
  })
})

describe('buildAndroidChromeIntentUrl and Persian copy', () => {
  it('builds an intent URL for http and https pages', () => {
    const httpsUrl = 'https://ali-gold.talahub.net/prices?x=1'
    expect(buildAndroidChromeIntentUrl(httpsUrl)).toBe(
      `intent://ali-gold.talahub.net/prices?x=1#Intent;scheme=https;package=com.android.chrome;S.browser_fallback_url=${encodeURIComponent(httpsUrl)};end`,
    )
    const httpUrl = 'http://localhost:3000/orders'
    expect(buildAndroidChromeIntentUrl(httpUrl)).toContain('scheme=http;')
    expect(buildAndroidChromeIntentUrl(httpUrl)).toContain('package=com.android.chrome;')
  })

  it('returns null for non-http protocols and invalid URLs', () => {
    expect(buildAndroidChromeIntentUrl('mailto:test@example.com')).toBeNull()
    expect(buildAndroidChromeIntentUrl('ftp://example.com/file')).toBeNull()
    expect(buildAndroidChromeIntentUrl('javascript:alert(1)')).toBeNull()
    expect(buildAndroidChromeIntentUrl('not a url')).toBeNull()
  })

  it('exports Persian platform copy constants', () => {
    expect(IOS_SAFARI_NON_SAFARI_NOTICE).toContain('Safari')
    expect(IOS_SAFARI_INSTALL_STEPS).toHaveLength(3)
    expect(IOS_SAFARI_INSTALL_STEPS.map((step) => step.icon)).toEqual([
      'menu',
      'add',
      'confirm',
    ])
    for (const step of IOS_SAFARI_INSTALL_STEPS) {
      expect(step.id).toBeTruthy()
      expect(step.text.length).toBeGreaterThan(10)
    }
    expect(IOS_SAFARI_INSTALL_STEPS.map((step) => step.text).join(' ')).toContain(
      'افزودن به صفحهٔ اصلی',
    )
    expect(ANDROID_OPEN_CHROME_TITLE).toContain('Chrome')
    expect(ANDROID_OPEN_CHROME_DESCRIPTION).toContain('Google Chrome')
    expect(ANDROID_CHROME_MANUAL_STEPS).toHaveLength(2)
    expect(ANDROID_CHROME_MANUAL_STEPS[1]).toContain('نصب')
  })
})

