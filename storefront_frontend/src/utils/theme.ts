/** Tenant theming helpers: strict color validation and WCAG contrast picking. */

export const DEFAULT_PRIMARY_COLOR = '#8C5A00'
const HEX_PATTERN = /^#[0-9a-fA-F]{6}$/

export function normalizeHexColor(
  raw: string | null | undefined,
  fallback: string = DEFAULT_PRIMARY_COLOR,
): string {
  const candidate = typeof raw === 'string' ? raw.trim() : ''
  if (HEX_PATTERN.test(candidate)) {
    return `#${candidate.slice(1).toUpperCase()}`
  }
  return HEX_PATTERN.test(fallback) ? `#${fallback.slice(1).toUpperCase()}` : DEFAULT_PRIMARY_COLOR
}

function channelToLinear(value: number): number {
  const normalized = value / 255
  return normalized <= 0.03928 ? normalized / 12.92 : Math.pow((normalized + 0.055) / 1.055, 2.4)
}

export function relativeLuminance(hexColor: string): number {
  const hex = normalizeHexColor(hexColor)
  const red = parseInt(hex.slice(1, 3), 16)
  const green = parseInt(hex.slice(3, 5), 16)
  const blue = parseInt(hex.slice(5, 7), 16)
  return (
    0.2126 * channelToLinear(red) +
    0.7152 * channelToLinear(green) +
    0.0722 * channelToLinear(blue)
  )
}

export function pickContrastForeground(hexColor: string): '#FFFFFF' | '#1F1B16' {
  const luminance = relativeLuminance(hexColor)
  const contrastWithWhite = 1.05 / (luminance + 0.05)
  const contrastWithBlack = (luminance + 0.05) / 0.05
  return contrastWithWhite >= contrastWithBlack ? '#FFFFFF' : '#1F1B16'
}

function toRgb(hexColor: string): [number, number, number] {
  const hex = normalizeHexColor(hexColor)
  return [
    parseInt(hex.slice(1, 3), 16),
    parseInt(hex.slice(3, 5), 16),
    parseInt(hex.slice(5, 7), 16),
  ]
}

function toHex(red: number, green: number, blue: number): string {
  const clamp = (value: number) =>
    Math.max(0, Math.min(255, Math.round(value))).toString(16).padStart(2, '0')
  return `#${clamp(red)}${clamp(green)}${clamp(blue)}`.toUpperCase()
}

/** Mix `hexColor` toward `target` by `ratio` (0 keeps the color, 1 becomes target). */
export function mixHexColor(hexColor: string, target: string, ratio: number): string {
  const [r1, g1, b1] = toRgb(hexColor)
  const [r2, g2, b2] = toRgb(target)
  const safeRatio = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0))
  return toHex(
    r1 + (r2 - r1) * safeRatio,
    g1 + (g2 - g1) * safeRatio,
    b1 + (b2 - b1) * safeRatio,
  )
}

export interface StorefrontThemeInput {
  brand_name: string
  primary_color: string
}

function upsertThemeColor(primary: string): void {
  if (typeof document === 'undefined') return
  const head = document.head
  if (!head) return
  let meta = head.querySelector('meta[name="theme-color"]')
  if (!meta) {
    meta = document.createElement('meta')
    meta.setAttribute('name', 'theme-color')
    head.appendChild(meta)
  }
  meta.setAttribute('content', primary)
}

export function applyStorefrontTheme(storefront: StorefrontThemeInput): void {
  if (typeof document === 'undefined') return
  const primary = normalizeHexColor(storefront.primary_color)
  const onPrimary = pickContrastForeground(primary)
  const rootStyle = document.documentElement?.style
  if (rootStyle) {
    rootStyle.setProperty('--sf-primary', primary)
    rootStyle.setProperty('--sf-on-primary', onPrimary)
    rootStyle.setProperty('--sf-primary-soft', mixHexColor(primary, '#FFFFFF', 0.88))
    rootStyle.setProperty('--sf-primary-border', mixHexColor(primary, '#FFFFFF', 0.65))
    rootStyle.setProperty('--sf-primary-hover', mixHexColor(primary, '#000000', 0.18))
  }
  const brandName = typeof storefront.brand_name === 'string' ? storefront.brand_name.trim() : ''
  document.title = brandName || 'تالاهاب'
  upsertThemeColor(primary)
}
