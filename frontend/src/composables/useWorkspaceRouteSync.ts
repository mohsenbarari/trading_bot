import { getCurrentInstance, nextTick, onBeforeUnmount, onMounted, ref, type Ref } from 'vue'

/**
 * Shared route/scroll canonicalization for the owner workspaces.
 *
 * Both `CustomerWorkspaceView` and `AccountantWorkspaceView` expose the same
 * master/detail surface: a search term, a filter chip group, a remembered list
 * scroll offset and a detail tab. Historically each view re-implemented the
 * canonical query writer and attached a raw `scroll` listener that called
 * `router.replace()` on every scroll tick (P1-6). This composable centralizes
 * the behavior, keeps the reactive scroll offset local, and only settles the
 * URL after a short debounce.
 */

export const CANONICAL_QUERY_KEYS = ['q', 'filter', 'scroll', 'tab'] as const
export const LEGACY_QUERY_KEYS = ['panel', 'section', 'listScroll'] as const
export const WORKSPACE_SCROLL_SYNC_DELAY_MS = 150
export const WORKSPACE_SCROLL_SELECTOR = '.app-route-scroll'
export const DEFAULT_WORKSPACE_FILTER = 'all'
export const DEFAULT_WORKSPACE_TAB = 'profile'

export type WorkspaceQuery = Record<string, unknown>
export type WorkspaceCanonicalQuery = Record<string, string>

export interface WorkspaceRouteLike {
  query: WorkspaceQuery
  params?: Record<string, unknown>
}

export interface WorkspaceRouterLike {
  replace: (location: Record<string, unknown>) => unknown
}

export interface WorkspaceRouteSyncOptions {
  route: WorkspaceRouteLike
  router: WorkspaceRouterLike
  filterOptions?: readonly string[]
  defaultFilter?: string
  tabOptions?: readonly string[] | (() => readonly string[])
  defaultTab?: string
  hasDetail?: () => boolean
  canonicalTab?: (value: string) => string
  isNavigationLocked?: () => boolean
  resolveLocation?: (query: WorkspaceCanonicalQuery) => Record<string, unknown>
  readScrollTop?: () => number
  writeScrollTop?: (value: number) => void
  shouldCaptureScroll?: () => boolean
  onLegacyValues?: (values: { panel: string; section: string }) => void
  scrollSyncDelayMs?: number
}

export interface WorkspaceRouteSync {
  searchQuery: Ref<string>
  relationFilter: Ref<string>
  savedScroll: Ref<number>
  requestedTabFromRoute: () => string
  canonicalTab: (value: string) => string
  buildCanonicalQuery: (overrides?: { tab?: string; includeTab?: boolean }) => WorkspaceCanonicalQuery
  syncCanonicalQuery: (overrides?: { tab?: string; includeTab?: boolean }) => boolean
  syncFromRoute: () => { scrollChanged: boolean; tab: string }
  captureScroll: () => number
  restoreScroll: () => Promise<void>
  scheduleCanonicalSync: () => void
  attachScrollListener: () => void
  detachScrollListener: () => void
  clearFilters: () => void
}

export function workspaceQueryValue(query: WorkspaceQuery, key: string): string {
  const value = query[key]
  if (Array.isArray(value)) return String(value[0] ?? '')
  return value == null ? '' : String(value)
}

export function normalizeWorkspaceSearch(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  return value == null ? '' : String(value).trim()
}

export function parseWorkspaceScroll(value: unknown): number {
  const parsed = Number(value)
  return Number.isFinite(parsed) && parsed > 0 ? Math.round(parsed) : 0
}

export function serializeWorkspaceQuery(query: WorkspaceQuery): string {
  return JSON.stringify(
    Object.keys(query)
      .sort()
      .map((key) => {
        const value = query[key]
        return [key, Array.isArray(value) ? value.map(String) : value == null ? null : String(value)]
      }),
  )
}

export function resolveRouteScrollTarget(
  selector: string = WORKSPACE_SCROLL_SELECTOR,
): HTMLElement | Window | null {
  if (typeof document === 'undefined') return typeof window === 'undefined' ? null : window
  const element = document.querySelector<HTMLElement>(selector)
  if (element) return element
  if (typeof window === 'undefined') return null
  return window
}

