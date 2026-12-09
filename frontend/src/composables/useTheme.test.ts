import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  THEME_DARK_QUERY,
  THEME_PREFERENCE_STORAGE_KEY,
  cleanupTheme,
  getEffectiveTheme,
  getSystemTheme,
  initTheme,
  isThemePreference,
  readStoredThemePreference,
  resolveEffectiveTheme,
  setThemePreference,
  useTheme,
} from './useTheme'

type MediaListener = (event: { matches: boolean }) => void

let mediaListeners: MediaListener[] = []
let mediaRemovals: MediaListener[] = []
let systemDark = false
let legacyMediaQuery = false

function stubMatchMedia(options: { dark?: boolean; legacy?: boolean } = {}): void {
  systemDark = options.dark ?? false
  legacyMediaQuery = options.legacy ?? false
  mediaListeners = []
  mediaRemovals = []

  const matchMedia = vi.fn((query: string) => {
    const list: Record<string, unknown> = {
      media: query,
      matches: query === THEME_DARK_QUERY ? systemDark : false,
      onchange: null,
      dispatchEvent: () => true,
    }
    if (legacyMediaQuery) {
      list.addListener = (listener: MediaListener) => mediaListeners.push(listener)
      list.removeListener = (listener: MediaListener) => mediaRemovals.push(listener)
    } else {
      list.addEventListener = (type: string, listener: MediaListener) => {
        if (type === 'change') mediaListeners.push(listener)
      }
      list.removeEventListener = (type: string, listener: MediaListener) => {
        if (type === 'change') mediaRemovals.push(listener)
      }
    }
    return list
  })

  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: matchMedia,
  })
}

function removeMatchMedia(): void {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: undefined,
  })
}

function emitSystemChange(dark: boolean): void {
  systemDark = dark
  for (const listener of [...mediaListeners]) listener({ matches: dark })
}

describe('useTheme', () => {
  beforeEach(() => {
    cleanupTheme()
    window.localStorage.clear()
    stubMatchMedia({ dark: false })
  })

  afterEach(() => {
    cleanupTheme()
    vi.restoreAllMocks()
  })

  it('exposes a typed preference contract with a system default', () => {
    expect(isThemePreference('system')).toBe(true)
    expect(isThemePreference('light')).toBe(true)
    expect(isThemePreference('dark')).toBe(true)
    expect(isThemePreference('sepia')).toBe(false)
    expect(isThemePreference(null)).toBe(false)

    const theme = useTheme()
    expect(theme.themePreference.value).toBe('system')
    expect(theme.effectiveTheme.value).toBe('light')
    expect(readStoredThemePreference()).toBe('system')
  })

  it('resolves the effective theme from the stored preference', () => {
    window.localStorage.setItem(THEME_PREFERENCE_STORAGE_KEY, 'dark')
    expect(readStoredThemePreference()).toBe('dark')
    expect(initTheme()).toBe('dark')
    expect(getEffectiveTheme()).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme-mode')).toBe('dark')
  })

  it('falls back to system when storage holds an unknown value or throws', () => {
    window.localStorage.setItem(THEME_PREFERENCE_STORAGE_KEY, 'sepia')
    expect(readStoredThemePreference()).toBe('system')

    vi.spyOn(window.localStorage.__proto__, 'getItem').mockImplementationOnce(() => {
      throw new Error('blocked storage')
    })
    expect(readStoredThemePreference()).toBe('system')
  })

  it('follows the system colour scheme while the preference is system', () => {
    stubMatchMedia({ dark: true })
    expect(getSystemTheme()).toBe('dark')
    expect(initTheme()).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme-mode')).toBe('system')

    emitSystemChange(false)

    expect(getEffectiveTheme()).toBe('light')
    expect(document.documentElement.getAttribute('data-theme')).toBe('light')
    expect(document.documentElement.getAttribute('data-theme-mode')).toBe('system')
  })

  it('locks an explicit preference and stops tracking system changes', () => {
    stubMatchMedia({ dark: true })
    initTheme()

    expect(setThemePreference('light')).toBe('light')
    expect(window.localStorage.getItem(THEME_PREFERENCE_STORAGE_KEY)).toBe('light')
    expect(document.documentElement.getAttribute('data-theme')).toBe('light')
    expect(document.documentElement.getAttribute('data-theme-mode')).toBe('light')

    emitSystemChange(true)
    expect(getEffectiveTheme()).toBe('light')

    expect(setThemePreference('dark')).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark')
  })

  it('ignores an invalid preference and keeps the contract closed', () => {
    expect(setThemePreference('neon' as 'dark')).toBe('light')
    expect(window.localStorage.getItem(THEME_PREFERENCE_STORAGE_KEY)).toBe('system')
  })

  it('supports the legacy addListener API used by older WebKit builds', () => {
    stubMatchMedia({ dark: false, legacy: true })
    expect(initTheme()).toBe('light')
    expect(mediaListeners).toHaveLength(1)

    emitSystemChange(true)

    expect(getEffectiveTheme()).toBe('dark')
    cleanupTheme()
    expect(mediaRemovals).toHaveLength(1)
    expect(document.documentElement.hasAttribute('data-theme')).toBe(false)
  })

  it('degrades gracefully when matchMedia is unavailable', () => {
    removeMatchMedia()

    expect(getSystemTheme()).toBe('light')
    expect(resolveEffectiveTheme('system')).toBe('light')
    expect(initTheme()).toBe('light')
    expect(setThemePreference('dark')).toBe('dark')
    expect(getEffectiveTheme()).toBe('dark')
  })

  it('survives a throwing matchMedia implementation', () => {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: () => {
        throw new Error('unsupported query')
      },
    })

    expect(getSystemTheme()).toBe('light')
  })

  it('persists storage failures without breaking the in-memory preference', () => {
    vi.spyOn(window.localStorage.__proto__, 'setItem').mockImplementationOnce(() => {
      throw new Error('quota exceeded')
    })

    expect(setThemePreference('dark')).toBe('dark')
    expect(getEffectiveTheme()).toBe('dark')
  })

  it('restores the default state for test isolation', () => {
    initTheme('dark')
    cleanupTheme()

    const theme = useTheme()
    expect(theme.themePreference.value).toBe('system')
    expect(theme.effectiveTheme.value).toBe('light')
    expect(document.documentElement.hasAttribute('data-theme-mode')).toBe(false)
  })
})
