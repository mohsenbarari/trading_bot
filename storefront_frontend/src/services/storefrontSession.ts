/** Per-tenant localStorage session storage with Safari-private-mode safety. */

export interface StorefrontSessionTokens {
  access_token: string
  refresh_token: string
}

const STORAGE_PREFIX = 'storefront_session'

function storageAvailable(): Storage | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null
    return window.localStorage
  } catch {
    return null
  }
}

export function getStorefrontStorageScope(): string {
  const host =
    typeof window !== 'undefined' && window.location?.host
      ? window.location.host.toLowerCase()
      : 'localhost'
  return `${STORAGE_PREFIX}:${host}`
}

function isTokenRecord(value: unknown): value is StorefrontSessionTokens {
  if (typeof value !== 'object' || value === null) return false
  const record = value as Record<string, unknown>
  return (
    typeof record.access_token === 'string' &&
    record.access_token.length > 0 &&
    typeof record.refresh_token === 'string' &&
    record.refresh_token.length > 0
  )
}

export function readStoredSession(): StorefrontSessionTokens | null {
  const storage = storageAvailable()
  if (!storage) return null
  try {
    const raw = storage.getItem(getStorefrontStorageScope())
    if (!raw) return null
    const parsed: unknown = JSON.parse(raw)
    return isTokenRecord(parsed) ? parsed : null
  } catch {
    return null
  }
}

export function writeStoredSession(tokens: StorefrontSessionTokens): void {
  const storage = storageAvailable()
  if (!storage) return
  try {
    storage.setItem(getStorefrontStorageScope(), JSON.stringify(tokens))
  } catch {
    // Quota or private-mode failures must never break the app.
  }
}

export function clearStoredSession(): void {
  const storage = storageAvailable()
  if (!storage) return
  try {
    storage.removeItem(getStorefrontStorageScope())
  } catch {
    // Ignore restricted storage failures.
  }
}
