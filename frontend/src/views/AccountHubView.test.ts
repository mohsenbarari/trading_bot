import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AccountHubView from './AccountHubView.vue'

const accountHubSource = readFileSync(resolve(process.cwd(), 'src/views/AccountHubView.vue'), 'utf8')
const telegramPanelSource = readFileSync(
  resolve(process.cwd(), 'src/components/account/TelegramConnectPanel.vue'),
  'utf8',
)

const accountHubMocks = vi.hoisted(() => ({
  routerPushMock: vi.fn(),
  routerBackMock: vi.fn(),
  apiFetchMock: vi.fn(),
  forceLogoutMock: vi.fn(),
  getStorageCacheSizeMock: vi.fn(),
  setThemePreferenceMock: vi.fn(),
  getWebPushStatusMock: vi.fn(),
  enableWebPushNotificationsMock: vi.fn(),
  pwa: {
    isInstalled: { value: false },
    isInstallable: { value: false },
    installApp: vi.fn(),
  },
  notificationStore: { appUnreadCount: 0 },
  currentUserSummary: {
    value: null as null | Record<string, unknown>,
  },
  loadCurrentUserSummaryMock: vi.fn(),
  requestTelegramLinkMock: vi.fn(),
  openTelegramAccountLinkMock: vi.fn(),
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: accountHubMocks.routerPushMock,
    back: accountHubMocks.routerBackMock,
  }),
}))

vi.mock('../utils/currentUser', () => ({
  currentUserSummary: accountHubMocks.currentUserSummary,
  loadCurrentUserSummary: accountHubMocks.loadCurrentUserSummaryMock,
  canEditOfferOvertimePreference: (value: Record<string, unknown> | null | undefined) =>
    Boolean(value?.role && value.is_accountant !== true && value.customer_tier !== 'tier2'),
  isAuthoritativeCurrentUserSummary: (value: Record<string, unknown> | null | undefined) =>
    Boolean(
      value &&
        typeof value.role === 'string' &&
        value.role.trim() &&
        (value.account_status === 'active' || value.account_status === 'inactive') &&
        typeof value.is_accountant === 'boolean' &&
        typeof value.is_customer === 'boolean',
    ),
}))

vi.mock('../utils/auth', () => ({
  apiFetch: accountHubMocks.apiFetchMock,
  forceLogout: accountHubMocks.forceLogoutMock,
}))

vi.mock('../composables/useStorageCacheMetrics', () => ({
  getStorageCacheSize: accountHubMocks.getStorageCacheSizeMock,
}))

vi.mock('../composables/useTheme', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../composables/useTheme')>()
  const { ref } = await import('vue')
  return {
    ...actual,
    themePreference: ref('system'),
    setThemePreference: accountHubMocks.setThemePreferenceMock,
  }
})

vi.mock('../utils/pwaInstall', () => ({
  usePWAInstall: () => accountHubMocks.pwa,
}))

vi.mock('../stores/notifications', () => ({
  useNotificationStore: () => accountHubMocks.notificationStore,
}))

vi.mock('../services/webPush', () => ({
  getWebPushStatus: accountHubMocks.getWebPushStatusMock,
  enableWebPushNotifications: accountHubMocks.enableWebPushNotificationsMock,
}))

vi.mock('../services/telegramLink', () => ({
  requestTelegramLink: accountHubMocks.requestTelegramLinkMock,
  openTelegramAccountLink: accountHubMocks.openTelegramAccountLinkMock,
  TELEGRAM_LINK_UNAVAILABLE_MESSAGE: 'لینک اتصال تلگرام آماده نشد.',
  TELEGRAM_LINK_REQUEST_FAILED_MESSAGE: 'ساخت لینک اتصال تلگرام ناموفق بود.',
}))

async function mountView() {
  const wrapper = mount(AccountHubView, { attachTo: document.body })
  await flushPromises()
  return wrapper
}

function findAction(wrapper: ReturnType<typeof mount>, label: string) {
  return wrapper.findAll('.hub-action').find((action) => action.text().includes(label))
}