export function readRouteScrollTop(selector: string = WORKSPACE_SCROLL_SELECTOR): number {
  const target = resolveRouteScrollTarget(selector)
  if (target instanceof HTMLElement) return target.scrollTop
  if (typeof window === 'undefined') return 0
  return Math.max(
    window.scrollY ?? 0,
    document.documentElement?.scrollTop ?? 0,
    document.body?.scrollTop ?? 0,
  )
}

export function writeRouteScrollTop(value: number, selector: string = WORKSPACE_SCROLL_SELECTOR): void {
  const target = resolveRouteScrollTarget(selector)
  if (target instanceof HTMLElement) {
    target.scrollTop = Math.max(0, Math.round(value))
    return
  }
  if (typeof window !== 'undefined') window.scrollTo(0, Math.max(0, Math.round(value)))
}

export function useWorkspaceRouteSync(options: WorkspaceRouteSyncOptions): WorkspaceRouteSync {
  const filterOptions = options.filterOptions ?? []
  const defaultFilter = options.defaultFilter ?? DEFAULT_WORKSPACE_FILTER
  const defaultTab = options.defaultTab ?? DEFAULT_WORKSPACE_TAB
  const scrollSyncDelayMs = options.scrollSyncDelayMs ?? WORKSPACE_SCROLL_SYNC_DELAY_MS

  function legacyRouteValues(): { panel: string; section: string } {
    return {
      panel: workspaceQueryValue(options.route.query, 'panel'),
      section: workspaceQueryValue(options.route.query, 'section'),
    }
  }

  function tabOptionKeys(): readonly string[] {
    return typeof options.tabOptions === 'function' ? options.tabOptions() : (options.tabOptions ?? [])
  }

  function normalizeFilter(value: string): string {
    return value && filterOptions.includes(value) ? value : defaultFilter
  }

  const initialQuery = options.route.query
  const initialLegacy = legacyRouteValues()
  const initialPending = [initialLegacy.panel, initialLegacy.section].includes('pending')

  const initialFilter = workspaceQueryValue(initialQuery, 'filter')
  const searchQuery = ref(normalizeWorkspaceSearch(workspaceQueryValue(initialQuery, 'q')))
  const relationFilter = ref(
    normalizeFilter(
      filterOptions.includes(initialFilter)
        ? initialFilter
        : initialPending
          ? 'pending'
          : defaultFilter,
    ),
  )
  const savedScroll = ref(
    parseWorkspaceScroll(
      workspaceQueryValue(initialQuery, 'scroll') || workspaceQueryValue(initialQuery, 'listScroll'),
    ),
  )

  function canonicalTab(value: string): string {
    if (options.canonicalTab) return options.canonicalTab(value)
    return tabOptionKeys().includes(value) ? value : ''
  }

  function requestedTabFromRoute(): string {
    const canonical = workspaceQueryValue(options.route.query, 'tab')
    if (canonicalTab(canonical)) return canonical
    const legacy = [
      workspaceQueryValue(options.route.query, 'panel'),
      workspaceQueryValue(options.route.query, 'section'),
    ].find((value) => canonicalTab(value) !== '')
    return legacy ?? ''
  }

  function buildCanonicalQuery(
    overrides: { tab?: string; includeTab?: boolean } = {},
  ): WorkspaceCanonicalQuery {
    const query: WorkspaceCanonicalQuery = {}
    const normalizedSearch = searchQuery.value.trim()
    if (normalizedSearch) query.q = normalizedSearch

    const normalizedFilter = normalizeFilter(relationFilter.value)
    if (normalizedFilter !== defaultFilter) query.filter = normalizedFilter

    const normalizedScroll = Math.max(0, Math.round(savedScroll.value || 0))
    if (normalizedScroll > 0) query.scroll = String(normalizedScroll)

    const includeTab = overrides.includeTab ?? (options.hasDetail ? options.hasDetail() : false)
    const tab = canonicalTab(overrides.tab ?? requestedTabFromRoute())
    if (includeTab && tab && tab !== defaultTab) query.tab = tab

    return query
  }

  let lastReplaceSignature = ''

  function syncCanonicalQuery(overrides: { tab?: string; includeTab?: boolean } = {}): boolean {
    if (options.isNavigationLocked?.()) return false
    const canonicalQuery = buildCanonicalQuery(overrides)
    const canonicalSignature = serializeWorkspaceQuery(canonicalQuery)
    const currentSignature = serializeWorkspaceQuery(options.route.query)
    if (currentSignature === canonicalSignature) {
      lastReplaceSignature = ''
      return false
    }
    const replaceSignature = `${currentSignature}->${canonicalSignature}`
    if (replaceSignature === lastReplaceSignature) return false
    lastReplaceSignature = replaceSignature
    const location = options.resolveLocation
      ? options.resolveLocation(canonicalQuery)
      : { query: canonicalQuery }
    void options.router.replace(location)
    return true
  }

  function readScrollTopValue(): number {
    return options.readScrollTop ? options.readScrollTop() : readRouteScrollTop()
  }

  function writeScrollTopValue(value: number): void {
    if (options.writeScrollTop) {
      options.writeScrollTop(value)
      return
    }
    writeRouteScrollTop(value)
  }

  function captureScroll(): number {
    const next = Math.max(0, Math.round(readScrollTopValue()))
    savedScroll.value = next
    return next
  }

  async function restoreScroll(): Promise<void> {
    await nextTick()
    writeScrollTopValue(savedScroll.value)
  }

  let scrollTimer: ReturnType<typeof setTimeout> | null = null
  let scrollTarget: HTMLElement | Window | null = null

  function clearScrollTimer(): void {
    if (scrollTimer === null) return
    clearTimeout(scrollTimer)
    scrollTimer = null
  }

  /**
   * P1-6: raw scroll ticks only move the local offset. The URL settles after a
   * short idle debounce, so a flick on a long list issues one `router.replace`
   * instead of one per frame.
   */
  function scheduleCanonicalSync(): void {
    if (typeof setTimeout !== 'function') return
    clearScrollTimer()
    scrollTimer = setTimeout(() => {
      scrollTimer = null
      syncCanonicalQuery()
    }, scrollSyncDelayMs)
  }

  function handleScroll(): void {
    if (options.shouldCaptureScroll && !options.shouldCaptureScroll()) return
    captureScroll()
    scheduleCanonicalSync()
  }

  function attachScrollListener(): void {
    detachScrollListener()
    scrollTarget = resolveRouteScrollTarget()
    scrollTarget?.addEventListener('scroll', handleScroll, { passive: true })
  }

  function detachScrollListener(): void {
    scrollTarget?.removeEventListener('scroll', handleScroll)
    scrollTarget = null
  }

  function syncFromRoute(): { scrollChanged: boolean; tab: string } {
    const { panel, section } = legacyRouteValues()
    const nextSearch = normalizeWorkspaceSearch(workspaceQueryValue(options.route.query, 'q'))
    const canonicalFilter = workspaceQueryValue(options.route.query, 'filter')
    const legacyPending = [panel, section].includes('pending')
    const nextFilter = normalizeFilter(
      filterOptions.includes(canonicalFilter)
        ? canonicalFilter
        : legacyPending
          ? 'pending'
          : defaultFilter,
    )
    const nextScroll = parseWorkspaceScroll(
      workspaceQueryValue(options.route.query, 'scroll') ||
        workspaceQueryValue(options.route.query, 'listScroll'),
    )
    const scrollChanged = savedScroll.value !== nextScroll

    if (searchQuery.value !== nextSearch) searchQuery.value = nextSearch
    if (relationFilter.value !== nextFilter) relationFilter.value = nextFilter
    if (scrollChanged) savedScroll.value = nextScroll
    if (panel || section) options.onLegacyValues?.({ panel, section })

    syncCanonicalQuery()
    return { scrollChanged, tab: requestedTabFromRoute() }
  }

  function clearFilters(): void {
    searchQuery.value = ''
    relationFilter.value = defaultFilter
  }

  if (getCurrentInstance()) {
    onMounted(attachScrollListener)
    onBeforeUnmount(() => {
      clearScrollTimer()
      detachScrollListener()
    })
  }

  return {
    searchQuery,
    relationFilter,
    savedScroll,
    requestedTabFromRoute,
    canonicalTab,
    buildCanonicalQuery,
    syncCanonicalQuery,
    syncFromRoute,
    captureScroll,
    restoreScroll,
    scheduleCanonicalSync,
    attachScrollListener,
    detachScrollListener,
    clearFilters,
  }
}

