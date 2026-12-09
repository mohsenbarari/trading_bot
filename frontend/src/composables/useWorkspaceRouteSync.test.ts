import { mount } from '@vue/test-utils'
import { defineComponent, h, shallowRef } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  serializeWorkspaceQuery,
  useWorkspaceRouteSync,
  type WorkspaceQuery,
  type WorkspaceRouteSync,
  type WorkspaceRouteSyncOptions,
} from './useWorkspaceRouteSync'

const RELATION_FILTERS = ['all', 'active', 'pending', 'inactive'] as const
const DETAIL_TABS = ['profile', 'duty', 'sessions'] as const

function createRoute(initialQuery: WorkspaceQuery = {}) {
  const query = shallowRef<WorkspaceQuery>({ ...initialQuery })
  const route = {
    get query() {
      return query.value
    },
    set query(next: WorkspaceQuery) {
      query.value = next
    },
  }
  return { route, query }
}

function createRouter() {
  const replace = vi.fn()
  return { router: { replace }, replace }
}

function mountHarness(options: WorkspaceRouteSyncOptions) {
  const holder: { api: WorkspaceRouteSync | null } = { api: null }
  const Harness = defineComponent({
    setup() {
      holder.api = useWorkspaceRouteSync(options)
      return () => h('div', { class: 'harness' })
    },
  })
  const wrapper = mount(Harness, { attachTo: document.body })
  if (!holder.api) throw new Error('useWorkspaceRouteSync did not initialize')
  return { wrapper, api: holder.api }
}

function routeScrollContainer() {
  const element = document.createElement('main')
  element.className = 'app-route-scroll'
  document.body.append(element)
  return element
}

describe('useWorkspaceRouteSync', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
  })

  afterEach(() => {
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it('normalizes legacy listScroll, panel, and section into the canonical context', () => {
    const { route } = createRoute({
      listScroll: '120',
      panel: 'pending',
      section: 'sessions',
      tab: 'nope',
    })
    const { router } = createRouter()

    const { wrapper, api } = mountHarness({
      route,
      router,
      filterOptions: RELATION_FILTERS,
      tabOptions: DETAIL_TABS,
      hasDetail: () => true,
    })

    expect(api.searchQuery.value).toBe('')
    expect(api.relationFilter.value).toBe('pending')
    expect(api.savedScroll.value).toBe(120)
    expect(api.requestedTabFromRoute()).toBe('sessions')
    expect(api.buildCanonicalQuery()).toEqual({
      filter: 'pending',
      scroll: '120',
      tab: 'sessions',
    })

    wrapper.unmount()
  })

  it('prefers canonical params over legacy aliases and trims the search term', () => {
    const { route } = createRoute({
      q: '  مشتری  ',
      filter: 'active',
      scroll: '12',
      listScroll: '99',
      tab: 'duty',
      section: 'sessions',
    })
    const { router } = createRouter()

    const { wrapper, api } = mountHarness({
      route,
      router,
      filterOptions: RELATION_FILTERS,
      tabOptions: DETAIL_TABS,
      hasDetail: () => true,
    })

    expect(api.searchQuery.value).toBe('مشتری')
    expect(api.relationFilter.value).toBe('active')
    expect(api.savedScroll.value).toBe(12)
    expect(api.requestedTabFromRoute()).toBe('duty')
    expect(serializeWorkspaceQuery(api.buildCanonicalQuery())).toBe(
      serializeWorkspaceQuery({ q: 'مشتری', filter: 'active', scroll: '12', tab: 'duty' }),
    )

    wrapper.unmount()
  })

  it('does not hammer router.replace during a rapid scroll burst and cleans up on unmount', async () => {
    vi.useFakeTimers()
    const scrollContainer = routeScrollContainer()
    const { route } = createRoute({})
    const { router, replace } = createRouter()

    const { wrapper } = mountHarness({
      route,
      router,
      filterOptions: RELATION_FILTERS,
      tabOptions: DETAIL_TABS,
      scrollSyncDelayMs: 150,
    })

    for (let tick = 1; tick <= 20; tick += 1) {
      scrollContainer.scrollTop = tick * 24
      scrollContainer.dispatchEvent(new Event('scroll'))
      await vi.advanceTimersByTimeAsync(10)
    }

    expect(replace).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(200)
    expect(replace).toHaveBeenCalledTimes(1)
    expect(replace).toHaveBeenLastCalledWith({ query: { scroll: '480' } })

    wrapper.unmount()
    expect(vi.getTimerCount()).toBe(0)

    scrollContainer.scrollTop = 840
    scrollContainer.dispatchEvent(new Event('scroll'))
    await vi.advanceTimersByTimeAsync(400)
    expect(replace).toHaveBeenCalledTimes(1)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('keeps router.replace idempotent for an already canonical query', () => {
    const { route } = createRoute({ scroll: '40' })
    const { router, replace } = createRouter()

    const { wrapper, api } = mountHarness({
      route,
      router,
      filterOptions: RELATION_FILTERS,
      tabOptions: DETAIL_TABS,
    })

    expect(api.syncCanonicalQuery()).toBe(false)
    expect(replace).not.toHaveBeenCalled()

    route.query = {}
    expect(api.syncCanonicalQuery()).toBe(true)
    expect(replace).toHaveBeenCalledTimes(1)

    // The router mock never rewrites `route.query`, so the serialized
    // signature guard must suppress the duplicate replace.
    expect(api.syncCanonicalQuery()).toBe(false)
    expect(replace).toHaveBeenCalledTimes(1)

    route.query = { scroll: '40' }
    expect(api.syncCanonicalQuery()).toBe(false)
    expect(replace).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })

  it('captures and restores the routed scroll container through the shared helpers', async () => {
    const scrollContainer = routeScrollContainer()
    const { route } = createRoute({})
    const { router } = createRouter()

    const { wrapper, api } = mountHarness({
      route,
      router,
      filterOptions: RELATION_FILTERS,
      tabOptions: DETAIL_TABS,
    })

    scrollContainer.scrollTop = 96
    expect(api.captureScroll()).toBe(96)
    expect(api.savedScroll.value).toBe(96)

    scrollContainer.scrollTop = 0
    await api.restoreScroll()
    expect(scrollContainer.scrollTop).toBe(96)

    wrapper.unmount()
  })
})
