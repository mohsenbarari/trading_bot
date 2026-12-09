import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, reactive } from 'vue'

const apiFetchMock = vi.fn()
const routeState = reactive({ name: 'home' })

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width })
  Object.defineProperty(window, 'innerHeight', {
    configurable: true,
    writable: true,
    value: height,
  })
  window.dispatchEvent(new Event('resize'))
}

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
}))

vi.mock('../utils/auth', () => ({
  apiFetch: apiFetchMock,
}))

describe('BottomNav.vue', () => {
  beforeEach(() => {
    vi.resetModules()
    setActivePinia(createPinia())
    apiFetchMock.mockReset()
    localStorage.clear()
    routeState.name = 'home'
    setViewport(1024, 768)
  })

  it('adds canonical navigation hooks only for an explicitly scoped V2 shell', async () => {
    const BottomNav = (await import('./BottomNav.vue')).default
    const global = {
      stubs: {
        'router-link': {
          props: ['to'],
          template: '<a v-bind="$attrs"><slot /></a>',
        },
      },
    }

    const legacyWrapper = mount(BottomNav, { global })
    expect(legacyWrapper.find('[class*="ui-v2-bottom-nav"]').exists()).toBe(false)
    legacyWrapper.unmount()

    const v2Wrapper = mount(BottomNav, { props: { v2Scope: true }, global })
    expect(v2Wrapper.get('nav').classes()).toContain('ui-v2-bottom-nav')
    expect(v2Wrapper.get('.bottom-nav-bar').classes()).toContain('ui-v2-bottom-nav-bar')
    expect(v2Wrapper.findAll('.ui-v2-bottom-nav-item')).toHaveLength(
      v2Wrapper.findAll('.nav-item').length,
    )
    expect(v2Wrapper.findAll('.ui-v2-bottom-nav-label')).toHaveLength(
      v2Wrapper.findAll('.nav-label').length,
    )
    v2Wrapper.unmount()
  }, 15_000)

  it('shows the operations entry immediately from an authoritative cached identity', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 1,
        role: 'مدیر ارشد',
        account_name: 'mohsen',
        account_status: 'active',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).toContain('عملیات')
    expect(wrapper.text()).not.toContain('مدیریت')
    wrapper.unmount()
  })

  it('keeps Market and Operations hidden for a role-only cached identity', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 12,
        role: 'مدیر ارشد',
        account_name: 'partial-admin',
      }),
    )
    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).not.toContain('بازار')
    expect(wrapper.text()).not.toContain('عملیات')
    expect(wrapper.text()).toContain('خانه')
    expect(wrapper.text()).toContain('پیام‌رسان')
    expect(wrapper.text()).toContain('حساب')
    wrapper.unmount()
  })

  it('primes the current user, toggles the FAB menu, collapses on route changes, and renders disabled plus capped unread states', async () => {
    localStorage.setItem('auth_token', 'jwt-token')
    routeState.name = 'market'
    apiFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 2,
        role: 'عادی',
        account_name: 'normal-user',
        account_status: 'active',
        is_accountant: false,
        is_customer: false,
      }),
    })

    const currentUserModule = await import('../utils/currentUser')
    currentUserModule.clearCurrentUserSummary()

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template: '<a :href="typeof to === \'string\' ? to : to.path"><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    expect(apiFetchMock).toHaveBeenCalledWith('/api/auth/me')

    await wrapper.get('.fab-btn').trigger('click')
    expect(wrapper.find('.fab-nav').exists()).toBe(true)
    ;(wrapper.vm as unknown as { navItems: Array<{ disabled: boolean }> }).navItems[0]!.disabled =
      true
    const storeModule = await import('../stores/notifications')
    const notificationStore = storeModule.useNotificationStore()
    notificationStore.setChatUnreadCount(120)
    await nextTick()
    await flushPromises()

    expect(wrapper.find('.fab-unread-badge').text()).toBe('9+')

    routeState.name = 'home'
    await nextTick()
    await flushPromises()

    expect(wrapper.find('.fab-nav').exists()).toBe(false)
    expect(wrapper.find('.soon-dot').exists()).toBe(true)
    expect(wrapper.find('.nav-unread-badge').text()).toBe('99+')

    wrapper.unmount()
  })

  it('hides market and the empty operations destination for accountant users', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 9,
        role: 'عادی',
        account_name: 'accountant9',
        account_status: 'active',
        is_accountant: true,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).not.toContain('بازار')
    expect(wrapper.text()).not.toContain('عملیات')
    wrapper.unmount()
  })

  it('hides the empty operations destination for customer users', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 10,
        role: 'عادی',
        account_name: 'customer10',
        account_status: 'active',
        is_accountant: false,
        is_customer: true,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).not.toContain('عملیات')
    expect(wrapper.text()).toContain('بازار')
    expect(wrapper.text()).toContain('حساب')
    wrapper.unmount()
  })

  it('hides Market and Operations for an inactive non-admin account while retaining its permitted destinations', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 11,
        role: 'عادی',
        account_name: 'inactive11',
        account_status: 'inactive',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).not.toContain('بازار')
    expect(wrapper.text()).not.toContain('عملیات')
    expect(wrapper.text()).toContain('خانه')
    expect(wrapper.text()).toContain('حساب')
    wrapper.unmount()
  })

  it('retains Operations for an inactive senior-admin account', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 15,
        role: 'مدیر ارشد',
        account_name: 'inactive-admin',
        account_status: 'inactive',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.text()).not.toContain('بازار')
    expect(wrapper.text()).toContain('عملیات')
    expect(wrapper.text()).toContain('حساب')
    wrapper.unmount()
  })

  it('keeps operations and account tabs active for the new workspace route names', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 14,
        role: 'عادی',
        account_name: 'route-user',
        account_status: 'active',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template: '<a class="nav-link-stub"><slot /></a>',
          },
        },
      },
    })

    routeState.name = 'operations-customers-detail'
    await nextTick()
    expect(wrapper.findAll('.nav-item.active').some((item) => item.text().includes('عملیات'))).toBe(
      true,
    )

    routeState.name = 'admin-system'
    await nextTick()
    expect(wrapper.findAll('.nav-item.active').some((item) => item.text().includes('عملیات'))).toBe(
      true,
    )

    routeState.name = 'account-storage'
    await nextTick()
    expect(wrapper.findAll('.nav-item.active').some((item) => item.text().includes('حساب'))).toBe(
      true,
    )

    wrapper.unmount()
  })

  it('does not highlight the account tab for a public profile route', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 16,
        role: 'عادی',
        account_name: 'public-profile-user',
        account_status: 'active',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    routeState.name = 'public-profile'
    await nextTick()

    expect(
      wrapper.findAll('.nav-item.active').some((item) => item.text().includes('حساب')),
    ).toBe(false)

    wrapper.unmount()
  })

  it('shows a capped app-notification indicator on the account destination', async () => {
    localStorage.setItem(
      'current_user_summary',
      JSON.stringify({
        id: 17,
        role: 'عادی',
        account_name: 'unread-user',
        account_status: 'active',
        is_accountant: false,
        is_customer: false,
      }),
    )
    apiFetchMock.mockRejectedValue(new Error('temporary network issue'))

    const storeModule = await import('../stores/notifications')
    const notificationStore = storeModule.useNotificationStore()
    notificationStore.appUnreadCount = 120

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.get('.nav-app-unread-badge').text()).toBe('99+')
    expect(wrapper.findAll('.nav-unread-badge')).toHaveLength(0)

    wrapper.unmount()
  })

  it('shows a red closed marker on the market navigation item when the market is closed', async () => {
    localStorage.setItem('auth_token', 'jwt-token')
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === '/api/trading-settings/market-state') {
        return {
          ok: true,
          json: async () => ({
            is_open: false,
            active_web_notice_visible: true,
            offers_since_last_open: 0,
            last_transition_at: '2026-06-12T10:00:00Z',
            next_transition_at: '2026-06-13T06:00:00Z',
          }),
        }
      }
      if (path === '/api/auth/me') {
        return {
          ok: true,
          json: async () => ({
            id: 3,
            role: 'عادی',
            account_name: 'market-user',
            account_status: 'active',
            is_accountant: false,
            is_customer: false,
          }),
        }
      }
      return { ok: true, json: async () => null }
    })

    const currentUserModule = await import('../utils/currentUser')
    currentUserModule.clearCurrentUserSummary()

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template:
              '<a v-bind="$attrs" :href="typeof to === \'string\' ? to : to.path"><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    await nextTick()

    const marketItem = wrapper.get('.nav-item.market-closed')
    expect(marketItem.text()).toContain('بازار')
    expect(marketItem.get('.market-closed-text').text()).toBe('بسته')

    wrapper.unmount()
  })

  it('keeps messenger immersive without a global navigation FAB', async () => {
    routeState.name = 'messenger'
    localStorage.setItem('fab_position', JSON.stringify({ x: 88, y: 144 }))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(wrapper.find('.fab-container').exists()).toBe(false)
    expect(wrapper.find('.bottom-nav-wrapper').exists()).toBe(false)

    wrapper.unmount()
  })

  it('restores the persisted FAB position for market and ignores malformed stored coordinates', async () => {
    routeState.name = 'market'
    localStorage.setItem('fab_position', JSON.stringify({ x: 88, y: 144 }))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    const fabContainer = wrapper.get('.fab-container')
    expect(fabContainer.attributes('style')).toContain('left: 88px;')
    expect(fabContainer.attributes('style')).toContain('top: 144px;')
    expect(fabContainer.attributes('style')).toContain('bottom: auto;')
    expect(fabContainer.attributes('style')).toContain('right: auto;')

    wrapper.unmount()

    localStorage.setItem('fab_position', '{bad json')
    const malformedWrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    expect(malformedWrapper.get('.fab-container').attributes('style') || '').not.toContain('left:')
    malformedWrapper.unmount()
  })

  it('ignores non-numeric saved FAB coordinates and supports touch dragging with changedTouches fallback', async () => {
    vi.useFakeTimers()
    routeState.name = 'market'
    localStorage.setItem('fab_position', JSON.stringify({ x: '88', y: 144 }))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      attachTo: document.body,
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    expect(wrapper.get('.fab-container').attributes('style') || '').not.toContain('left:')

    await wrapper.get('.fab-btn').trigger('touchstart', {
      touches: [{ clientX: 10, clientY: 10 }],
    })

    const touchMove = new Event('touchmove', { bubbles: true, cancelable: true })
    Object.defineProperty(touchMove, 'touches', { value: [] })
    Object.defineProperty(touchMove, 'changedTouches', { value: [{ clientX: 170, clientY: 210 }] })
    document.dispatchEvent(touchMove)
    await nextTick()

    const touchEnd = new Event('touchend', { bubbles: true })
    Object.defineProperty(touchEnd, 'changedTouches', { value: [{ clientX: 170, clientY: 210 }] })
    document.dispatchEvent(touchEnd)
    await nextTick()

    const storedPosition = JSON.parse(localStorage.getItem('fab_position') || '{}')
    expect(storedPosition).toMatchObject({ x: 160, y: 200 })

    await vi.advanceTimersByTimeAsync(60)
    await wrapper.get('.fab-btn').trigger('click')
    expect(wrapper.find('.fab-nav').exists()).toBe(true)

    wrapper.unmount()
    vi.useRealTimers()
  })

  it('renders disabled entries inside the expanded FAB menu when a nav item is flagged disabled', async () => {
    routeState.name = 'market'

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      global: {
        stubs: {
          'router-link': {
            template: '<a><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    ;(wrapper.vm as unknown as { navItems: Array<{ disabled: boolean }> }).navItems[0]!.disabled =
      true
    await nextTick()

    await wrapper.get('.fab-btn').trigger('click')
    await nextTick()

    const disabledFabItem = wrapper.find('.fab-item.disabled')
    expect(disabledFabItem.exists()).toBe(true)
    expect(disabledFabItem.text()).toContain('خانه')

    wrapper.unmount()
  })

  it('positions the expanded FAB menu toward visible viewport space near screen edges', async () => {
    routeState.name = 'market'
    setViewport(390, 720)
    localStorage.setItem('fab_position', JSON.stringify({ x: 346, y: 8 }))

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      attachTo: document.body,
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template: '<a :href="typeof to === \'string\' ? to : to.path"><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    await wrapper.get('.fab-btn').trigger('click')
    await nextTick()

    const topRightMenu = wrapper.get('.fab-nav')
    expect(topRightMenu.classes()).toEqual(
      expect.arrayContaining(['fab-nav--down', 'fab-nav--left']),
    )
    expect(topRightMenu.attributes('style')).toContain('top: 56px;')
    expect(topRightMenu.attributes('style')).toContain('bottom: auto;')
    expect(topRightMenu.attributes('style')).toContain('right: 0')
    expect(topRightMenu.attributes('style')).toContain('left: auto;')

    wrapper.unmount()

    localStorage.setItem('fab_position', JSON.stringify({ x: 346, y: 676 }))
    const bottomRightWrapper = mount(BottomNav, {
      attachTo: document.body,
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template: '<a :href="typeof to === \'string\' ? to : to.path"><slot /></a>',
          },
        },
      },
    })

    await flushPromises()
    await bottomRightWrapper.get('.fab-btn').trigger('click')
    await nextTick()

    const bottomRightMenu = bottomRightWrapper.get('.fab-nav')
    expect(bottomRightMenu.classes()).toEqual(
      expect.arrayContaining(['fab-nav--up', 'fab-nav--left']),
    )
    expect(bottomRightMenu.attributes('style')).toContain('bottom: 56px;')
    expect(bottomRightMenu.attributes('style')).toContain('top: auto;')
    expect(bottomRightMenu.attributes('style')).toContain('right: 0')
    expect(bottomRightMenu.attributes('style')).toContain('left: auto;')

    bottomRightWrapper.unmount()
  })

  it('drags the FAB with mouse events, persists the bounded position, and ignores toggle clicks while dragging', async () => {
    vi.useFakeTimers()
    routeState.name = 'market'

    const BottomNav = (await import('./BottomNav.vue')).default
    const wrapper = mount(BottomNav, {
      attachTo: document.body,
      global: {
        stubs: {
          'router-link': {
            props: ['to'],
            template: '<a :href="typeof to === \'string\' ? to : to.path"><slot /></a>',
          },
        },
      },
    })

    await flushPromises()

    const fabButton = wrapper.get('.fab-btn')
    await fabButton.trigger('mousedown', { clientX: 10, clientY: 10 })
    document.dispatchEvent(
      new MouseEvent('mousemove', {
        clientX: 4000,
        clientY: 4000,
        bubbles: true,
        cancelable: true,
      }),
    )
    await nextTick()

    expect(wrapper.find('.fab-nav').exists()).toBe(false)

    document.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    await nextTick()

    const storedPosition = JSON.parse(localStorage.getItem('fab_position') || '{}')
    expect(storedPosition.x).toBe(window.innerWidth - 44)
    expect(storedPosition.y).toBe(window.innerHeight - 44 - 112)
    expect(wrapper.get('.fab-container').attributes('style')).toContain(
      `left: ${window.innerWidth - 44}px;`,
    )
    expect(wrapper.get('.fab-container').attributes('style')).toContain(
      `top: ${window.innerHeight - 44 - 112}px;`,
    )
    expect(wrapper.get('.fab-container').classes()).toContain('fab-container--market')
    expect(fabButton.attributes('type')).toBe('button')
    expect(fabButton.attributes('aria-label')).toBe('باز کردن ناوبری')
    expect(fabButton.attributes('aria-expanded')).toBe('false')

    await vi.advanceTimersByTimeAsync(60)
    await fabButton.trigger('click')
    expect(wrapper.find('.fab-nav').exists()).toBe(true)
    expect(fabButton.attributes('aria-label')).toBe('بستن ناوبری')
    expect(fabButton.attributes('aria-expanded')).toBe('true')

    wrapper.unmount()
    vi.useRealTimers()
  })
})
