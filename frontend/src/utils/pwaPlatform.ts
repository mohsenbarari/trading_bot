type PlatformWindow = Window & { MSStream?: unknown }
type PlatformNavigator = Navigator & {
  standalone?: boolean
  maxTouchPoints?: number
  platform?: string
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
  return /Safari/i.test(ua) && !/CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo/i.test(ua)
}

/** Detect Android browsers. */
export function detectAndroidPlatform(): boolean {
  if (typeof navigator === 'undefined') return false
  return /Android/i.test(navigator.userAgent || '')
}
