import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ProfileWorkspaceView from './ProfileWorkspaceView.vue'

const {
  apiFetchMock,
  routeRequestJsonMock,
  routeMock,
  routerPushMock,
  routerReplaceMock,
  routerBackMock,
} = vi.hoisted(() => {
  const { reactive } = require('vue') as typeof import('vue')
  return {
    apiFetchMock: vi.fn(),
    routeRequestJsonMock: vi.fn(),
    routeMock: reactive({
      name: 'profile' as string,
      params: {} as Record<string, string>,
      query: {} as Record<string, string>,
    }),
    routerPushMock: vi.fn(),
    routerReplaceMock: vi.fn(),
    routerBackMock: vi.fn(),
  }
})

vi.mock('../utils/auth', () => ({
  apiFetch: apiFetchMock,
}))

vi.mock('../utils/routeRequest', () => ({
  routeRequestJson: routeRequestJsonMock,
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeMock,
  useRouter: () => ({
    push: routerPushMock,
    replace: routerReplaceMock,
    back: routerBackMock,
  }),
}))

describe('ProfileWorkspaceView.vue', () => {
  beforeEach(() => {
    apiFetchMock.mockReset()
    routeRequestJsonMock.mockReset()
    routerPushMock.mockReset()
    routerReplaceMock.mockReset()
    routerBackMock.mockReset()
    routeMock.name = 'profile'
    routeMock.params = {}
    routeMock.query = {}
    localStorage.clear()
    localStorage.setItem('auth_token', 'jwt-token')
  })

  it('keeps one PublicProfile root when the same workspace handles self and public routes', async () => {
    routeRequestJsonMock.mockResolvedValue({
      id: 42,
      account_name: 'self-user',
    })

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            props: ['user', 'viewerUserId'],
            template: '<div class="public-profile-stub">{{ user.id }}</div>',
          },
        },
      },
    })
    await flushPromises()

    const first = wrapper.getComponent({ name: 'PublicProfile' })
    expect(first.props('user')).toMatchObject({ id: 42 })
    expect(wrapper.get('[data-test="profile-workspace-root"]').classes()).toContain('profile-view')

    routeMock.name = 'public-profile'
    routeMock.params = { id: '99' }
    await flushPromises()

    expect(wrapper.findComponent({ name: 'PublicProfile' }).exists()).toBe(true)
    expect(wrapper.getComponent({ name: 'PublicProfile' }).props('user')).toMatchObject({ id: 99 })
    expect(wrapper.get('[data-test="profile-workspace-root"]').classes()).toContain('public-profile-view')
  })

  it('renders an actionable error instead of a blank public workspace for an invalid route id', async () => {
    routeMock.name = 'public-profile'
    routeMock.params = { id: 'invalid' }
    routeMock.query = { highlight: 'stale-user-name' }

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.findComponent({ name: 'PublicProfile' }).exists()).toBe(false)
    expect(wrapper.text()).toContain('پروفایل معتبر نیست')
    expect(wrapper.text()).toContain('اطلاعات کاربر نامعتبر است.')
    expect(routerReplaceMock).not.toHaveBeenCalled()

    await wrapper.get('button').trigger('click')
    expect(routerReplaceMock).toHaveBeenCalledWith({ name: 'home' })
    expect(routerPushMock).not.toHaveBeenCalled()
  })

  it('removes every query value from a valid public profile route', async () => {
    routeMock.name = 'public-profile'
    routeMock.params = { id: '99' }
    routeMock.query = {
      highlight: 'unsafe-name',
      workspace: 'customers',
    }

    mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: true,
        },
      },
    })
    await flushPromises()

    expect(routerReplaceMock).toHaveBeenCalledWith({
      name: 'public-profile',
      params: { id: '99' },
    })
  })

  it('routes the self-profile back action through the safe /account fallback', async () => {
    routeRequestJsonMock.mockResolvedValue({ id: 42, account_name: 'self-user' })

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            props: ['user'],
            emits: ['navigate'],
            template: '<button class="profile-back" @click="$emit(\'navigate\', \'home\')">back</button>',
          },
        },
      },
    })
    await flushPromises()

    await wrapper.get('.profile-back').trigger('click')

    expect(routerPushMock).not.toHaveBeenCalled()
    expect(routerReplaceMock).toHaveBeenCalledWith({ name: 'account' })
  })

  it('pops real history instead of appending a new entry when a previous route exists', async () => {
    window.history.replaceState({ back: '/operations' }, '')
    routeRequestJsonMock.mockResolvedValue({ id: 42, account_name: 'self-user' })

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            props: ['user'],
            emits: ['navigate'],
            template: '<button class="profile-back" @click="$emit(\'navigate\', \'home\')">back</button>',
          },
        },
      },
    })
    await flushPromises()

    await wrapper.get('.profile-back').trigger('click')

    expect(routerBackMock).toHaveBeenCalledTimes(1)
    expect(routerPushMock).not.toHaveBeenCalled()
    expect(routerReplaceMock).not.toHaveBeenCalled()

    window.history.replaceState(null, '')
  })

  it('falls back to the Market home for a public profile back action', async () => {
    routeMock.name = 'public-profile'
    routeMock.params = { id: '99' }

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            emits: ['navigate'],
            template: '<button class="profile-back" @click="$emit(\'navigate\', \'home\')">back</button>',
          },
        },
      },
    })
    await flushPromises()

    await wrapper.get('.profile-back').trigger('click')

    expect(routerPushMock).not.toHaveBeenCalled()
    expect(routerReplaceMock).toHaveBeenCalledWith({ name: 'home' })
  })

  it('sends admin settings navigation straight to the admin user route', async () => {
    routeMock.name = 'public-profile'
    routeMock.params = { id: '61' }

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            emits: ['navigate'],
            template: '<button class="admin-settings" @click="$emit(\'navigate\', \'settings\', { userId: 61 })">settings</button>',
          },
        },
      },
    })
    await flushPromises()

    await wrapper.get('.admin-settings').trigger('click')

    expect(routerPushMock).toHaveBeenCalledWith({
      name: 'admin-user-profile',
      params: { id: '61' },
    })
  })

  it('never misroutes a self-profile settings action to account-storage', async () => {
    routeRequestJsonMock.mockResolvedValue({ id: 42, account_name: 'self-user' })

    const wrapper = mount(ProfileWorkspaceView, {
      global: {
        stubs: {
          PublicProfile: {
            name: 'PublicProfile',
            emits: ['navigate'],
            template: '<button class="self-settings" @click="$emit(\'navigate\', \'settings\')">settings</button>',
          },
        },
      },
    })
    await flushPromises()

    await wrapper.get('.self-settings').trigger('click')

    expect(routerPushMock).not.toHaveBeenCalled()
    expect(routerReplaceMock).not.toHaveBeenCalled()
  })
})
