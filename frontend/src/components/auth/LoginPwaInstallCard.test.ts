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

  it('renders the latest iOS Safari Add-to-Home-Screen guide on iPhone Safari', () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1',
      maxTouchPoints: 5,
      platform: 'iPhone',
    })
    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('ios')
    expect(card.text()).toContain('نصب نسخه اپلیکیشن روی آیفون و آیپد')
    expect(card.text()).toContain('منو (•••)')
    expect(card.text()).toContain('Share')
    expect(card.text()).toContain('View More')
    expect(card.text()).toContain('Add to Home Screen')
    expect(card.text()).toContain('Open as Web App')
    expect(card.text()).toContain('افزودن')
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

  it('renders the one-tap install button on Android Chrome when beforeinstallprompt is ready', async () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    })
    pwaCardMocks.isInstallable!.value = true

    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('android-prompt')
    expect(card.find('.login-pwa-card__steps').exists()).toBe(false)

    await card.get('[data-test="login-pwa-install-btn"]').trigger('click')
    await flushPromises()
    expect(pwaCardMocks.installAppMock).toHaveBeenCalledTimes(1)
  })

  it('stays hidden on Android Chrome when beforeinstallprompt is not ready yet and never shows manual Android instructions', () => {
    stubNavigatorEnv({
      userAgent:
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    })

    const wrapper = mount(LoginPwaInstallCard)
    expect(wrapper.find('[data-test="login-pwa-install-card"]').exists()).toBe(false)
  })

  it.each([
    [
      'Android Firefox',
      'Mozilla/5.0 (Android 14; Mobile; rv:131.0) Gecko/131.0 Firefox/131.0',
      false,
    ],
    [
      'Samsung Internet (even if installable)',
      'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36',
      true,
    ],
    [
      'Android WebView',
      'Mozilla/5.0 (Linux; Android 14; Pixel 8; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36',
      false,
    ],
  ])('prompts to open in Chrome on %s with intent link and clipboard copy', async (_label, ua, installable) => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(window.navigator, 'clipboard', {
      configurable: true,
      value: { writeText: writeTextMock },
    })
    stubNavigatorEnv({ userAgent: ua })
    pwaCardMocks.isInstallable!.value = installable

    const wrapper = mount(LoginPwaInstallCard)
    const card = wrapper.get('[data-test="login-pwa-install-card"]')
    expect(card.attributes('data-pwa-platform')).toBe('android-open-chrome')
    expect(card.text()).toContain('Google Chrome')
    expect(card.find('[data-test="login-pwa-install-btn"]').exists()).toBe(false)

    const chromeLink = card.get('[data-test="login-pwa-open-chrome-btn"]')
    expect(chromeLink.attributes('href')).toMatch(/^intent:\/\/.*package=com\.android\.chrome/)

    await card.get('[data-test="login-pwa-copy-link-btn"]').trigger('click')
    await flushPromises()
    expect(writeTextMock).toHaveBeenCalledWith(window.location.href)
    expect(card.text()).toContain('لینک کپی شد')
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
