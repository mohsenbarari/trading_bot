import { onBeforeUnmount, readonly, ref, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

/**
 * `useRouteTransition` — M3 directional route transitions.
 *
 * `resolveRouteTransitionName` is a pure decision function so Stage 3 can wire
 * the result into `<RouterView v-slot>` inside `App.vue` and unit-test every
 * branch without a router. The composable is the thin, subscription-owning
 * adapter used by the shell.
 */

export type RouteTransitionName = 'none' | 'm3-route-tab' | 'm3-route-push' | 'm3-route-pop'

export type RouteTransitionMeta = {
  /** 1 = top-level tab, 2 = child/detail screen, 3+ = deeper stacks. */
  routeDepth?: number
}

export type RouteTransitionOptions = {
  reducedMotion?: boolean
  historyDelta?: number
}

export const M3_ROUTE_TRANSITION_TAB = 'm3-route-tab' as const
export const M3_ROUTE_TRANSITION_PUSH = 'm3-route-push' as const
export const M3_ROUTE_TRANSITION_POP = 'm3-route-pop' as const
export const M3_ROUTE_TRANSITION_NONE = 'none' as const
export const DEFAULT_ROUTE_DEPTH = 1

export function prefersReducedMotion(): boolean {
  return Boolean(
    typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)')?.matches,
  )
}

function resolveDepth(meta: RouteTransitionMeta | null | undefined): number {
  const depth = meta?.routeDepth
  if (typeof depth !== 'number' || !Number.isFinite(depth)) return DEFAULT_ROUTE_DEPTH
  return Math.max(1, Math.trunc(depth))
}

/**
 * Decide which M3 transition recipe a navigation should use.
 *
 * - Reduced motion always wins: no animated shell.
 * - Two top-level tabs (depth 1) use the fade-through tab recipe.
 * - Deeper destinations push; shallower destinations (or an explicit back
 *   `historyDelta < 0`) pop.
 * - Same-depth siblings without a parent/child relationship are tabs.
 */
export function resolveRouteTransitionName(
  toMeta: RouteTransitionMeta | null | undefined,
  fromMeta: RouteTransitionMeta | null | undefined,
  options: RouteTransitionOptions = {},
): RouteTransitionName {
  if (options.reducedMotion) return M3_ROUTE_TRANSITION_NONE

  const toDepth = resolveDepth(toMeta)
  const fromDepth = resolveDepth(fromMeta)
  const historyDelta = options.historyDelta ?? 0

  if (toDepth === 1 && fromDepth === 1) return M3_ROUTE_TRANSITION_TAB
  if (toDepth < fromDepth) return M3_ROUTE_TRANSITION_POP
  if (historyDelta < 0) return M3_ROUTE_TRANSITION_POP
  if (toDepth > fromDepth) return M3_ROUTE_TRANSITION_PUSH

  return M3_ROUTE_TRANSITION_TAB
}

function readHistoryPosition(): number | null {
  if (typeof window === 'undefined') return null
  const position = (window.history?.state as { position?: unknown } | null)?.position
  return typeof position === 'number' && Number.isFinite(position) ? position : null
}

export type RouteTransitionState = {
  transitionName: Readonly<Ref<RouteTransitionName>>
  historyDelta: Readonly<Ref<number>>
}

/**
 * Ready-to-wire composable for Stage 3 `App.vue`: returns the transition name
 * for the <Transition> wrapping `<RouterView>` and the last history delta.
 */
export function useRouteTransition(options: { reducedMotion?: boolean } = {}): RouteTransitionState {
  const router = useRouter()
  const route = useRoute()

  const isReducedMotion = () => options.reducedMotion ?? prefersReducedMotion()
  const initialMeta = (route?.meta ?? {}) as RouteTransitionMeta
  let previousMeta: RouteTransitionMeta = initialMeta

  const transitionName = ref<RouteTransitionName>(
    resolveRouteTransitionName(initialMeta, initialMeta, { reducedMotion: isReducedMotion() }),
  )
  const historyDelta = ref(0)
  let previousPosition = readHistoryPosition()

  const resolveHistoryDelta = () => {
    const position = readHistoryPosition()
    const delta =
      position !== null && previousPosition !== null ? position - previousPosition : 0
    previousPosition = position
    historyDelta.value = delta
    return delta
  }

  // Routers supplied by unit tests may only expose `isReady`/`currentRoute`, so
  // the navigation hook is optional and a reactive route watcher takes over.
  const hasAfterEachHook = typeof router?.afterEach === 'function'
  const stopNavigationHook = hasAfterEachHook
    ? router.afterEach((to, from) => {
        const delta = resolveHistoryDelta()
        transitionName.value = resolveRouteTransitionName(
          to.meta as RouteTransitionMeta,
          from.meta as RouteTransitionMeta,
          { reducedMotion: isReducedMotion(), historyDelta: delta },
        )
      })
    : undefined

  const stopRouteWatch = hasAfterEachHook
    ? undefined
    : watch(
        () => [route?.path, (route?.meta as RouteTransitionMeta | undefined)?.routeDepth] as const,
        () => {
          const delta = resolveHistoryDelta()
          const nextMeta = (route?.meta ?? {}) as RouteTransitionMeta
          transitionName.value = resolveRouteTransitionName(nextMeta, previousMeta, {
            reducedMotion: isReducedMotion(),
            historyDelta: delta,
          })
          previousMeta = nextMeta
        },
      )

  onBeforeUnmount(() => {
    if (typeof stopNavigationHook === 'function') stopNavigationHook()
    if (typeof stopRouteWatch === 'function') stopRouteWatch()
  })

  return {
    transitionName: readonly(transitionName),
    historyDelta: readonly(historyDelta),
  }
}