function findGroupTitle(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll('.ui-inset-group__title').map((title) => title.text())
}

function bodyDialog() {
  return document.body.querySelector<HTMLElement>('.ui-confirm-dialog')
}

function bodyDialogButtons() {
  const dialog = bodyDialog()
  if (!dialog) throw new Error('Expected a teleported confirmation dialog.')
  const buttons = dialog.querySelectorAll<HTMLButtonElement>('button')
  if (buttons.length !== 2) throw new Error('Expected cancel and confirm buttons.')
  return { cancel: buttons[0]!, confirm: buttons[1]! }
}

function authoritativeUser(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    role: 'عادی',
    full_name: 'محمد',
    account_name: 'mohammad',
    account_status: 'active',
    is_accountant: false,
    is_customer: false,
    ...overrides,
  }
}

describe('AccountHubView.vue', () => {
  beforeEach(() => {
    accountHubMocks.routerPushMock.mockReset()
    accountHubMocks.routerBackMock.mockReset()
    accountHubMocks.apiFetchMock.mockReset()
    accountHubMocks.forceLogoutMock.mockReset()
    accountHubMocks.getStorageCacheSizeMock.mockReset()
    accountHubMocks.setThemePreferenceMock.mockReset()
    accountHubMocks.getWebPushStatusMock.mockReset()
    accountHubMocks.enableWebPushNotificationsMock.mockReset()
    accountHubMocks.pwa.installApp.mockReset()
    accountHubMocks.pwa.isInstalled.value = false
    accountHubMocks.pwa.isInstallable.value = false
    accountHubMocks.notificationStore.appUnreadCount = 0
    accountHubMocks.loadCurrentUserSummaryMock.mockReset()
    accountHubMocks.requestTelegramLinkMock.mockReset()
    accountHubMocks.openTelegramAccountLinkMock.mockReset()
    accountHubMocks.currentUserSummary.value = null
    accountHubMocks.getStorageCacheSizeMock.mockResolvedValue('12.50 MB')
    accountHubMocks.getWebPushStatusMock.mockResolvedValue({ state: 'unsubscribed' })
    accountHubMocks.enableWebPushNotificationsMock.mockResolvedValue({ state: 'subscribed' })
    accountHubMocks.apiFetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/sessions/active') {
        return { ok: true, json: async () => [{ id: 901, is_current: true }] }
      }
      if (url === '/api/sessions/901') {
        return { ok: true, json: async () => ({ detail: 'نشست با موفقیت پایان یافت' }) }
      }
      return { ok: false, json: async () => null }
    })
    accountHubMocks.loadCurrentUserSummaryMock.mockImplementation(async () => ({
      state: accountHubMocks.currentUserSummary.value ? 'ready' : 'error',
      source: 'network',
      user: accountHubMocks.currentUserSummary.value,
      error: accountHubMocks.currentUserSummary.value ? null : new Error('identity unavailable'),
    }))
    sessionStorage.clear()
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('renders a top bar without any back control plus the four M3 hub groups', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()

    expect(accountHubMocks.loadCurrentUserSummaryMock).toHaveBeenCalledWith({ force: true })
    expect(wrapper.get('.ui-top-bar__title').text()).toBe('حساب')
    expect(wrapper.find('.account-return-control').exists()).toBe(false)
    expect(accountHubMocks.routerBackMock).not.toHaveBeenCalled()
    expect(accountHubSource).not.toContain('account-return-control')
    expect(accountHubSource).not.toContain('router.back()')
    expect(findGroupTitle(wrapper)).toEqual([
      'پروفایل',
      'معاملات و اتصالات',
      'اعلان‌ها',
      'امنیت و حافظه',
    ])
    expect(wrapper.findAll('.account-section-card')).toHaveLength(4)
    expect(wrapper.text()).not.toContain('مرکز حساب کاربری')
    expect(wrapper.text()).toContain('محمد')
    expect(wrapper.get('.account-profile-row').text()).toContain('م')
    expect(wrapper.find('.account-status-badge').exists()).toBe(false)
    expect(accountHubSource).not.toMatch(/account-hub-page\s*\{[^}]*padding-bottom/)
  })

  it('routes profile, overtime settings, sessions, storage and notifications', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({ offer_overtime_minutes: 3 })

    const wrapper = await mountView()

    await wrapper.get('.account-profile-row').trigger('click')
    await findAction(wrapper, 'وقت اضافه لفظ‌ها')!.trigger('click')
    await findAction(wrapper, 'نشست‌های فعال')!.trigger('click')
    await findAction(wrapper, 'حافظه و داده‌ها')!.trigger('click')
    await findAction(wrapper, 'اعلان‌ها')!.trigger('click')

    expect(accountHubMocks.routerPushMock).toHaveBeenNthCalledWith(1, { name: 'profile' })
    expect(accountHubMocks.routerPushMock).toHaveBeenNthCalledWith(2, { name: 'settings' })
    expect(accountHubMocks.routerPushMock).toHaveBeenNthCalledWith(3, { name: 'account-security' })
    expect(accountHubMocks.routerPushMock).toHaveBeenNthCalledWith(4, { name: 'account-storage' })
    expect(accountHubMocks.routerPushMock).toHaveBeenNthCalledWith(5, {
      name: 'account-notifications',
    })
    expect(accountHubMocks.routerBackMock).not.toHaveBeenCalled()
  })

  it('shows the persisted overtime minutes as a Persian-digit subtitle', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({ offer_overtime_minutes: 3 })

    const wrapper = await mountView()

    expect(findAction(wrapper, 'وقت اضافه لفظ‌ها')!.text()).toContain('۳ دقیقه')
    expect(wrapper.text()).not.toContain('تنظیمات کاربری')
    wrapper.unmount()

    accountHubMocks.currentUserSummary.value = authoritativeUser({ offer_overtime_minutes: 0 })
    const zeroWrapper = await mountView()
    expect(findAction(zeroWrapper, 'وقت اضافه لفظ‌ها')!.text()).toContain('غیرفعال')
  })

  it('hydrates the storage size inline without claiming an empty cache on failure', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()

    expect(accountHubMocks.getStorageCacheSizeMock).toHaveBeenCalledTimes(1)
    expect(findAction(wrapper, 'حافظه و داده‌ها')!.text()).toContain('۱۲.۵۰ MB')
    wrapper.unmount()

    accountHubMocks.getStorageCacheSizeMock.mockRejectedValueOnce(new Error('raw-size-cause'))
    const failingWrapper = await mountView()
    const storageRow = findAction(failingWrapper, 'حافظه و داده‌ها')!
    expect(storageRow.text()).not.toContain('0.00 MB')
    expect(storageRow.text()).not.toContain('۱۲.۵۰ MB')
  })

  it('switches the appearance through the M3 segmented button', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()
    const themeRow = wrapper.get('.account-theme-row')

    expect(themeRow.text()).toContain('ظاهر برنامه')
    expect(themeRow.text()).toContain('سیستم')
    const segments = themeRow.findAll('[role="radio"]')
    expect(segments).toHaveLength(3)

    const darkSegment = segments.find((segment) => segment.text() === 'تیره')
    await darkSegment!.trigger('click')

    expect(accountHubMocks.setThemePreferenceMock).toHaveBeenCalledWith('dark')
  })

  it('reflects the truthful Web Push state and activates it from the switch', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()
    const switchButton = wrapper.get('.account-push-switch [role="switch"]')

    expect(wrapper.text()).toContain('اعلان مرورگر')
    expect(wrapper.text()).toContain('فقط برای همین مرورگر.')
    expect(switchButton.attributes('aria-checked')).toBe('false')
    expect(switchButton.attributes('disabled')).toBeUndefined()

    await switchButton.trigger('click')
    await flushPromises()

    expect(accountHubMocks.enableWebPushNotificationsMock).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('فعال شد')
    const updatedSwitch = wrapper.get('.account-push-switch [role="switch"]')
    expect(updatedSwitch.attributes('aria-checked')).toBe('true')
    expect(updatedSwitch.attributes('disabled')).toBeDefined()
    wrapper.unmount()

    accountHubMocks.getWebPushStatusMock.mockResolvedValue({ state: 'permission-blocked' })
    const blockedWrapper = await mountView()
    expect(
      blockedWrapper.get('.account-push-switch [role="switch"]').attributes('disabled'),
    ).toBeDefined()
    expect(blockedWrapper.text()).toContain('مسدود در مرورگر')
    blockedWrapper.unmount()

    accountHubMocks.getWebPushStatusMock.mockRejectedValueOnce(new Error('push-status-failed'))
    const failingWrapper = await mountView()
    expect(failingWrapper.text()).toContain('خطا')
    await failingWrapper.get('.account-push-retry').trigger('click')
    await flushPromises()
    expect(accountHubMocks.getWebPushStatusMock).toHaveBeenCalledTimes(4)
  })

  it('shows a compact unread badge on the notifications row', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()
    accountHubMocks.notificationStore.appUnreadCount = 4

    const wrapper = await mountView()
    const notificationsRow = findAction(wrapper, 'اعلان‌ها')!

    expect(notificationsRow.get('.account-unread-badge').text()).toBe('۴')
    expect(wrapper.findAll('.account-unread-badge')).toHaveLength(1)
  })

  it('confirms logout in a teleported dialog, ends the current session and clears local auth', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()
    const logoutRow = wrapper.get('.account-logout-row')
    expect(logoutRow.text()).toContain('خروج از این دستگاه')

    await logoutRow.trigger('click')
    expect(bodyDialog()).not.toBeNull()
    expect(bodyDialog()!.textContent).toContain('خروج از حساب')
    expect(bodyDialog()!.textContent).toContain('نشست‌های دیگر تغییر نمی‌کنند')
    expect(accountHubMocks.apiFetchMock).not.toHaveBeenCalled()
    expect(accountHubMocks.forceLogoutMock).not.toHaveBeenCalled()

    bodyDialogButtons().cancel.click()
    await flushPromises()
    expect(bodyDialog()).toBeNull()
    expect(accountHubMocks.apiFetchMock).not.toHaveBeenCalled()
    expect(accountHubMocks.forceLogoutMock).not.toHaveBeenCalled()

    await wrapper.get('.account-logout-row').trigger('click')
    bodyDialogButtons().confirm.click()
    await flushPromises()

    expect(accountHubMocks.apiFetchMock.mock.calls.map(([url]) => url)).toEqual([
      '/api/sessions/active',
      '/api/sessions/901',
    ])
    expect(accountHubMocks.apiFetchMock.mock.calls[1]?.[1]).toMatchObject({ method: 'DELETE' })
    expect(accountHubMocks.forceLogoutMock).toHaveBeenCalledTimes(1)
    expect(sessionStorage.getItem('stage4_local_logout_result_v1')).toBe('server-confirmed')
    expect(bodyDialog()).toBeNull()
  })

  it('supports string current session IDs during confirmed logout', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()
    accountHubMocks.apiFetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/sessions/active') {
        return { ok: true, json: async () => [{ id: 'session-current', is_current: true }] }
      }
      if (url === '/api/sessions/session-current') {
        return { ok: true, json: async () => ({ detail: 'نشست با موفقیت پایان یافت' }) }
      }
      return { ok: false, json: async () => null }
    })

    const wrapper = await mountView()
    await wrapper.get('.account-logout-row').trigger('click')
    bodyDialogButtons().confirm.click()
    await flushPromises()

    expect(accountHubMocks.apiFetchMock.mock.calls.map(([url]) => url)).toEqual([
      '/api/sessions/active',
      '/api/sessions/session-current',
    ])
    expect(accountHubMocks.apiFetchMock.mock.calls[1]?.[1]).toMatchObject({ method: 'DELETE' })
    expect(sessionStorage.getItem('stage4_local_logout_result_v1')).toBe('server-confirmed')
    expect(accountHubMocks.forceLogoutMock).toHaveBeenCalledTimes(1)
  })

  it('falls back to a local-only receipt when the server cannot confirm logout', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()
    accountHubMocks.apiFetchMock.mockImplementation(async () => {
      throw new Error('raw-logout-cause')
    })

    const wrapper = await mountView()
    await wrapper.get('.account-logout-row').trigger('click')
    bodyDialogButtons().confirm.click()
    await flushPromises()

    expect(accountHubMocks.forceLogoutMock).toHaveBeenCalledTimes(1)
    expect(sessionStorage.getItem('stage4_local_logout_result_v1')).toBe('local-only')
    expect(wrapper.text()).not.toContain('raw-logout-cause')
  })

  it('keeps accountants to profile, storage and notifications without session or logout actions', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      role: 'عادی',
      account_name: 'accountant',
      is_accountant: true,
    })

    const wrapper = await mountView()

    expect(wrapper.text()).not.toContain('مدیریت نشست برای حسابدار فعال نیست')
    expect(findAction(wrapper, 'نشست‌های فعال')).toBeUndefined()
    expect(wrapper.find('.account-logout-row').exists()).toBe(false)
    expect(wrapper.findAll('.hub-action').map((action) => action.text())).toEqual([
      expect.stringContaining('محمد'),
      expect.stringContaining('اعلان‌ها'),
      expect.stringContaining('حافظه و داده‌ها'),
    ])
    expect(bodyDialog()).toBeNull()

    await wrapper.get('.account-profile-row').trigger('click')
    await findAction(wrapper, 'حافظه و داده‌ها')!.trigger('click')
    await findAction(wrapper, 'اعلان‌ها')!.trigger('click')

    expect(accountHubMocks.routerPushMock.mock.calls.map(([location]) => location.name)).toEqual([
      'profile',
      'account-storage',
      'account-notifications',
    ])
    expect(accountHubMocks.apiFetchMock).not.toHaveBeenCalled()
    expect(accountHubMocks.forceLogoutMock).not.toHaveBeenCalled()
  })

  it('keeps the hub free of the old accordion, metric cards and guidance copy', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser()

    const wrapper = await mountView()

    expect(wrapper.findAll('.ui-metric-card')).toHaveLength(0)
    expect(wrapper.findAll('.account-guidance-item')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('راهنمای دسترسی')
    expect(wrapper.findAll('.account-accordion')).toHaveLength(0)
  })

  it('shows inactive account status inside the profile row', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      full_name: '',
      account_name: 'blocked-user',
      account_status: 'inactive',
    })

    const wrapper = await mountView()

    expect(wrapper.text()).toContain('blocked-user')
    expect(wrapper.get('.account-status-badge').text()).toBe('حساب غیرفعال')
  })

  it('shows a restriction marker without inventing a positive status', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      account_name: 'restricted-user',
      global_web_locked_at: '2026-08-09T11:00:00Z',
    })

    const wrapper = await mountView()

    expect(wrapper.get('.account-status-badge').text()).toBe('دسترسی محدود')
  })

  it('keeps the Telegram connection inside the trades group and disables it after linking', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      account_name: 'telegram-user',
      can_connect_telegram: true,
      telegram_linked: false,
    })
    accountHubMocks.requestTelegramLinkMock.mockResolvedValue({
      telegram_linked: false,
      can_connect_telegram: true,
      bot_username: 'example_bot',
      telegram_url: 'https://t.me/example_bot?start=link_token',
      start_parameter: 'link_token',
    })
    accountHubMocks.openTelegramAccountLinkMock.mockReturnValueOnce(true)

    const wrapper = await mountView()

    expect(wrapper.get('.account-telegram-panel').text()).toContain('اتصال تلگرام')
    expect(wrapper.get('.account-telegram-panel').text()).not.toContain('ضربه بزنید')
    expect(telegramPanelSource).not.toContain('ضربه بزنید')
    expect(telegramPanelSource).toMatch(/border:\s*0/)
    expect(telegramPanelSource).not.toMatch(/border-radius:\s*12px/)
    expect(telegramPanelSource).toContain('v-ripple')
    expect(telegramPanelSource).toContain('var(--md-sys-color-on-surface-variant)')
    expect(telegramPanelSource).toContain('var(--md-sys-color-outline-variant)')

    await wrapper.get('.telegram-connect-panel').trigger('click')
    await flushPromises()

    expect(accountHubMocks.requestTelegramLinkMock).toHaveBeenCalledTimes(1)
    expect(accountHubMocks.openTelegramAccountLinkMock).toHaveBeenCalledWith(
      expect.objectContaining({
        bot_username: 'example_bot',
        telegram_url: 'https://t.me/example_bot?start=link_token',
        start_parameter: 'link_token',
      }),
    )

    wrapper.unmount()
    accountHubMocks.requestTelegramLinkMock.mockReset()

    accountHubMocks.currentUserSummary.value = authoritativeUser({
      account_name: 'linked-user',
      can_connect_telegram: true,
      telegram_linked: true,
    })

    const linkedWrapper = await mountView()
    expect(linkedWrapper.get('.account-telegram-panel').text()).toContain('متصل')
    expect(linkedWrapper.get('.telegram-connect-panel').attributes('disabled')).toBeDefined()

    await linkedWrapper.get('.telegram-connect-panel').trigger('click')
    expect(accountHubMocks.requestTelegramLinkMock).not.toHaveBeenCalled()
  })

  it('keeps hostile Telegram receipt metadata out of the account surface', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      account_name: 'telegram-receipt-user',
      can_connect_telegram: true,
      telegram_linked: false,
    })
    accountHubMocks.requestTelegramLinkMock.mockResolvedValue({
      telegram_linked: false,
      can_connect_telegram: true,
      bot_username: 'example_bot',
      telegram_url: 'javascript:alert(1)',
      start_parameter: 'link_hostile',
      detail: 'server=iran route=/api/internal/telegram/link',
    })

    const wrapper = await mountView()
    await wrapper.get('.telegram-connect-panel').trigger('click')
    await flushPromises()

    expect(wrapper.get('.telegram-connect-panel__error').text()).toBe(
      'لینک اتصال تلگرام آماده نشد.',
    )
    expect(wrapper.text()).not.toContain('server=iran')
    expect(wrapper.text()).not.toContain('/api/internal/telegram/link')
    expect(wrapper.text()).not.toContain('javascript:alert(1)')
    expect(accountHubMocks.openTelegramAccountLinkMock).toHaveBeenCalledWith(
      expect.objectContaining({ telegram_url: 'javascript:alert(1)' }),
    )
  })

  it('offers the install row only while the app is installable and shows latest iOS / Open-in-Chrome sheets', async () => {
    const originalUa = window.navigator.userAgent
    const originalMaxTouchPoints = window.navigator.maxTouchPoints

    try {
      accountHubMocks.currentUserSummary.value = authoritativeUser()
      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
      })
      Object.defineProperty(window.navigator, 'maxTouchPoints', { configurable: true, value: 0 })

      const hiddenWrapper = await mountView()
      expect(hiddenWrapper.find('.account-install-row').exists()).toBe(false)
      hiddenWrapper.unmount()

      accountHubMocks.pwa.isInstallable.value = true
      const installableWrapper = await mountView()
      await installableWrapper.get('.account-install-row').trigger('click')
      expect(accountHubMocks.pwa.installApp).toHaveBeenCalledTimes(1)
      installableWrapper.unmount()

      accountHubMocks.pwa.isInstallable.value = false
      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value:
          'Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 Version/26.0 Mobile/15E148 Safari/604.1',
      })
      const iosWrapper = await mountView()
      await iosWrapper.get('.account-install-row').trigger('click')
      await flushPromises()
      expect(document.body.textContent).toContain('View More')
      expect(document.body.textContent).toContain('Open as Web App')
      iosWrapper.unmount()

      Object.defineProperty(window.navigator, 'userAgent', {
        configurable: true,
        value: 'Mozilla/5.0 (Android 14; Mobile; rv:131.0) Gecko/131.0 Firefox/131.0',
      })
      const nonChromeWrapper = await mountView()
      await nonChromeWrapper.get('.account-install-row').trigger('click')
      await flushPromises()
      const chromeLink = document.body.querySelector<HTMLAnchorElement>(
        '[data-test="account-pwa-open-chrome-btn"]',
      )
      expect(chromeLink).not.toBeNull()
      expect(chromeLink?.getAttribute('href')).toMatch(/^intent:\/\/.*package=com\.android\.chrome/)
      nonChromeWrapper.unmount()

      accountHubMocks.pwa.isInstalled.value = true
      const installedWrapper = await mountView()
      expect(installedWrapper.find('.account-install-row').exists()).toBe(false)
    } finally {
      Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: originalUa })
      Object.defineProperty(window.navigator, 'maxTouchPoints', {
        configurable: true,
        value: originalMaxTouchPoints,
      })
    }
  })

  it('does not invent identity or active status when the account request fails', async () => {
    accountHubMocks.loadCurrentUserSummaryMock.mockResolvedValueOnce({
      state: 'error',source: 'network',user: null,error: new Error('offline'),
    })

    const wrapper = await mountView()

    expect(wrapper.find('.account-identity-error').exists()).toBe(true)
    expect(wrapper.findAll('.hub-action')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('فعال')
  })

  it('renders no account or session destinations for a role-only cached identity', async () => {
    accountHubMocks.currentUserSummary.value = { id: 91, role: 'عادی', account_name: 'partial91' }
    accountHubMocks.loadCurrentUserSummaryMock.mockResolvedValueOnce({
      state: 'ready',source: 'cache',user: accountHubMocks.currentUserSummary.value,error: null,
    })

    const wrapper = await mountView()

    expect(wrapper.find('.account-identity-error').exists()).toBe(true)
    expect(wrapper.findAll('.hub-action')).toHaveLength(0)
    expect(wrapper.text()).not.toMatch(/نشست‌های فعال|حافظه و داده‌ها|اعلان‌ها/)
  })

  it('marks an authoritative cached account as stale while the initial refresh is pending', async () => {
    let resolveRefresh: ((value: Record<string, unknown>) => void) | null = null
    accountHubMocks.currentUserSummary.value = authoritativeUser({
      account_name: 'cached-account',
    })
    accountHubMocks.loadCurrentUserSummaryMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveRefresh = resolve
        }),
    )

    const wrapper = await mountView()

    expect(wrapper.get('.account-identity-stale').text()).toContain('نسخه ذخیره‌شده قبلی')
    expect(findAction(wrapper, 'نشست‌های فعال')?.exists()).toBe(true)

    if (!resolveRefresh) throw new Error('Expected identity refresh resolver')
    ;(resolveRefresh as (value: Record<string, unknown>) => void)({
      state: 'ready',source: 'network',user: accountHubMocks.currentUserSummary.value,error: null,
    })
    await flushPromises()

    expect(wrapper.find('.account-identity-stale').exists()).toBe(false)
  })

  it('keeps a stale authoritative account without an active badge', async () => {
    accountHubMocks.currentUserSummary.value = authoritativeUser({ account_name: 'cached9' })
    accountHubMocks.loadCurrentUserSummaryMock.mockResolvedValueOnce({
      state: 'stale',source: 'cache',user: accountHubMocks.currentUserSummary.value,error: new Error('refresh failed'),
    })

    const wrapper = await mountView()

    expect(wrapper.get('.account-identity-stale').text()).toContain('نسخه ذخیره‌شده قبلی')
    expect(wrapper.find('.account-status-badge').exists()).toBe(false)
    expect(findAction(wrapper, 'نشست‌های فعال')?.exists()).toBe(true)
  })
})
