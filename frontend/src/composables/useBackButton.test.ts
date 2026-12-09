import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearBackStack, discardBackState, popBackState, popBackStateAfterHistory, pushBackState, useBackButton } from './useBackButton'

describe('useBackButton', () => {
  let pushStateSpy: ReturnType<typeof vi.spyOn>
  let historyBackSpy: ReturnType<typeof vi.spyOn>
  const telegramBackButton = {
    show: vi.fn(),
    hide: vi.fn(),
    onClick: vi.fn(),
    offClick: vi.fn(),
  }

  beforeEach(() => {
    pushStateSpy = vi.spyOn(window.history, 'pushState')
    historyBackSpy = vi.spyOn(window.history, 'back').mockImplementation(() => undefined)
    ;(window as any).Telegram = { WebApp: { BackButton: telegramBackButton } }
    telegramBackButton.show.mockClear()
    telegramBackButton.hide.mockClear()
    telegramBackButton.onClick.mockClear()
    telegramBackButton.offClick.mockClear()
    clearBackStack()
  })

  afterEach(() => {
    clearBackStack()
    pushStateSpy.mockRestore()
    historyBackSpy.mockRestore()
    delete (window as any).Telegram
  })

  it('pushes back states, mirrors them into history, and handles browser popstate', () => {
    const onBack = vi.fn()

    pushBackState(onBack)

    expect(pushStateSpy).toHaveBeenCalled()
    expect(telegramBackButton.show).toHaveBeenCalled()
    expect(telegramBackButton.onClick).toHaveBeenCalled()

    window.dispatchEvent(new PopStateEvent('popstate'))

    expect(onBack).toHaveBeenCalledTimes(1)
    expect(telegramBackButton.hide).toHaveBeenCalled()
  })

  it('drops the top back state without running its callback when the UI already closed itself', () => {
    const onBack = vi.fn()
    pushBackState(onBack)

    popBackState()
    expect(historyBackSpy).toHaveBeenCalledTimes(1)

    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(onBack).not.toHaveBeenCalled()
  })

  it('runs a UI-close callback after the ignored browser popstate is received', () => {
    const onBack = vi.fn()
    const afterHistoryBack = vi.fn()
    pushBackState(onBack)

    const didPop = popBackStateAfterHistory(afterHistoryBack)
    expect(didPop).toBe(true)
    expect(historyBackSpy).toHaveBeenCalledTimes(1)
    expect(afterHistoryBack).not.toHaveBeenCalled()

    window.dispatchEvent(new PopStateEvent('popstate'))

    expect(onBack).not.toHaveBeenCalled()
    expect(afterHistoryBack).toHaveBeenCalledTimes(1)
  })

  it('supports discarding and clearing internal states without touching browser history', () => {
    const first = vi.fn()
    const second = vi.fn()
    pushBackState(first)
    pushBackState(second)

    discardBackState()
    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(second).not.toHaveBeenCalled()
    expect(first).toHaveBeenCalledTimes(1)

    pushBackState(first)
    clearBackStack()
    expect(telegramBackButton.hide).toHaveBeenCalled()
  })

  it('starts the shared listener when the composable is mounted', () => {
    const Harness = defineComponent({
      setup() {
        useBackButton()
        return () => h('div')
      },
    })

    const wrapper = mount(Harness)
    pushBackState(vi.fn())

    expect(wrapper.html()).toBe('<div></div>')
    expect(telegramBackButton.show).toHaveBeenCalled()
  })

  it('handles lazy loading of Telegram WebApp BackButton via polling', async () => {
    vi.useFakeTimers()
    delete (window as any).Telegram

    const onBack = vi.fn()
    pushBackState(onBack)

    expect(telegramBackButton.onClick).not.toHaveBeenCalled()

    // Mock script loads later
    ;(window as any).Telegram = { WebApp: { BackButton: telegramBackButton } }

    await vi.advanceTimersByTimeAsync(200)

    expect(telegramBackButton.onClick).toHaveBeenCalled()
    expect(telegramBackButton.show).toHaveBeenCalled()

    vi.useRealTimers()
  })

  it('triggers history.back when Telegram BackButton is clicked', () => {
    const onBack = vi.fn()
    pushBackState(onBack)

    expect(telegramBackButton.onClick).toHaveBeenCalled()
    const clickHandler = (telegramBackButton.onClick as any).mock.calls[0][0]
    expect(clickHandler).toBeTypeOf('function')

    clickHandler()
    expect(historyBackSpy).toHaveBeenCalledTimes(1)
  })

  it('cleans up the click listener using offClick when clearBackStack is called', () => {
    pushBackState(vi.fn())
    expect(telegramBackButton.onClick).toHaveBeenCalled()
    const clickHandler = (telegramBackButton.onClick as any).mock.calls[0][0]

    clearBackStack()
    expect(telegramBackButton.offClick).toHaveBeenCalledWith(clickHandler)
  })

  it('stops polling for a Telegram BackButton that never loads after the bounded budget', async () => {
    vi.useFakeTimers()
    try {
      delete (window as any).Telegram
      let telegramLookups = 0
      Object.defineProperty(window, 'Telegram', {
        configurable: true,
        get() {
          telegramLookups += 1
          return undefined
        },
      })

      pushBackState(vi.fn())
      expect(telegramBackButton.onClick).not.toHaveBeenCalled()

      // The full 2s budget (20 attempts at 100ms) must still be spent looking.
      await vi.advanceTimersByTimeAsync(2000)
      const lookupsAfterBudget = telegramLookups
      expect(lookupsAfterBudget).toBeGreaterThanOrEqual(2)

      // Once the budget is exhausted the interval is cleared for good.
      await vi.advanceTimersByTimeAsync(5000)
      expect(telegramLookups).toBe(lookupsAfterBudget)

      // A later push may re-arm one more bounded 2s window (still required so a
      // lazy script load is detected within 200ms), but it can never become an
      // unbounded forever-poll again: five seconds of a 100ms interval would
      // add ~50 lookups, one bounded window adds ~22.
      pushBackState(vi.fn())
      await vi.advanceTimersByTimeAsync(5000)
      expect(telegramLookups).toBeLessThan(lookupsAfterBudget + 30)
    } finally {
      vi.useRealTimers()
      delete (window as any).Telegram
    }
  })

  it('unmounts only the handlers pushed by its own composable instance', () => {
    const handlers = {
      neighbour: vi.fn(),
      module: vi.fn(),
      ownerFirst: vi.fn(),
      ownerSecond: vi.fn(),
    }

    let neighbourComposable!: ReturnType<typeof useBackButton>
    const neighbourInstance = defineComponent({
      setup() {
        neighbourComposable = useBackButton()
        return () => h('div')
      },
    })
    const neighbour = mount(neighbourInstance)
    neighbourComposable.pushBackState(handlers.neighbour)

    // A module-level handler that no composable instance owns.
    pushBackState(handlers.module)

    let ownerComposable!: ReturnType<typeof useBackButton>
    const ownerInstance = defineComponent({
      setup() {
        ownerComposable = useBackButton()
        ownerComposable.pushBackState(handlers.ownerFirst)
        ownerComposable.pushBackState(handlers.ownerSecond)
        return () => h('div')
      },
    })
    const owner = mount(ownerInstance)

    owner.unmount()

    // The neighbour's handler is still on top of the module-level one: order is
    // preserved and only the unmounted instance's handlers were dropped.
    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(handlers.module).toHaveBeenCalledTimes(1)
    expect(handlers.ownerFirst).not.toHaveBeenCalled()
    expect(handlers.ownerSecond).not.toHaveBeenCalled()

    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(handlers.neighbour).toHaveBeenCalledTimes(1)
    expect(handlers.ownerFirst).not.toHaveBeenCalled()
    expect(handlers.ownerSecond).not.toHaveBeenCalled()

    neighbour.unmount()
  })
})
