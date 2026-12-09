import { useRouter, type RouteLocationRaw, type Router } from 'vue-router'

/**
 * `useSafeBack` — history-aware back navigation.
 *
 * `router.push({ name: 'parent' })` is the wrong primitive: it appends a new
 * entry, so the browser back button keeps bouncing between the same two
 * screens (the `/account` loop). Instead we only pop history when the router
 * recorded a real previous entry, and otherwise replace the current entry with
 * a deterministic fallback. `push()` is never used.
 */

export type BackFallbackLocation = RouteLocationRaw
export type BackNavigationResult = 'back' | 'replace'

type BackCapableRouter = Pick<Router, 'back' | 'replace'>

function currentLocationPath(): string {
  if (typeof window === 'undefined' || !window.location) return ''
  const { pathname, search, hash } = window.location
  return `${pathname ?? ''}${search ?? ''}${hash ?? ''}`
}

function normalizeHistoryTarget(value: string): string {
  if (typeof window === 'undefined') return value
  try {
    const url = new URL(value, window.location.href)
    return `${url.pathname}${url.search}${url.hash}`
  } catch {
    return value
  }
}

function pointsToCurrentEntry(target: string): boolean {
  const current = currentLocationPath()
  const normalized = normalizeHistoryTarget(target)
  if (normalized === current) return true

  // A bare pathname must never be treated as a distinct entry.
  if (typeof window !== 'undefined' && normalized === window.location?.pathname) return true

  return false
}

export function resolveBackNavigation(
  router: BackCapableRouter,
  fallbackLocation: BackFallbackLocation,
): BackNavigationResult {
  if (typeof window !== 'undefined') {
    const back = (window.history?.state as { back?: unknown } | null)?.back
    if (typeof back === 'string' && back.trim().length > 0 && !pointsToCurrentEntry(back.trim())) {
      router.back()
      return 'back'
    }
  }

  router.replace(fallbackLocation)
  return 'replace'
}

export type SafeBack = {
  goBack: () => BackNavigationResult
}

export function useSafeBack(fallbackLocation: BackFallbackLocation): SafeBack {
  const router = useRouter()
  return {
    goBack: () => resolveBackNavigation(router, fallbackLocation),
  }
}
