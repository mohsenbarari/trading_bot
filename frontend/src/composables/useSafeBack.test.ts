import { mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolveBackNavigation, useSafeBack } from './useSafeBack'

function fakeRouter() {
  return {
    back: vi.fn(),
    replace: vi.fn(),
    push: vi.fn(),
  }
}

afterEach(() => {
  window.history.replaceState(null, '', '/')
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('resolveBackNavigation', () => {
  it('pops a real previous history entry instead of pushing a parent route', () => {
    window.history.replaceState({ back: '/market' }, '', '/account/security')
    const router = fakeRouter()

    expect(resolveBackNavigation(router, '/account')).toBe('back')
    expect(router.back).toHaveBeenCalledTimes(1)
    expect(router.replace).not.toHaveBeenCalled()
    expect(router.push).not.toHaveBeenCalled()
  })

  it('replaces with the fallback when there is no previous entry', () => {
    window.history.replaceState(null, '', '/account/security')
    const router = fakeRouter()

    expect(resolveBackNavigation(router, { name: 'account' })).toBe('replace')
    expect(router.replace).toHaveBeenCalledWith({ name: 'account' })
    expect(router.back).not.toHaveBeenCalled()
    expect(router.push).not.toHaveBeenCalled()
  })

  it('never loops when history state points at the current path', () => {
    window.history.replaceState({ back: '/account/security' }, '', '/account/security')
    const router = fakeRouter()

    expect(resolveBackNavigation(router, '/account')).toBe('replace')
    expect(router.back).not.toHaveBeenCalled()
    expect(router.replace).toHaveBeenCalledWith('/account')
  })

  it('treats absolute URLs, query strings and non-string state safely', () => {
    const router = fakeRouter()

    window.history.replaceState(
      { back: `${window.location.origin}/account/security?tab=1` },
      '',
      '/account/security?tab=1',
    )
    expect(resolveBackNavigation(router, '/account')).toBe('replace')

    window.history.replaceState({ back: 42 }, '', '/account/security')
    expect(resolveBackNavigation(router, '/account')).toBe('replace')

    window.history.replaceState({ back: '   ' }, '', '/account/security')
    expect(resolveBackNavigation(router, '/account')).toBe('replace')

    expect(router.back).not.toHaveBeenCalled()
    expect(router.replace).toHaveBeenCalledTimes(3)
  })
})

describe('useSafeBack', () => {
  it('binds the active router and returns the navigation result', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'home', component: { template: '<div />' } },
        { path: '/account', name: 'account', component: { template: '<div />' } },
      ],
    })
    await router.push('/')
    await router.isReady()
    window.history.replaceState(null, '', '/account')

    const back = vi.spyOn(router, 'back').mockImplementation(() => undefined)
    const replace = vi.spyOn(router, 'replace').mockResolvedValue(undefined)

    let goBack!: () => string
    const Probe = defineComponent({
      template: '<div />',
      setup() {
        goBack = useSafeBack('/').goBack
        return () => null
      },
    })
    const wrapper = mount(Probe, { global: { plugins: [router] } })

    expect(goBack()).toBe('replace')
    expect(replace).toHaveBeenCalledWith('/')
    expect(back).not.toHaveBeenCalled()

    wrapper.unmount()
  })
})
