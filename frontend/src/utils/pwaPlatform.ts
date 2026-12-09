type PlatformWindow = Window & { MSStream?: unknown }
type PlatformNavigator = Navigator & {
  standalone?: boolean
  maxTouchPoints?: number
  platform?: string
  brave?: unknown
  userAgentData?: { brands?: Array<{ brand?: string }> }
}

/** Detect iOS/iPadOS devices, including iPadOS Safari desktop-mode User-Agents. */
export function detectIosPlatform(): boolean {
  if (typeof navigator === 'undefined' || typeof window === 'undefined') return false
  if ((window as PlatformWindow).MSStream) return false
  const nav = navigator as PlatformNavigator
  const ua = nav.userAgent || ''
  if (/iPad|iPhone|iPod/i.test(ua)) return true
  return Boolean(
    (/Macintosh/i.test(ua) || nav.platform === 'MacIntel') && (nav.maxTouchPoints ?? 0) > 1,
  )
}

/** Detect Safari on iOS/iPadOS (excluding third-party iOS WebKit wrappers). */
export function detectIosSafari(): boolean {
  if (!detectIosPlatform() || typeof navigator === 'undefined') return false
  const ua = navigator.userAgent || ''
  return (
    /Safari/i.test(ua) &&
    !/CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo|Instagram|FBAN|FBAV|Telegram/i.test(ua)
  )
}

/** Detect Android browsers. */
export function detectAndroidPlatform(): boolean {
  if (typeof navigator === 'undefined') return false
  return /Android/i.test(navigator.userAgent || '')
}

/** Detect Google Chrome on Android (excluding third-party Chromium/WebView wrappers). */
export function detectAndroidChrome(): boolean {
  if (!detectAndroidPlatform() || typeof navigator === 'undefined') return false
  const nav = navigator as PlatformNavigator
  const ua = nav.userAgent || ''
  if (!/Chrome\/\d+/i.test(ua)) return false
  if (nav.brave) return false
  if (/; wv\)|\bwv\b/i.test(ua)) return false
  if (
    /(SamsungBrowser|EdgA|Edg\/|OPR\/|OPT\/|Opera|YaBrowser|UCBrowser|UBrowser|MiuiBrowser|XiaoMi|HuaweiBrowser|Vivaldi|DuckDuckGo|Firefox|FxiOS|Silk\/|MQQBrowser|baiduboxapp|Whale\/|coc_coc_browser|Instagram|FBAN|FBAV|Telegram|Line\/|MicroMessenger|Snapchat|Pinterest)/i.test(
      ua,
    )
  ) {
    return false
  }
  const brands = nav.userAgentData?.brands
  if (Array.isArray(brands) && brands.length > 0) {
    const blockedBrand = brands.some((entry) =>
      /^(Microsoft Edge|Opera|Brave|Samsung Internet|Vivaldi|Huawei Browser|Android WebView)$/i.test(
        entry?.brand || '',
      ),
    )
    if (blockedBrand) return false
  }
  return true
}

/** Detect non-Chrome browsers and WebViews on Android. */
export function detectAndroidNonChrome(): boolean {
  return detectAndroidPlatform() && !detectAndroidChrome()
}

/** Build a safe Android Chrome intent:// URL for http/https origins. */
export function buildAndroidChromeIntentUrl(rawUrl?: string): string | null {
  const target = rawUrl ?? (typeof window !== 'undefined' ? window.location.href : '')
  if (!target) return null
  try {
    const parsed = new URL(target)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null
    const scheme = parsed.protocol.slice(0, -1)
    const hostAndPath = `${parsed.host}${parsed.pathname}${parsed.search}${parsed.hash}`
    const fallback = encodeURIComponent(parsed.toString())
    return `intent://${hostAndPath}#Intent;scheme=${scheme};package=com.android.chrome;S.browser_fallback_url=${fallback};end`
  } catch {
    return null
  }
}

export const IOS_SAFARI_NON_SAFARI_NOTICE =
  'برای نصب نسخه اپلیکیشن، این صفحه را در مرورگر Safari باز کنید.'

export const IOS_SAFARI_INSTALL_GUIDE_TEXT =
  'در Safari روی دکمه منو (•••) و سپس اشتراک‌گذاری (Share) بزنید، از بخش «مشاهده بیشتر» (View More) گزینه «افزودن به صفحه اصلی» (Add to Home Screen) را انتخاب کنید، از روشن بودن «Open as Web App» مطمئن شوید و «افزودن» (Add) را بزنید.'

export const IOS_SAFARI_INSTALL_STEPS: ReadonlyArray<{
  id: string
  icon: 'menu' | 'add' | 'confirm'
  text: string
}> = [
  {
    id: 'share',
    icon: 'menu',
    text: 'در نوار پایین Safari روی دکمه منو (•••) و سپس «اشتراک‌گذاری» (Share) بزنید (در چیدمان کلاسیک، مستقیماً آیکون اشتراک‌گذاری را لمس کنید).',
  },
  {
    id: 'add-home',
    icon: 'add',
    text: 'در منوی بازشده روی «مشاهده بیشتر» (View More) بزنید یا صفحه را پایین بکشید و «افزودن به صفحه اصلی» (Add to Home Screen) را انتخاب کنید.',
  },
  {
    id: 'confirm',
    icon: 'confirm',
    text: 'مطمئن شوید گزینه «Open as Web App» روشن است و در بالا روی «افزودن» (Add) بزنید تا برنامه مانند اپلیکیشن مستقل اجرا شود.',
  },
]

export const ANDROID_OPEN_CHROME_TITLE = 'در Google Chrome باز کنید'
export const ANDROID_OPEN_CHROME_DESCRIPTION =
  'برای نصب تک‌کلیکی و اجرای برنامه مانند اپلیکیشن مستقل اندروید، این صفحه را در مرورگر Google Chrome باز کنید.'
