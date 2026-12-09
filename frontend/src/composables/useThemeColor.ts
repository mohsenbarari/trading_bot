import { readonly, ref } from 'vue'
import { getEffectiveTheme, onThemeChange } from './useTheme'

export const M3_SURFACE_LIGHT = '#FCF9F4'
export const M3_SURFACE_DARK = '#15130E'
export const THEME_COLOR_META_SELECTOR = 'meta[name="theme-color"]'

const SCRIM_OPACITY: Record<'light' | 'dark', number> = {
  light: 0.36,
  dark: 0.56,
}

interface TelegramThemeHost {
  setHeaderColor?: (color: string) => void
  setBackgroundColor?: (color: string) => void
}

export interface SyncThemeColorOptions {
  scrimActive?: boolean
  surfaceColor?: string
}

const themeColor = ref<string>(M3_SURFACE_LIGHT)
let scrimCount = 0

onThemeChange(() => {
  syncThemeColor({ scrimActive: scrimCount > 0 })
})

function clampByte(value: number): number {
  return Math.max(0, Math.min(255, Math.round(value)))
}

/** Darken a `#rrggbb` surface by `opacity` of black, mirroring the scrim role. */
export function dimSurface(hex: string, opacity: number): string {
  const match = /^#([0-9a-f]{6})$/i.exec(hex.trim())
  if (!match) return hex
  const value = Number.parseInt(match[1] as string, 16)
  const factor = 1 - Math.max(0, Math.min(1, opacity))
  const red = clampByte(((value >> 16) & 0xff) * factor)
  const green = clampByte(((value >> 8) & 0xff) * factor)
  const blue = clampByte((value & 0xff) * factor)
  return `#${[red, green, blue].map((channel) => channel.toString(16).padStart(2, '0')).join('').toUpperCase()}`
}

function resolveBaseSurface(): string {
  return getEffectiveTheme() === 'dark' ? M3_SURFACE_DARK : M3_SURFACE_LIGHT
}

function ensureThemeColorMeta(): HTMLMetaElement | null {
  if (typeof document === 'undefined') return null
  try {
    const existing = document.querySelector<HTMLMetaElement>(THEME_COLOR_META_SELECTOR)
    if (existing) return existing
    const meta = document.createElement('meta')
    meta.setAttribute('name', 'theme-color')
    document.head?.appendChild(meta)
    return meta
  } catch {
    return null
  }
}

function syncTelegramChrome(color: string): void {
  if (typeof window === 'undefined') return
  try {
    const host = (window as Window & { Telegram?: { WebApp?: TelegramThemeHost } }).Telegram
      ?.WebApp
    if (!host) return
    host.setHeaderColor?.(color)
    host.setBackgroundColor?.(color)
  } catch {
    // Telegram WebApp pre-6.0 lacks these bridges; the meta tag stays authoritative.
  }
}

export function getThemeScrimCount(): number {
  return scrimCount
}

export function syncThemeColor(options: SyncThemeColorOptions = {}): string {
  const base = options.surfaceColor ?? resolveBaseSurface()
  const effective = getEffectiveTheme()
  const color = options.scrimActive
    ? dimSurface(base, SCRIM_OPACITY[effective] ?? SCRIM_OPACITY.light)
    : base
  themeColor.value = color

  const meta = ensureThemeColorMeta()
  meta?.setAttribute('content', color)
  syncTelegramChrome(color)
  return color
}

/**
 * Overlay bookkeeping: every sheet/dialog/menu increments the scrim count on
 * open and decrements it on close so nested overlays keep the scrim colour
 * until the last one unmounts.
 */
export function setThemeScrimCount(delta: number): number {
  scrimCount = Math.max(0, scrimCount + Math.trunc(delta))
  syncThemeColor({ scrimActive: scrimCount > 0 })
  return scrimCount
}

export function useThemeColor() {
  return {
    themeColor: readonly(themeColor),
    getThemeScrimCount,
    setThemeScrimCount,
    syncThemeColor,
  }
}
