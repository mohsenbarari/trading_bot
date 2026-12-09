import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const adminMessagesMocks = vi.hoisted(() => ({
  apiFetchMock: vi.fn(),
  scrollIntoViewMock: vi.fn(),
}))

vi.mock('../utils/auth', () => ({
  apiFetch: adminMessagesMocks.apiFetchMock,
}))

function responseOf(data: unknown) {
  return {
    ok: true,
    json: async () => data,
  }
}

function confirmDialogButton(label: string) {
  const dialogs = document.body.querySelectorAll<HTMLElement>('.ui-confirm-dialog')
  expect(dialogs.length).toBeGreaterThan(0)
  const dialog = dialogs[dialogs.length - 1]!
  const button = Array.from(dialog.querySelectorAll('button')).find(
    (item) => item.textContent?.trim() === label,
  )
  expect(button).toBeTruthy()
  return button!
}

type MarketMessageFixture = {
  id: number
  content: string
  is_active: boolean
  notified_recipients_count: number
  published_at: string
  created_at: string
  created_by_id: number
  created_by_name: string
  reused_from_id: null
}

type BroadcastMessageFixture = {
  id: number
  content: string
  target_groups: string[]
  recipient_count: number
  published_at: string
  created_at: string
  created_by_id: number
  created_by_name: string
}

