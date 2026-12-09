import { computed, ref } from 'vue'
import {
  buildAndroidChromeIntentUrl,
  detectAndroidChrome,
  detectAndroidNonChrome,
  detectAndroidPlatform,
  detectIosPlatform,
  detectIosSafari,
} from './pwaPlatform'

export {
  buildAndroidChromeIntentUrl,
  detectAndroidChrome,
  detectAndroidNonChrome,
  detectAndroidPlatform,
  detectIosPlatform,
  detectIosSafari,
}

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' | string }>
}

type PWAWindow = Window & {
  deferredPrompt?: BeforeInstallPromptEvent | null
}
type PWANavigator = Navigator & {
  standalone?: boolean
}

const deferredPrompt = ref<BeforeInstallPromptEvent | null>(null)
const isInstallable = ref(false)
const isInstalled = ref(false)

function matchesDisplayMode(mode: string): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  try {
    return Boolean(window.matchMedia(`(display-mode: ${mode})`)?.matches)
  } catch {
    return false
  }
}

function syncInstalledState() {
  if (typeof window === 'undefined') return

  const isStandaloneDisplay =
    matchesDisplayMode('standalone') ||
    matchesDisplayMode('fullscreen') ||
    matchesDisplayMode('minimal-ui')
  isInstalled.value = Boolean((window.navigator as PWANavigator).standalone || isStandaloneDisplay)
}

type PwaSubscriber = {
  syncInstalledState: () => void
  onBeforeInstallPrompt: (promptEvent: BeforeInstallPromptEvent) => void
  onAppInstalled: () => void
}

const DISPATCHER_SYMBOL = Symbol.for('trading_bot.pwaInstall.dispatcher')

type PwaDispatcher = {
  subscribers: Set<PwaSubscriber>
}

if (typeof window !== 'undefined') {
  const globalWindow = window as PWAWindow & { [DISPATCHER_SYMBOL]?: PwaDispatcher }
  if (!globalWindow[DISPATCHER_SYMBOL]) {
    const subscribers = new Set<PwaSubscriber>()
    globalWindow[DISPATCHER_SYMBOL] = { subscribers }

    const notifySync = () => {
      for (const subscriber of subscribers) subscriber.syncInstalledState()
    }

    window.addEventListener('load', notifySync)
    if (typeof window.matchMedia === 'function') {
      const standaloneMedia = window.matchMedia('(display-mode: standalone)')
      if (standaloneMedia && typeof standaloneMedia.addEventListener === 'function') {
        standaloneMedia.addEventListener('change', notifySync)
      }
    }

    window.addEventListener('beforeinstallprompt', (event) => {
      const promptEvent = event as BeforeInstallPromptEvent
      // Prevent the mini-infobar from appearing on mobile once for all subscribers.
      promptEvent.preventDefault()
      for (const subscriber of subscribers) subscriber.onBeforeInstallPrompt(promptEvent)
      window.dispatchEvent(new Event('pwa-install-ready'))
    })

    window.addEventListener('appinstalled', () => {
      for (const subscriber of subscribers) subscriber.onAppInstalled()
    })
  }

  globalWindow[DISPATCHER_SYMBOL].subscribers.add({
    syncInstalledState,
    onBeforeInstallPrompt: (promptEvent) => {
      deferredPrompt.value = promptEvent
      globalWindow.deferredPrompt = promptEvent
      isInstallable.value = true
    },
    onAppInstalled: () => {
      deferredPrompt.value = null
      globalWindow.deferredPrompt = null
      isInstallable.value = false
      syncInstalledState()
      isInstalled.value = true
    },
  })

  // Keep standalone state in sync even when the module loads after window.load.
  syncInstalledState()
}

export function usePWAInstall() {
  const isIOS = computed(() => detectIosPlatform())
  const isIOSSafari = computed(() => detectIosSafari())
  const isAndroid = computed(() => detectAndroidPlatform())
  const isAndroidChrome = computed(() => detectAndroidChrome())
  const isAndroidNonChrome = computed(() => detectAndroidNonChrome())

  const installApp = async () => {
    const prompt = deferredPrompt.value || (window as PWAWindow).deferredPrompt
    if (!prompt) return false

    try {
      // Both values are browser-owned promises. Await both so a rejected
      // prompt cannot escape as a detached unhandled rejection.
      await prompt.prompt()
      const { outcome } = await prompt.userChoice
      return outcome === 'accepted'
    } catch {
      return false
    } finally {
      // The browser prompt event is single-use regardless of its outcome.
      deferredPrompt.value = null
      ;(window as PWAWindow).deferredPrompt = null
      isInstallable.value = false
    }
  }

  return {
    isInstallable,
    isInstalled,
    isIOS,
    isIOSSafari,
    isAndroid,
    isAndroidChrome,
    isAndroidNonChrome,
    installApp,
  }
}
