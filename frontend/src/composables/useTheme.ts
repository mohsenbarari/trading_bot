import { readonly, ref } from 'vue'

export type ThemePreference = 'system' | 'light' | 'dark'
export type EffectiveTheme = 'light' | 'dark'

export const THEME_PREFERENCE_STORAGE_KEY = 'app_theme_mode'
export const THEME_DARK_QUERY = '(prefers-color-scheme: dark)'
export const THEME_PREFERENCES: readonly ThemePreference[] = ['system', 'light', 'dark']

interface MediaQueryListener {
  (event: { matches: boolean }): void
}

interface MediaQueryListLike {
  matches: boolean
  addEventListener?: (type: 'change', listener: MediaQueryListener) => void
  removeEventListener?: (type: 'change', listener: MediaQueryListener) => void
  addListener?: (listener: MediaQueryListener) => void
  removeListener?: (listener: MediaQueryListener) => void
}

const themePreferenceState = ref<ThemePreference>('system')
const effectiveThemeState = ref<EffectiveTheme>('light')

/** Read-only public refs so any component can bind light/dark reactively. */
export const themePreference = readonly(themePreferenceState)
export const effectiveTheme = readonly(effectiveThemeState)

let darkQuery: MediaQueryListLike | null = null
let darkQueryListener: MediaQueryListener | null = null
let initialized = false
const themeChangeListeners = new Set<(effective: EffectiveTheme) => void>()

export function onThemeChange(listener: (effective: EffectiveTheme) => void): () => void {
  themeChangeListeners.add(listener)
  return () => {
    themeChangeListeners.delete(listener)
  }
}

function notifyThemeChange(effective: EffectiveTheme): void {
  for (const listener of [...themeChangeListeners]) {
    try {
      listener(effective)
    } catch {
      // Isolate listener errors so theme updates always settle.
    }
  }
}

export function isThemePreference(value: unknown): value is ThemePreference {
  return typeof value === 'string' && (THEME_PREFERENCES as readonly string[]).includes(value)
}

function resolveMatchMedia(): ((query: string) => MediaQueryListLike | null) | null {
  try {
    if (typeof window === 'undefined') return null
    const matchMedia = window.matchMedia
    if (typeof matchMedia !== 'function') return null
    return (query: string) => matchMedia.call(window, query) as MediaQueryListLike
  } catch {
    return null
  }
}

/** System colour-scheme probe that never throws in jsdom / WebKit shells. */
export function getSystemTheme(): EffectiveTheme {
  const matchMedia = resolveMatchMedia()
  if (!matchMedia) return 'light'
  try {
    return matchMedia(THEME_DARK_QUERY)?.matches ? 'dark' : 'light'
  } catch {
    return 'light'
  }
}

export function readStoredThemePreference(): ThemePreference {
  try {
    const stored = window.localStorage?.getItem(THEME_PREFERENCE_STORAGE_KEY)
    return isThemePreference(stored) ? stored : 'system'
  } catch {
    return 'system'
  }
}

function storeThemePreference(mode: ThemePreference): void {
  try {
    window.localStorage?.setItem(THEME_PREFERENCE_STORAGE_KEY, mode)
  } catch {
    // Private mode / blocked storage keeps the in-memory preference only.
  }
}

export function resolveEffectiveTheme(mode: ThemePreference): EffectiveTheme {
  return mode === 'system' ? getSystemTheme() : mode
}

function applyDocumentTheme(mode: ThemePreference, effective: EffectiveTheme): void {
  if (typeof document === 'undefined') return
  const root = document.documentElement
  if (!root) return
  root.setAttribute('data-theme', effective)
  root.setAttribute('data-theme-mode', mode)
  try {
    root.style.colorScheme = effective
  } catch {
    // Older engines expose colorScheme as read-only; the CSS token wins.
  }
  notifyThemeChange(effective)
}

function currentSystemListener(): MediaQueryListener {
  darkQueryListener ??= () => {
    if (themePreferenceState.value !== 'system') return
    const effective = getSystemTheme()
    effectiveThemeState.value = effective
    applyDocumentTheme('system', effective)
  }
  return darkQueryListener
}

function attachSystemListener(): void {
  const matchMedia = resolveMatchMedia()
  if (!matchMedia) return
  try {
    const query = matchMedia(THEME_DARK_QUERY)
    if (!query) return
    const listener = currentSystemListener()
    if (typeof query.addEventListener === 'function') {
      query.addEventListener('change', listener)
    } else if (typeof query.addListener === 'function') {
      query.addListener(listener)
    }
    darkQuery = query
  } catch {
    darkQuery = null
  }
}

function detachSystemListener(): void {
  const query = darkQuery
  const listener = darkQueryListener
  darkQuery = null
  if (!query || !listener) return
  try {
    if (typeof query.removeEventListener === 'function') {
      query.removeEventListener('change', listener)
    } else if (typeof query.removeListener === 'function') {
      query.removeListener(listener)
    }
  } catch {
    // A replaced MediaQueryList cannot be detached; nothing else to release.
  }
}

export function setThemePreference(mode: ThemePreference): EffectiveTheme {
  const next: ThemePreference = isThemePreference(mode) ? mode : 'system'
  themePreferenceState.value = next
  storeThemePreference(next)
  const effective = resolveEffectiveTheme(next)
  effectiveThemeState.value = effective
  applyDocumentTheme(next, effective)
  return effective
}

/** Read the already-resolved theme without touching storage or the DOM. */
export function getEffectiveTheme(): EffectiveTheme {
  return effectiveThemeState.value
}

export function initTheme(preference?: ThemePreference): EffectiveTheme {
  if (!initialized) {
    attachSystemListener()
    initialized = true
  }
  if (preference !== undefined) {
    return setThemePreference(preference)
  }
  const stored = readStoredThemePreference()
  return setThemePreference(stored)
}

export function cleanupTheme(): void {
  detachSystemListener()
  darkQueryListener = null
  initialized = false
  themePreferenceState.value = 'system'
  effectiveThemeState.value = 'light'
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('data-theme-mode')
  }
}

export function useTheme() {
  return {
    themePreference,
    effectiveTheme,
    setThemePreference,
    initTheme,
    cleanupTheme,
  }
}
