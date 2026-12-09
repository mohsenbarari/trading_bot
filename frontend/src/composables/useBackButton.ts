/**
 * useBackButton — مدیریت دکمه بازگشت مرورگر / تلگرام
 *
 * هر view که navigation داخلی دارد (مودال، ویزارد، ساب‌پیج)
 * می‌تواند state خود را push کند. وقتی کاربر دکمه back می‌زند
 * آخرین state عقب رفته و callback اجرا می‌شود.
 *
 * اگر هیچ state داخلی‌ای نمانده، back پیش‌فرض مرورگر اجرا می‌شود.
 */

import { onMounted, onUnmounted } from 'vue'

type BackHandler = () => void

/**
 * Telegram WebApp is injected asynchronously (and never at all in a normal
 * browser/PWA tab). Polling for it must therefore be bounded: 20 attempts at
 * 100ms covers the lazy script load within ~2s and then stops for good.
 */
const TELEGRAM_INIT_INTERVAL_MS = 100
const MAX_TELEGRAM_INIT_ATTEMPTS = 20

// پشته سراسری — هر ورودی یک callback بازگشت است
const backStack: BackHandler[] = []

let isListening = false
let isTelegramListening = false
let ignoreNextPopState = false
let ignoredPopStateCallback: BackHandler | null = null
let ignoredPopStateFallbackTimer: number | null = null
let telegramInitInterval: any = null
let telegramInitAttempts = 0

function handlePopState() {
  if (ignoreNextPopState) {
    ignoreNextPopState = false
    if (ignoredPopStateFallbackTimer !== null) {
      window.clearTimeout(ignoredPopStateFallbackTimer)
      ignoredPopStateFallbackTimer = null
    }
    const callback = ignoredPopStateCallback
    ignoredPopStateCallback = null
    callback?.()
    return
  }
  if (backStack.length > 0) {
    const handler = backStack.pop()!
    handler()

    // Telegram BackButton — اگر پشته خالی شد مخفی کن
    updateTelegramBackButton()
  }
  // اگر پشته خالی بود مرورگر خودش navigate back می‌کند
}

function updateTelegramBackButton() {
  const tg = (window as any).Telegram?.WebApp
  if (!tg?.BackButton) return
  if (backStack.length > 0) {
    tg.BackButton.show()
  } else {
    tg.BackButton.hide()
  }
}

function handleTelegramBackClick() {
  window.history.back()
}

function stopTelegramInitPolling() {
  if (telegramInitInterval !== null) {
    clearInterval(telegramInitInterval)
    telegramInitInterval = null
  }
}

function initTelegramBackButton() {
  const tg = (window as any).Telegram?.WebApp
  if (tg?.BackButton) {
    if (!isTelegramListening) {
      isTelegramListening = true
      tg.BackButton.onClick(handleTelegramBackClick)
    }
    stopTelegramInitPolling()
    updateTelegramBackButton()
    return
  }

  telegramInitAttempts += 1
  if (telegramInitAttempts >= MAX_TELEGRAM_INIT_ATTEMPTS) {
    stopTelegramInitPolling()
  }
}

function startListening() {
  if (!isListening) {
    isListening = true
    window.addEventListener('popstate', handlePopState)
  }

  initTelegramBackButton()

  if (!isTelegramListening && telegramInitInterval === null) {
    telegramInitAttempts = 0
    telegramInitInterval = setInterval(initTelegramBackButton, TELEGRAM_INIT_INTERVAL_MS)
  }
}

/**
 * یک state داخلی push کن (مثلاً باز شدن مودال یا ورود به ساب‌پیج)
 * @param onBack — وقتی back زده شد چه کاری انجام شود
 */
export function pushBackState(onBack: BackHandler) {
  startListening()
  backStack.push(onBack)

  // یک state خالی به history اضافه کن تا popstate کار کند اما state مربوط به روتر Vue پاک نشود
  const currentState = history.state || {}
  history.pushState(Object.assign({}, currentState, { backStack: backStack.length }), '')

  updateTelegramBackButton()
}

/**
 * حذف آخرین state بدون trigger کردن callback
 * (مثلاً وقتی کاربر خودش دکمه UI رو زد و مودال بسته شد)
 */