describe('AdminMessagesView.vue', () => {
  beforeEach(() => {
    adminMessagesMocks.scrollIntoViewMock.mockReset()
    HTMLElement.prototype.scrollIntoView = adminMessagesMocks.scrollIntoViewMock
    const currentPublishedAt = '2026-05-29T08:00:00Z'
    let currentMarketMessage: MarketMessageFixture | null = {
      id: 1,
      content: 'پیام فعال بازار',
      is_active: true,
      notified_recipients_count: 3,
      published_at: currentPublishedAt,
      created_at: currentPublishedAt,
      created_by_id: 99,
      created_by_name: 'admin',
      reused_from_id: null,
    }
    let marketHistory: MarketMessageFixture[] = [
      { ...currentMarketMessage },
      {
        id: 11,
        content: 'پیام قبلی بازار',
        is_active: false,
        notified_recipients_count: 1,
        published_at: '2026-05-28T08:00:00Z',
        created_at: '2026-05-28T08:00:00Z',
        created_by_id: 99,
        created_by_name: 'admin',
        reused_from_id: null,
      },
    ]
    let broadcastHistory: BroadcastMessageFixture[] = [
      {
        id: 2,
        content: 'پیام قبلی همگانی',
        target_groups: ['users', 'customers'],
        recipient_count: 4,
        published_at: '2026-05-29T09:00:00Z',
        created_at: '2026-05-29T09:00:00Z',
        created_by_id: 99,
        created_by_name: 'admin',
      },
    ]

    adminMessagesMocks.apiFetchMock.mockReset()
    adminMessagesMocks.apiFetchMock.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = init?.method || 'GET'
      if (path === '/api/admin-messages/market/current' && method === 'GET') {
        return responseOf(currentMarketMessage)
      }
      if (path.startsWith('/api/admin-messages/market/history')) {
        return responseOf(marketHistory)
      }
      if (path.startsWith('/api/admin-messages/broadcasts/history')) {
        return responseOf(broadcastHistory)
      }
      if (path === '/api/admin-messages/market' && method === 'POST') {
        const payload = JSON.parse(String(init?.body || '{}'))
        currentMarketMessage = {
          id: 99,
          content: payload.content,
          is_active: true,
          notified_recipients_count: 5,
          published_at: '2026-05-29T10:30:00Z',
          created_at: '2026-05-29T10:30:00Z',
          created_by_id: 99,
          created_by_name: 'admin',
          reused_from_id: null,
        }
        marketHistory = [
          currentMarketMessage,
          ...marketHistory.map((message) => ({ ...message, is_active: false })),
        ]
        return responseOf(currentMarketMessage)
      }
      if (path === '/api/admin-messages/market/current' && method === 'DELETE') {
        const cleared = currentMarketMessage ? { ...currentMarketMessage, is_active: false } : null
        currentMarketMessage = null
        marketHistory = marketHistory.map((message) => ({
          ...message,
          is_active: false,
        }))
        return responseOf(cleared)
      }
      if (path === '/api/admin-messages/broadcasts' && method === 'POST') {
        const payload = JSON.parse(String(init?.body || '{}'))
        const created = {
          id: 100,
          content: payload.content,
          target_groups: payload.target_groups,
          recipient_count: 6,
          delivered_user_ids: [10, 11, 12, 13, 14, 15],
          published_at: '2026-05-29T10:31:00Z',
          created_at: '2026-05-29T10:31:00Z',
          created_by_id: 99,
          created_by_name: 'admin',
        }
        broadcastHistory = [created, ...broadcastHistory]
        return responseOf(created)
      }
      return responseOf(null)
    })
  })

  it('starts on the live market tab and keeps the chat workspace one click away', async () => {
    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    expect(wrapper.find('[data-test="message-mode-market"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="message-mode-chat"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="message-mode-market"]').classes()).toContain('ui-button')
    expect(wrapper.get('[data-test="message-mode-chat"]').classes()).toContain('ui-button')
    expect(wrapper.get('[data-test="message-mode-market"]').attributes('role')).toBe('tab')
    expect(wrapper.get('[data-test="message-mode-market"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[data-test="message-mode-market"]').attributes('tabindex')).toBe('0')
    expect(wrapper.get('[data-test="message-mode-chat"]').attributes('aria-selected')).toBe('false')
    expect(wrapper.get('[data-test="message-mode-chat"]').attributes('tabindex')).toBe('-1')
    expect(wrapper.text()).toContain('ارسال پیام در بازار')

    // The market workspace is the default landing panel, not an empty void.
    expect(wrapper.find('[data-test="market-panel"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="market-panel"]').attributes('role')).toBe('tabpanel')
    expect(wrapper.get('[data-test="market-panel"]').attributes('aria-labelledby')).toBe('admin-message-tab-market')
    expect(wrapper.find('[data-test="broadcast-panel"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('پیام فعال بازار')
    expect(wrapper.text()).toContain('مشاهده همه پیام')
    expect(wrapper.get('[data-test="market-pin-expand"]').classes()).toContain('ui-button')
    expect(wrapper.find('[data-test="market-history-list"]').exists()).toBe(false)
    expect(wrapper.find('.history-header--market .history-badge').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('به‌صورت پیش‌فرض بسته است تا تمرکز روی پیام فعال و composer بماند.')
    expect(wrapper.text()).not.toContain('اگر از تاریخچه روی قلم بزنی، صفحه روی همین کادر می‌آید و متن برای ویرایش اینجا قرار می‌گیرد.')
    expect(wrapper.text()).not.toContain('کاراکتر')

    await wrapper.get('[data-test="market-history-help"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="market-history-help-note"]').text()).toContain('متن همان پیام به کادر پایین منتقل می‌شود')

    await wrapper.get('[data-test="market-composer-help"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="market-composer-help-note"]').text()).toContain('فقط یک پیام می‌تواند هم‌زمان در بازار پین باشد')
    expect(wrapper.get('[data-test="market-composer-help-note"]').text()).not.toContain('اگر روی آیکن مداد')

    const marketHistoryToggle = wrapper.get('[data-test="market-history-toggle"]')
    expect(marketHistoryToggle.classes()).toContain('ui-icon-button')
    await marketHistoryToggle.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="market-history-list"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('پیام قبلی بازار')

    const marketHistoryEdit = wrapper.get('[data-test="market-history-edit-11"]')
    expect(marketHistoryEdit.classes()).toContain('ui-icon-button')
    await marketHistoryEdit.trigger('click')
    await flushPromises()

    const marketTextarea = wrapper.get('[data-test="market-composer-input"]')
    expect(marketTextarea.classes()).toContain('ui-textarea')
    expect((marketTextarea.element as HTMLTextAreaElement).value).toBe('پیام قبلی بازار')
    expect(adminMessagesMocks.scrollIntoViewMock).toHaveBeenCalled()

    await wrapper.get('[data-test="message-mode-chat"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="broadcast-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="market-panel"]').exists()).toBe(false)
  }, 10_000)

  it('supports keyboard navigation between management message tabs', async () => {
    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    const marketTab = wrapper.get('[data-test="message-mode-market"]')
    const chatTab = wrapper.get('[data-test="message-mode-chat"]')

    await marketTab.trigger('keydown', { key: 'ArrowLeft' })
    await flushPromises()

    expect(chatTab.attributes('aria-selected')).toBe('true')
    expect(chatTab.attributes('tabindex')).toBe('0')
    expect(wrapper.get('[data-test="broadcast-panel"]').attributes('role')).toBe('tabpanel')
    expect(wrapper.get('[data-test="broadcast-panel"]').attributes('aria-labelledby')).toBe('admin-message-tab-chat')

    await chatTab.trigger('keydown', { key: 'Home' })
    await flushPromises()

    expect(marketTab.attributes('aria-selected')).toBe('true')
    expect(marketTab.attributes('tabindex')).toBe('0')
    expect(wrapper.find('[data-test="market-panel"]').exists()).toBe(true)
  })

  it('publishes market and chat management messages through their own tabs', async () => {
    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    await wrapper.get('[data-test="message-mode-market"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-test="market-history-toggle"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="market-history-edit-11"]').trigger('click')
    await flushPromises()

    const marketPrimaryAction = wrapper.findAll('.primary-action')[0]!
    expect(marketPrimaryAction.classes()).toContain('ui-button')
    await marketPrimaryAction.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('پیام بازار برای ۵ نفر اعلان شد')

    await wrapper.get('[data-test="message-mode-chat"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('پیام قبلی همگانی')

    const reuseButtons = wrapper.findAll('button').filter((button) => button.text().includes('استفاده مجدد'))
    expect(reuseButtons[0]!.classes()).toContain('ui-button')
    await reuseButtons[0]!.trigger('click')
    await flushPromises()

    const textareas = wrapper.findAll('textarea')
    expect(textareas[0]!.classes()).toContain('ui-textarea')
    expect((textareas[0]!.element as HTMLTextAreaElement).value).toBe('پیام قبلی همگانی')
    const targetInputs = wrapper.findAll('.target-option-input')
    expect(targetInputs[0]!.classes()).toContain('ui-checkbox')
    await targetInputs[0]!.setValue(true)
    await targetInputs[1]!.setValue(true)

    const broadcastPrimaryAction = wrapper.findAll('.primary-action')[0]!
    expect(broadcastPrimaryAction.classes()).toContain('ui-button')
    await broadcastPrimaryAction.trigger('click')
    await flushPromises()

    const marketCall = adminMessagesMocks.apiFetchMock.mock.calls.find(([path]) => path === '/api/admin-messages/market')
    const broadcastCall = adminMessagesMocks.apiFetchMock.mock.calls.find(([path]) => path === '/api/admin-messages/broadcasts')
    expect(JSON.parse(String(marketCall?.[1]?.body))).toEqual({ content: 'پیام قبلی بازار' })
    expect(JSON.parse(String(broadcastCall?.[1]?.body))).toEqual({
      content: 'پیام قبلی همگانی',
      target_groups: ['users', 'customers', 'managers'],
    })
    expect(wrapper.text()).toContain('پیام برای ۶ نفر ارسال شد')
  })

  it('clears the active market pin from the market lane after confirmation', async () => {
    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    expect(wrapper.get('[data-test="clear-market-pin"]').classes()).toContain('ui-button')
    await wrapper.get('[data-test="clear-market-pin"]').trigger('click')
    await flushPromises()

    const dialog = document.body.querySelector('.ui-confirm-dialog')
    expect(dialog).not.toBeNull()
    expect(dialog?.textContent).toContain('برداشتن پیام پین‌شده از بازار؟')
    expect(dialog?.textContent).toContain('لغو یا Escape هیچ تغییری ایجاد نمی‌کند.')
    expect(
      adminMessagesMocks.apiFetchMock.mock.calls.some(
        ([path, init]) => path === '/api/admin-messages/market/current' && init?.method === 'DELETE',
      ),
    ).toBe(false)

    confirmDialogButton('برداشتن از بازار').click()
    await flushPromises()

    const clearCall = adminMessagesMocks.apiFetchMock.mock.calls.find(
      ([path, init]) => path === '/api/admin-messages/market/current' && init?.method === 'DELETE',
    )
    expect(clearCall).toBeTruthy()
    expect(wrapper.text()).toContain('پین فعال بازار برداشته شد')
    expect(wrapper.text()).not.toContain('در حال حاضر هیچ پیام پین‌شده‌ای برای بازار فعال نیست')

    await wrapper.get('[data-test="market-empty-help"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="market-empty-help-note"]').text()).toContain('در حال حاضر هیچ پیام پین‌شده‌ای برای بازار فعال نیست')
  })

  it('skips the unpin DELETE when the confirmation is cancelled', async () => {
    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    await wrapper.get('[data-test="clear-market-pin"]').trigger('click')
    await flushPromises()

    expect(document.body.querySelector('.ui-confirm-dialog')).not.toBeNull()
    confirmDialogButton('انصراف').click()
    await flushPromises()

    expect(
      adminMessagesMocks.apiFetchMock.mock.calls.some(
        ([path, init]) => path === '/api/admin-messages/market/current' && init?.method === 'DELETE',
      ),
    ).toBe(false)
    expect(wrapper.text()).toContain('پیام فعال بازار')

    wrapper.unmount()
  })

  it('shows a chrome retry when broadcast history fails to load', async () => {
    adminMessagesMocks.apiFetchMock.mockImplementation(async (path: string) => {
      if (path.startsWith('/api/admin-messages/broadcasts/history')) {
        return { ok: false, status: 500, json: async () => ({ detail: 'boom' }) }
      }
      if (path === '/api/admin-messages/market/current') {
        return responseOf(null)
      }
      if (path.startsWith('/api/admin-messages/market/history')) {
        return responseOf([])
      }
      return responseOf([])
    })

    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('دریافت تاریخچه پیام‌های چت ممکن نشد')
    expect(wrapper.text()).toContain('تلاش دوباره')

    adminMessagesMocks.apiFetchMock.mockImplementation(async (path: string) => {
      if (path.startsWith('/api/admin-messages/broadcasts/history')) {
        return responseOf([])
      }
      if (path === '/api/admin-messages/market/current') {
        return responseOf(null)
      }
      if (path.startsWith('/api/admin-messages/market/history')) {
        return responseOf([])
      }
      return responseOf([])
    })

    const retry = wrapper.findAll('button').find((button) => button.text().includes('تلاش دوباره'))
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('keeps successful chat history when a market source fails independently', async () => {
    adminMessagesMocks.apiFetchMock.mockImplementation(async (path: string) => {
      if (path === '/api/admin-messages/market/current') {
        throw new Error('market current failed')
      }
      if (path.startsWith('/api/admin-messages/market/history')) {
        return { ok: false, status: 422, json: async () => ({ detail: 'market history failed' }) }
      }
      if (path.startsWith('/api/admin-messages/broadcasts/history')) {
        return responseOf([
          {
            id: 2,
            content: 'پیام قبلی همگانی',
            target_groups: ['users', 'customers'],
            recipient_count: 4,
            published_at: '2026-05-29T09:00:00Z',
            created_at: '2026-05-29T09:00:00Z',
            created_by_id: 99,
            created_by_name: 'admin',
          },
        ])
      }
      return responseOf(null)
    })

    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    // Market failures are now surfaced (they used to be silent), while the chat
    // history that loaded successfully is preserved.
    expect(wrapper.get('[role="alert"]').text()).toContain('دریافت پیام فعلی بازار ممکن نشد')
    expect(wrapper.get('[role="alert"]').text()).not.toContain('دریافت تاریخچه پیام‌های چت ممکن نشد')

    await wrapper.get('[data-test="message-mode-chat"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('پیام قبلی همگانی')

    wrapper.unmount()
  })

  it('shows a loading state until the first dashboard response settles', async () => {
    let resolveCurrent: ((value: unknown) => void) | null = null
    adminMessagesMocks.apiFetchMock.mockImplementation((path: string) => {
      if (path === '/api/admin-messages/market/current') {
        return new Promise((resolve) => {
          resolveCurrent = resolve
        })
      }
      if (path.startsWith('/api/admin-messages/market/history')) {
        return Promise.resolve(responseOf([]))
      }
      if (path.startsWith('/api/admin-messages/broadcasts/history')) {
        return Promise.resolve(responseOf([]))
      }
      return Promise.resolve(responseOf(null))
    })

    const AdminMessagesView = (await import('./AdminMessagesView.vue')).default
    const wrapper = mount(AdminMessagesView)
    await flushPromises()

    expect(wrapper.find('.ui-loading-state').exists()).toBe(true)
    expect(wrapper.text()).toContain('در حال دریافت پیام‌های مدیریت')

    resolveCurrent!(responseOf(null))
    await flushPromises()

    expect(wrapper.find('.ui-loading-state').exists()).toBe(false)

    wrapper.unmount()
  })
})
