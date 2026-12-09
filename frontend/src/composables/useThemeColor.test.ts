import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  M3_SURFACE_DARK,
  M3_SURFACE_LIGHT,
  THEME_COLOR_META_SELECTOR,
  dimSurface,
  getThemeScrimCount,
  setThemeScrimCount,
  syncThemeColor,
  useThemeColor,
} from './useThemeColor'
import { cleanupTheme, setThemePreference } from './useTheme'

function themeColorMeta(): HTMLMetaElement | null {
  return document.querySelector<HTMLMetaElement>(THEME_COLOR_META_SELECTOR)
}

function telegramHost() {
  return (window as Window & { Telegram?: { WebApp?: Record<string, unknown> } }).Telegram
    ?.WebApp
}

describe('useThemeColor', () => {
  beforeEach(() => {
    cleanupTheme()
    setThemeScrimCount(-getThemeScrimCount())
    document.head.innerHTML = ''
    delete (window as Window & { Telegram?: unknown }).Telegram
  })

  afterEach(() => {
    cleanupTheme()
    setThemeScrimCount(-getThemeScrimCount())
    document.head.innerHTML = ''
    delete (window as Window & { Telegram?: unknown }).Telegram
    vi.restoreAllMocks()
  })

  it('creates the theme-color meta tag and keeps the light surface', () => {
    expect(themeColorMeta()).toBeNull()

    const color = syncThemeColor()

    expect(color).toBe(M3_SURFACE_LIGHT)
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_LIGHT)
    expect(document.querySelectorAll(THEME_COLOR_META_SELECTOR)).toHaveLength(1)
  })

  it('reuses an existing meta tag instead of duplicating it', () => {
    const meta = document.createElement('meta')
    meta.setAttribute('name', 'theme-color')
    meta.setAttribute('content', '#f2f2f7')
    document.head.appendChild(meta)

    setThemePreference('dark')
    expect(syncThemeColor()).toBe(M3_SURFACE_DARK)

    expect(document.querySelectorAll(THEME_COLOR_META_SELECTOR)).toHaveLength(1)
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_DARK)
  })

  it('dims the surface while a scrim overlay is open', () => {
    setThemePreference('light')
    expect(setThemeScrimCount(1)).toBe(1)
    expect(getThemeScrimCount()).toBe(1)

    const dimmed = syncThemeColor({ scrimActive: getThemeScrimCount() > 0 })
    expect(dimmed).toBe(dimSurface(M3_SURFACE_LIGHT, 0.36))
    expect(dimmed).not.toBe(M3_SURFACE_LIGHT)
    expect(themeColorMeta()?.getAttribute('content')).toBe(dimmed)

    setThemeScrimCount(-1)
    expect(getThemeScrimCount()).toBe(0)
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_LIGHT)
  })

  it('never allows a negative scrim count from unbalanced overlays', () => {
    setThemeScrimCount(-5)
    expect(getThemeScrimCount()).toBe(0)
  })

  it('honours an explicit surface override', () => {
    expect(syncThemeColor({ surfaceColor: '#123456' })).toBe('#123456')
    expect(themeColorMeta()?.getAttribute('content')).toBe('#123456')
  })

  it('forwards the colour to the Telegram WebApp chrome when available', () => {
    const setHeaderColor = vi.fn()
    const setBackgroundColor = vi.fn()
    ;(window as Window & { Telegram?: unknown }).Telegram = {
      WebApp: { setHeaderColor, setBackgroundColor },
    }

    setThemePreference('dark')
    const color = syncThemeColor()

    expect(color).toBe(M3_SURFACE_DARK)
    expect(setHeaderColor).toHaveBeenCalledWith(M3_SURFACE_DARK)
    expect(setBackgroundColor).toHaveBeenCalledWith(M3_SURFACE_DARK)
  })

  it('ignores a Telegram host without the colour bridges', () => {
    ;(window as Window & { Telegram?: unknown }).Telegram = { WebApp: {} }

    expect(() => syncThemeColor()).not.toThrow()
    expect(telegramHost()).toEqual({})
  })

  it('swallows Telegram bridge failures', () => {
    ;(window as Window & { Telegram?: unknown }).Telegram = {
      WebApp: {
        setHeaderColor: () => {
          throw new Error('unsupported')
        },
        setBackgroundColor: () => {
          throw new Error('unsupported')
        },
      },
    }

    expect(syncThemeColor()).toBe(M3_SURFACE_LIGHT)
  })

  it('darkens only well-formed hex colours', () => {
    expect(dimSurface('#FFFFFF', 0.5)).toBe('#808080')
    expect(dimSurface('#15130E', 0)).toBe('#15130E')
    expect(dimSurface('#15130E', 1)).toBe('#000000')
    expect(dimSurface('rgb(1, 2, 3)', 0.5)).toBe('rgb(1, 2, 3)')
  })

  it('exposes a read-only composable surface', () => {
    const themeColor = useThemeColor()
    expect(typeof themeColor.syncThemeColor).toBe('function')
    expect(typeof themeColor.setThemeScrimCount).toBe('function')
    expect(themeColor.getThemeScrimCount()).toBe(0)
    expect(themeColor.themeColor.value).toBe(M3_SURFACE_LIGHT)
  })

  it('automatically updates theme-color when effective theme changes and preserves scrim state', () => {
    setThemePreference('light')
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_LIGHT)

    setThemePreference('dark')
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_DARK)

    setThemeScrimCount(1)
    expect(themeColorMeta()?.getAttribute('content')).toBe(dimSurface(M3_SURFACE_DARK, 0.56))

    setThemePreference('light')
    expect(themeColorMeta()?.getAttribute('content')).toBe(dimSurface(M3_SURFACE_LIGHT, 0.36))

    setThemeScrimCount(-1)
    expect(themeColorMeta()?.getAttribute('content')).toBe(M3_SURFACE_LIGHT)
  })
})
