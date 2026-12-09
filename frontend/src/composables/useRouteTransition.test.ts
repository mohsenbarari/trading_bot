import { mount } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { describe, expect, it } from 'vitest'
import { resolveRouteTransitionName, useRouteTransition } from './useRouteTransition'

const Stub = defineComponent({ template: '<div />' })

function createTestRouter(): Router {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'home', component: Stub, meta: { routeDepth: 1 } },
      { path: '/market', name: 'market', component: Stub, meta: { routeDepth: 1 } },
      { path: '/account', name: 'account', component: Stub, meta: { routeDepth: 1 } },
      { path: '/account/security', name: 'security', component: Stub, meta: { routeDepth: 2 } },
      { path: '/account/security/sessions', name: 'sessions', component: Stub, meta: { routeDepth: 3 } },
    ],
  })
}

async function flushNavigation() {
  await nextTick()
  await new Promise((resolve) => setTimeout(resolve, 0))
  await nextTick()
}

describe('resolveRouteTransitionName', () => {
  it('returns none for reduced motion regardless of depth', () => {
    expect(
      resolveRouteTransitionName({ routeDepth: 3 }, { routeDepth: 1 }, { reducedMotion: true }),
    ).toBe('none')
  })

  it('uses the tab recipe between top-level tabs', () => {
    expect(resolveRouteTransitionName({ routeDepth: 1 }, { routeDepth: 1 })).toBe('m3-route-tab')
    expect(
      resolveRouteTransitionName({ routeDepth: 1 }, { routeDepth: 1 }, { historyDelta: -1 }),
    ).toBe('m3-route-tab')
  })

  it('pushes when the destination is deeper', () => {
    expect(resolveRouteTransitionName({ routeDepth: 2 }, { routeDepth: 1 })).toBe('m3-route-push')
    expect(resolveRouteTransitionName({ routeDepth: 3 }, { routeDepth: 2 })).toBe('m3-route-push')
  })

  it('pops when the destination is shallower or history moved backwards', () => {
    expect(resolveRouteTransitionName({ routeDepth: 1 }, { routeDepth: 2 })).toBe('m3-route-pop')
    expect(resolveRouteTransitionName({ routeDepth: 2 }, { routeDepth: 3 }, { historyDelta: -1 })).toBe(
      'm3-route-pop',
    )
    expect(resolveRouteTransitionName({ routeDepth: 2 }, { routeDepth: 2 }, { historyDelta: -2 })).toBe(
      'm3-route-pop',
    )
  })

  it('keeps same-depth siblings on the tab recipe', () => {
    expect(resolveRouteTransitionName({ routeDepth: 2 }, { routeDepth: 2 })).toBe('m3-route-tab')
    expect(resolveRouteTransitionName({}, {})).toBe('m3-route-tab')
    expect(resolveRouteTransitionName(null, undefined)).toBe('m3-route-tab')
    expect(
      resolveRouteTransitionName({ routeDepth: 2 }, { routeDepth: 2 }, { historyDelta: 1 }),
    ).toBe('m3-route-tab')
  })
})

describe('useRouteTransition', () => {
  it('resolves the transition name for pushes, pops and tab switches', async () => {
    const router = createTestRouter()
    let state!: ReturnType<typeof useRouteTransition>

    const Probe = defineComponent({
      template: '<div />',
      setup() {
        state = useRouteTransition()
        return () => null
      },
    })

    const wrapper = mount(Probe, { global: { plugins: [router] } })
    await router.isReady()
    await flushNavigation()

    await router.push('/market')
    await flushNavigation()
    expect(state.transitionName.value).toBe('m3-route-tab')

    await router.push('/account/security')
    await flushNavigation()
    expect(state.transitionName.value).toBe('m3-route-push')

    await router.push('/account/security/sessions')
    await flushNavigation()
    expect(state.transitionName.value).toBe('m3-route-push')

    router.back()
    await flushNavigation()
    expect(state.transitionName.value).toBe('m3-route-pop')
    expect(typeof state.historyDelta.value).toBe('number')

    wrapper.unmount()
  })

  it('returns none when reduced motion is forced', async () => {
    const router = createTestRouter()
    let state!: ReturnType<typeof useRouteTransition>

    const Probe = defineComponent({
      template: '<div />',
      setup() {
        state = useRouteTransition({ reducedMotion: true })
        return () => null
      },
    })

    const wrapper = mount(Probe, { global: { plugins: [router] } })
    await router.isReady()
    await router.push('/account')
    await flushNavigation()

    expect(state.transitionName.value).toBe('none')
    wrapper.unmount()
  })
})
