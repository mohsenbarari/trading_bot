import { flushPromises, mount } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import PWAInstallOverlay from './PWAInstallOverlay.vue'
import {
  resetSecurityLayerStateForTests,
  setSecurityLayerActive,
} from '../utils/securityLayerState'

const pwaOverlayMocks = vi.hoisted(() => ({
  isInstallable: { value: false },
  isInstalled: { value: false },
  installAppMock: vi.fn(),
}))

const PROMPT_DISMISSED_KEY = 'pwa_install_prompt_dismissed_at_v2'

vi.mock('../utils/pwaInstall', () => ({
  usePWAInstall: () => ({
    isInstallable: pwaOverlayMocks.isInstallable,
    isInstalled: pwaOverlayMocks.isInstalled,
    installApp: pwaOverlayMocks.installAppMock,
  }),
}))

function setUserAgent(userAgent: string, standalone = false) {
  Object.defineProperty(window.navigator, 'userAgent', {
    configurable: true,
    value: userAgent,
  })
  Object.defineProperty(window.navigator, 'standalone', {
    configurable: true,
    value: standalone,
  })
  ;(window as Window & { MSStream?: unknown }).MSStream = undefined
}

function setOnline(online: boolean) {
  Object.defineProperty(window.navigator, 'onLine', {
    configurable: true,
    value: online,
  })
}

function getInstallLayer() {
  return document.body.querySelector<HTMLElement>('.ui-v2-pwa-install')
}

function getInstallAction(selector: string) {
  const action = document.body.querySelector<HTMLButtonElement>(selector)
  if (!action) throw new Error(`missing ${selector}`)
  return action
}

function mountEligiblePrompt() {
  return mount(PWAInstallOverlay, {
    props: { eligible: true },
    attachTo: document.body,
  })
}