export function popBackState() {
  if (backStack.length > 0) {
    backStack.pop()
    ignoreNextPopState = true
    // history entry اضافی را بردار
    history.back()
    updateTelegramBackButton()
    return true
  }
  return false
}

export function popBackStateAfterHistory(onAfterHistoryBack: BackHandler) {
  const didPop = popBackState()
  if (!didPop) {
    onAfterHistoryBack()
    return false
  }

  ignoredPopStateCallback = onAfterHistoryBack
  if (ignoredPopStateFallbackTimer !== null) {
    window.clearTimeout(ignoredPopStateFallbackTimer)
  }
  ignoredPopStateFallbackTimer = window.setTimeout(() => {
    if (!ignoreNextPopState || ignoredPopStateCallback !== onAfterHistoryBack) {
      return
    }
    ignoreNextPopState = false
    ignoredPopStateCallback = null
    ignoredPopStateFallbackTimer = null
    onAfterHistoryBack()
  }, 120) as unknown as number
  return true
}

/**
 * حذف آخرین state بدون دست زدن به history
 * برای actionهایی که خودشان بلافاصله route/ui دیگری را باز می‌کنند
 */
export function discardBackState() {
  if (backStack.length > 0) {
    backStack.pop()
    updateTelegramBackButton()
  }
}

/**
 * پاک کردن همه stateهای مربوط به view فعلی
 * (مثلاً وقتی از یک route خارج می‌شویم)
 * history entries اضافی را نمی‌بردارد چون Vue Router خودش history را مدیریت می‌کند
 * و history.go() باعث بهم ریختن navigation می‌شود
 */
export function clearBackStack() {
  backStack.length = 0
  ignoreNextPopState = false
  ignoredPopStateCallback = null
  if (ignoredPopStateFallbackTimer !== null) {
    window.clearTimeout(ignoredPopStateFallbackTimer)
    ignoredPopStateFallbackTimer = null
  }
  stopTelegramInitPolling()
  telegramInitAttempts = 0
  const tg = (window as any).Telegram?.WebApp
  if (tg?.BackButton && isTelegramListening) {
    tg.BackButton.offClick(handleTelegramBackClick)
  }
  isTelegramListening = false
  updateTelegramBackButton()
}

/**
 * یک callback مشخص را از پشته حذف می‌کند (بدون دست زدن به history یا بقیه
 * callbackهای کامپوننت‌های فعال دیگر).
 */
function removeBackHandler(handler: BackHandler) {
  let removed = false
  for (let index = backStack.length - 1; index >= 0; index -= 1) {
    if (backStack[index] === handler) {
      backStack.splice(index, 1)
      removed = true
    }
  }
  return removed
}

/**
 * Composable برای cleanup خودکار وقتی کامپوننت unmount می‌شود
 *
 * هر نمونه فقط callbackهایی را که خودش push کرده پاک می‌کند. کامپوننت‌های
 * فعال دیگر و callbackهای سطح ماژول دست‌نخورده می‌مانند تا دکمه بازگشت آن‌ها
 * پس از unmount یک همسایه از کار نیفتد.
 */
export function useBackButton() {
  const instanceHandlers = new Set<BackHandler>()

  function instancePushBackState(onBack: BackHandler) {
    instanceHandlers.add(onBack)
    pushBackState(onBack)
  }

  function instancePopBackState() {
    // پشته ماژول بالاترین handler را pop می‌کند؛ همان را از مجموعه این نمونه
    // هم بردار تا cleanup بعدی به آن دست نزند.
    const topHandler = backStack[backStack.length - 1]
    const didPop = popBackState()
    if (didPop && topHandler) instanceHandlers.delete(topHandler)
    return didPop
  }

  function removeInstanceHandlers() {
    if (!instanceHandlers.size) return
    for (const handler of instanceHandlers) removeBackHandler(handler)
    instanceHandlers.clear()
    updateTelegramBackButton()
  }

  function instanceClearBackStack() {
    removeInstanceHandlers()
  }

  onMounted(() => {
    startListening()
  })

  onUnmounted(() => {
    // فقط stateهای این کامپوننت را پاک کن — listener سراسری حذف نمی‌شود
    // چون view دیگری هم ممکن است از آن استفاده کند.
    removeInstanceHandlers()
  })

  return {
    pushBackState: instancePushBackState,
    popBackState: instancePopBackState,
    clearBackStack: instanceClearBackStack,
  }
}
