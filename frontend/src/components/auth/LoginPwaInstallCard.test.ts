import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import LoginPwaInstallCard from './LoginPwaInstallCard.vue'

const pwaCardMocks = vi.hoisted(() => ({
  isInstallable: null as ReturnType<typeof ref<boolean>> | null,
  isInstalled: null as ReturnType<typeof ref<boolean>> | null,
  installAppMock: vi.fn(),
}))

vi.mock('../../utils/pwaInstall', async () => {
  const { ref: vueRef } = await import('vue')
  pwaCardMocks.isInstallable = vueRef(false)
  pwaCardMocks.isInstalled = vueRef(false)
  return {
    usePWAInstall: () => ({
      isInstallable: pwaCardMocks.isInstallable!,
      isInstalled: pwaCardMocks.isInstalled!,
      installApp: pwaCardMocks.installAppMock,
    }),
  }
})

function stubNavigatorEnv({
  userAgent,
  maxTouchPoints = 0,
  platform = 'Linux x86_64',
}: {
  userAgent: string
  maxTouchPoints?: number
  platform?: string
}) {
  Object.defineProperty(window.navigator, 'userAgent', {
    configurable: true,
    value: userAgent,
  })
  Object.defineProperty(window.navigator, 'maxTouchPoints', {
    configurable: true,
    value: maxTouchPoints,
  })
  Object.defineProperty(window.navigator, 'platform', {
    configurable: true,
    value: platform,
  })
}

describe('LoginPwaInstallCard.vue', () => {
  beforeEach(() => {
    pwaCardMocks.isInstallable!.value = false
    pwaCardMocks.isInstalled!.value = false
    pwaCardMocks.installAppMock.mockReset()
    pwaCardMocks.installAppMock.mockResolvedValue(true)
    delete (window as Window & { MSStream?: unknown }).MSStream
    stubNavigatorEnv({
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36',
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('stays hidden on non-installable desktop browsers and when already installed', async () => {
    const desktopWrapper = mount(LoginPwaInstallCard)
    expect(desktopWrapper.find('[data-test="login-pwa-install-card"]').exists()).toBe(false)

    pwaCardMocks.isInstallable!.value = true
    pwaCardMocks.isInstalled!.value = true
    await flushPromises()
    expect(desktopWrapper.find('[data-test="login-pwa-install-card"]').exists()).toBe(false)
  })

  it('renders the 3-step Safari Add-to-Home-Screen guide on iPhone Safari', () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
      maxTouchPoints: 5,
      platform: 'iPhone',
    })
    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('ios')
    expect(card.text()).toContain('نصب نسخه اپلیکیشن روی آیفون و آیپد')
    expect(card.text()).toContain('افزودن به صفحه اصلی')
    expect(card.find('[role="note"]').exists()).toBe(false)
  })

  it('shows a Safari reminder on non-Safari iOS browsers and supports iPadOS desktop UA', () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.0.0 Mobile/15E148 Safari/604.1',
      maxTouchPoints: 5,
      platform: 'MacIntel',
    })
    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('ios')
    expect(card.find('[role="note"]').text()).toContain('Safari')
  })

  it('renders the direct install button on Android Chrome when beforeinstallprompt is ready', async () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    })
    pwaCardMocks.isInstallable!.value = true

    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('android-prompt')

    await card.get('[data-test="login-pwa-install-btn"]').trigger('click')
    await flushPromises()
    expect(pwaCardMocks.installAppMock).toHaveBeenCalledTimes(1)
  })

  it('renders Chrome native-install vs shortcut guidance on Android when prompt is unavailable', () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    })

    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('android-guide')
    expect(card.text()).toContain('نصب برنامه')
    expect(card.text()).toContain('Create shortcut')
  })

  it('dismisses cleanly when the close button is pressed', async () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
      maxTouchPoints: 5,
    })

    const wrapper = mount(LoginPwaInstallCard)
    expect(wrapper.find('[data-test="login-pwa-install-card"]').exists()).toBe(true)

    await wrapper.get('[data-test="login-pwa-dismiss"]').trigger('click')
    expect(wrapper.find('[data-test="login-pwa-install-card"]').exists()).toBe(false)
  })
})