describe('PWAInstallOverlay.vue', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    document.body.replaceChildren()
    localStorage.clear()
    pwaOverlayMocks.isInstallable.value = false
    pwaOverlayMocks.isInstalled.value = false
    pwaOverlayMocks.installAppMock.mockReset()
    pwaOverlayMocks.installAppMock.mockResolvedValue(true)
    resetSecurityLayerStateForTests()
    setOnline(true)
    setUserAgent('Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124 Safari/537.36')
  })

  it('shows the install sheet after the delay for an eligible healthy home and can be dismissed', async () => {
    pwaOverlayMocks.isInstallable.value = true

    const wrapper = mountEligiblePrompt()

    expect(getInstallLayer()).toBeNull()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(getInstallLayer()).not.toBeNull()
    expect(document.body.querySelector('.ui-bottom-sheet')).not.toBeNull()
    getInstallAction('.pwa-action-dismiss').click()
    await flushPromises()

    expect(getInstallLayer()).toBeNull()
    expect(localStorage.getItem(PROMPT_DISMISSED_KEY)).toMatch(/^\d+$/)
    wrapper.unmount()
  })

  it('dismisses the install sheet with Escape and keeps the quiet period', async () => {
    pwaOverlayMocks.isInstallable.value = true

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(getInstallLayer()).not.toBeNull()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()

    expect(getInstallLayer()).toBeNull()
    expect(localStorage.getItem(PROMPT_DISMISSED_KEY)).toMatch(/^\d+$/)
    wrapper.unmount()
  })

  it('does not reopen the prompt when it was dismissed less than a day ago', async () => {
    pwaOverlayMocks.isInstallable.value = true
    localStorage.setItem(PROMPT_DISMISSED_KEY, String(Date.now()))

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(getInstallLayer()).toBeNull()
    wrapper.unmount()
  })

  it('shows the prompt when installability becomes available after the initial delay', async () => {
    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(getInstallLayer()).toBeNull()

    pwaOverlayMocks.isInstallable.value = true
    window.dispatchEvent(new Event('pwa-install-ready'))
    await flushPromises()

    expect(getInstallLayer()).not.toBeNull()
    wrapper.unmount()
  })

  it('shows the iOS guide inline instead of calling installApp', async () => {
    setUserAgent(
      'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1',
    )

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(getInstallLayer()).not.toBeNull()
    expect(getInstallAction('.pwa-action-install').textContent).toContain('راهنما')

    getInstallAction('.pwa-action-install').click()
    await flushPromises()

    expect(pwaOverlayMocks.installAppMock).not.toHaveBeenCalled()
    expect(document.body.textContent).toContain('•••')
    expect(document.body.textContent).toContain('View More')
    expect(document.body.textContent).toContain('افزودن به صفحه اصلی')
    wrapper.unmount()
  })

  it('keeps the iOS description distinct from the single step-by-step guide', async () => {
    setUserAgent(
      'Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 Version/26.0 Mobile/15E148 Safari/604.1',
    )

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    const sheet = document.body.querySelector<HTMLElement>('.pwa-install-sheet')
    expect(sheet?.textContent).toContain(
      'برای افزودن نسخه وب روی آیفون، دکمه راهنما را بزنید.',
    )
    expect(document.body.querySelector('.pwa-install-guide')).toBeNull()

    getInstallAction('.pwa-action-install').click()
    await flushPromises()

    const guideParagraphs = document.body.querySelectorAll('.pwa-install-guide')
    expect(guideParagraphs).toHaveLength(1)
    expect(guideParagraphs[0]?.textContent).toContain('View More')
    expect(guideParagraphs[0]?.textContent).toContain('افزودن به صفحه اصلی')
    expect(guideParagraphs[0]?.textContent).toContain('Open as Web App')
    expect(sheet?.textContent).toContain('مراحل نصب در آخرین نسخه Safari:')

    wrapper.unmount()
  })

  it('prompts Android non-Chrome browsers to open in Chrome even if beforeinstallprompt fired', async () => {
    const originalLocation = window.location
    const assignMock = vi.fn()
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: {
        ...originalLocation,
        href: 'https://coin.gold-trade.ir/dashboard',
        assign: assignMock,
      },
    })

    try {
      setUserAgent(
        'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36',
      )
      pwaOverlayMocks.isInstallable.value = true

      const wrapper = mountEligiblePrompt()
      await vi.advanceTimersByTimeAsync(4000)
      await flushPromises()

      const sheet = document.body.querySelector<HTMLElement>('.pwa-install-sheet')
      expect(sheet?.textContent).toContain('در Google Chrome باز کنید')
      const action = getInstallAction('.pwa-action-install')
      expect(action.textContent).toContain('باز کردن در Chrome')

      action.click()
      await flushPromises()

      expect(pwaOverlayMocks.installAppMock).not.toHaveBeenCalled()
      expect(assignMock).toHaveBeenCalledWith(
        expect.stringMatching(/^intent:\/\/coin\.gold-trade\.ir\/dashboard#Intent;.*package=com\.android\.chrome/),
      )
      expect(getInstallLayer()).toBeNull()
      wrapper.unmount()
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('declares the teleported sheet hooks in an unscoped style block', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/components/PWAInstallOverlay.vue'), 'utf8')
    expect(source).toContain(
      '.pwa-install-layer {\n  z-index: var(--md-sys-z-sheet, 100);\n}',
    )
    expect(source).toContain('.pwa-install-sheet {\n  background: var(--md-sys-color-surface-container-high);')
    expect(source).toContain('.pwa-install-actions {\n  display: grid;\n  grid-template-columns: 1fr 1fr;')
  })

  it('calls installApp on supported browsers and hides the overlay when installation succeeds', async () => {
    pwaOverlayMocks.isInstallable.value = true
    pwaOverlayMocks.installAppMock.mockResolvedValue(true)

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    getInstallAction('.pwa-action-install').click()
    await flushPromises()

    expect(pwaOverlayMocks.installAppMock).toHaveBeenCalledTimes(1)
    expect(getInstallLayer()).toBeNull()
    wrapper.unmount()
  })

  it('closes and applies the quiet period when the browser install prompt is dismissed', async () => {
    pwaOverlayMocks.isInstallable.value = true
    pwaOverlayMocks.installAppMock.mockResolvedValue(false)

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    getInstallAction('.pwa-action-install').click()
    await flushPromises()

    expect(pwaOverlayMocks.installAppMock).toHaveBeenCalledTimes(1)
    expect(getInstallLayer()).toBeNull()
    expect(localStorage.getItem(PROMPT_DISMISSED_KEY)).toMatch(/^\d+$/)
    wrapper.unmount()
  })

  it('fails safely without an unhandled error when the browser prompt rejects', async () => {
    pwaOverlayMocks.isInstallable.value = true
    pwaOverlayMocks.installAppMock.mockRejectedValue(new Error('browser prompt unavailable'))

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    getInstallAction('.pwa-action-install').click()
    await flushPromises()

    expect(getInstallLayer()).toBeNull()
    expect(localStorage.getItem(PROMPT_DISMISSED_KEY)).toMatch(/^\d+$/)
    wrapper.unmount()
  })

  it('keeps prompt gating safe when browser storage is unavailable', async () => {
    pwaOverlayMocks.isInstallable.value = true
    const getItemSpy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage blocked')
    })

    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()
    expect(getInstallLayer()).not.toBeNull()
    getItemSpy.mockRestore()

    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('storage blocked')
    })
    getInstallAction('.pwa-action-dismiss').click()
    await flushPromises()
    expect(getInstallLayer()).toBeNull()
    setItemSpy.mockRestore()
    wrapper.unmount()
  })

  it('never opens when Home is ineligible, offline, or a security layer is active', async () => {
    pwaOverlayMocks.isInstallable.value = true

    const ineligible = mount(PWAInstallOverlay, { attachTo: document.body })
    await vi.advanceTimersByTimeAsync(4000)
    expect(getInstallLayer()).toBeNull()
    ineligible.unmount()

    setOnline(false)
    const offline = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    expect(getInstallLayer()).toBeNull()
    offline.unmount()

    setOnline(true)
    setSecurityLayerActive('session-approval', true)
    const blocked = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    expect(getInstallLayer()).toBeNull()
    blocked.unmount()
  })

  it('closes immediately when connectivity is lost or a security layer opens', async () => {
    pwaOverlayMocks.isInstallable.value = true
    const wrapper = mountEligiblePrompt()
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()
    expect(getInstallLayer()).not.toBeNull()

    setOnline(false)
    window.dispatchEvent(new Event('offline'))
    await flushPromises()
    expect(getInstallLayer()).toBeNull()

    setOnline(true)
    window.dispatchEvent(new Event('online'))
    await flushPromises()
    expect(getInstallLayer()).not.toBeNull()

    setSecurityLayerActive('session-approval', true)
    await flushPromises()
    expect(getInstallLayer()).toBeNull()
    wrapper.unmount()
  })
})
