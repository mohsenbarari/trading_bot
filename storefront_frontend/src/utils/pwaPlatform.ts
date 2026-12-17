export type IosSafariStepIcon = 'menu' | 'add' | 'confirm'

export interface IosSafariInstallStep {
  id: string
  icon: IosSafariStepIcon
  text: string
}

const IOS_SAFARI_EXCLUDED_PATTERN =
  /CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo|Instagram|FBAN|FBAV|Telegram/i

const ANDROID_CHROME_EXCLUDED_UA =
  /; wv\)|\bwv\b|Brave|SamsungBrowser|EdgA|Edg\/|OPR\/|Firefox|HuaweiBrowser|HMSCore|XiaoMi|MiuiBrowser|Telegram|Instagram|WhatsApp|FBAN|FBAV|FB_IAB/i

const ANDROID_CHROME_EXCLUDED_BRANDS =
  /Brave|Samsung|Microsoft Edge|Edge|Opera|Firefox|Huawei|Xiaomi|Mi Browser|Miui|DuckDuckGo|Telegram|Instagram|WhatsApp|Android WebView/i

function currentUserAgent(): string {
  if (typeof navigator === 'undefined') return ''
  return navigator.userAgent || ''
}

export function detectIosPlatform(): boolean {
  if (typeof navigator === 'undefined') return false
  const ua = currentUserAgent()
  if (/MSStream/.test(ua)) return false
  if (/iPad|iPhone|iPod/.test(ua)) return true
  const platform = navigator.platform || ''
  const maxTouchPoints = typeof navigator.maxTouchPoints === 'number' ? navigator.maxTouchPoints : 0
  return /Macintosh/.test(ua) && /MacIntel/.test(platform) && maxTouchPoints > 1
}

export function detectIosSafari(): boolean {
  if (!detectIosPlatform()) return false
  const ua = currentUserAgent()
  if (IOS_SAFARI_EXCLUDED_PATTERN.test(ua)) return false
  return /Safari/.test(ua)
}

export function detectAndroidPlatform(): boolean {
  return /Android/i.test(currentUserAgent())
}

function userAgentBrands(): string[] {
  if (typeof navigator === 'undefined') return []
  const uaData = (
    navigator as Navigator & { userAgentData?: { brands?: Array<{ brand?: string }> } }
  ).userAgentData
  if (!uaData || !Array.isArray(uaData.brands)) return []
  return uaData.brands
    .map((entry) => String(entry?.brand || '').trim())
    .filter((brand) => brand.length > 0)
}

export function detectAndroidChrome(): boolean {
  if (!detectAndroidPlatform()) return false
  const ua = currentUserAgent()
  if (ANDROID_CHROME_EXCLUDED_UA.test(ua)) return false
  if (!/Chrome\//.test(ua)) return false
  if (userAgentBrands().some((brand) => ANDROID_CHROME_EXCLUDED_BRANDS.test(brand))) {
    return false
  }
  return true
}

export function detectAndroidNonChrome(): boolean {
  return detectAndroidPlatform() && !detectAndroidChrome()
}

export function buildAndroidChromeIntentUrl(rawUrl?: string): string | null {
  let candidate = rawUrl
  if (!candidate) {
    if (typeof window === 'undefined' || !window.location?.href) return null
    candidate = window.location.href
  }
  let parsed: URL
  try {
    parsed = new URL(candidate)
  } catch {
    return null
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null
  const hostAndPath = `${parsed.host}${parsed.pathname}${parsed.search}`
  const scheme = parsed.protocol.replace(':', '')
  return `intent://${hostAndPath}#Intent;scheme=${scheme};package=com.android.chrome;S.browser_fallback_url=${encodeURIComponent(parsed.href)};end`
}

export const IOS_SAFARI_NON_SAFARI_NOTICE =
  'برای نصب روی آیفون یا آیپد، این صفحه را در مرورگر Safari باز کنید.'

export const IOS_SAFARI_INSTALL_STEPS: IosSafariInstallStep[] = [
  {
    id: 'share',
    icon: 'menu',
    text: 'در Safari روی دکمهٔ اشتراک‌گذاری بزنید؛ اگر منو ساده است، ابتدا گزینهٔ «بیشتر» را انتخاب کنید.',
  },
  {
    id: 'add-to-home',
    icon: 'add',
    text: 'از منو گزینهٔ «افزودن به صفحهٔ اصلی» (Add to Home Screen) را انتخاب کنید.',
  },
  {
    id: 'confirm',
    icon: 'confirm',
    text: 'اگر گزینهٔ «باز کردن به‌عنوان برنامهٔ وب» نمایش داده شد آن را فعال کنید و سپس «افزودن» را بزنید.',
  },
]

export const ANDROID_OPEN_CHROME_TITLE = 'در Google Chrome باز کنید'

export const ANDROID_OPEN_CHROME_DESCRIPTION =
  'برای نصب وب‌اپ روی صفحهٔ اصلی، این صفحه را در مرورگر Google Chrome باز کنید.'

export const ANDROID_CHROME_MANUAL_STEPS: string[] = [
  'منوی سه‌نقطه (⋮) مرورگر Chrome را باز کنید.',
  'گزینهٔ «نصب برنامه» (Install app) را انتخاب کنید و سپس «نصب» را بزنید.',
]
