import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { MessageCircle } from 'lucide-vue-next'
import ProfileActions from './ProfileActions.vue'
import ProfileContactSection from './ProfileContactSection.vue'
import ProfileIdentityHeader from './ProfileIdentityHeader.vue'
import ProfilePresence from './ProfilePresence.vue'
import ProfileSummary from './ProfileSummary.vue'
import ProfileTradeHistoryPanel from './ProfileTradeHistoryPanel.vue'

describe('profile presentation primitives', () => {
  it('renders self, public, and admin identity headers with the same chrome', async () => {
    const selfHeader = mount(ProfileIdentityHeader, {
      props: {
        displayName: 'کاربر نمونه با نام خیلی طولانی برای شکست خط',
        avatarInitial: 'ک',
        editable: true,
        showPresence: true,
        presenceStatus: 'آنلاین',
        online: true,
      },
    })
    const publicHeader = mount(ProfileIdentityHeader, {
      props: {
        displayName: 'مهمان',
        avatarInitial: 'م',
        editable: false,
      },
    })
    const adminHeader = mount(ProfileIdentityHeader, {
      props: {
        displayName: 'حساب نمونه',
        avatarInitial: 'ح',
        backLabel: 'بازگشت به لیست کاربران',
      },
    })

    expect(selfHeader.get('[data-test="profile-avatar-trigger"]').attributes('aria-label')).toBe('افزودن آواتار')
    expect(selfHeader.get('[data-test="profile-presence"]').text()).toBe('آنلاین')
    expect(publicHeader.get('[data-test="profile-avatar-readonly"]').text()).toContain('م')
    expect(publicHeader.find('[data-test="profile-avatar-trigger"]').exists()).toBe(false)
    expect(adminHeader.get('.header-title').text()).toBe('حساب نمونه')
    expect(selfHeader.find('h1.profile-identity-title').exists()).toBe(true)
    expect(adminHeader.get('.profile-nav-back').attributes('aria-label')).toBe('بازگشت به لیست کاربران')

    const loadingHeader = mount(ProfileIdentityHeader, {
      props: {
        displayName: '',
        loading: true,
      },
    })
    expect(loadingHeader.get('h1.profile-identity-title').find('div').exists()).toBe(false)
    expect(loadingHeader.find('h1.profile-identity-title span.skeleton-box').exists()).toBe(true)

    const nestedAdminTitle = mount(ProfileIdentityHeader, {
      props: {
        displayName: 'حساب تو در تو',
        titleTag: 'p',
      },
    })
    expect(nestedAdminTitle.find('h1').exists()).toBe(false)
    expect(nestedAdminTitle.get('p.profile-identity-title').text()).toBe('حساب تو در تو')

    await selfHeader.get('[data-test="profile-avatar-trigger"]').trigger('click')
    expect(selfHeader.emitted('pick-avatar')).toHaveLength(1)
    await adminHeader.get('.profile-nav-back').trigger('click')
    expect(adminHeader.emitted('back')).toHaveLength(1)
  })

  it('keeps presence, summary, and actions permission-agnostic', async () => {
    const presence = mount(ProfilePresence, {
      props: { status: 'آخرین بازدید دیروز', online: false, own: true },
    })
    const summary = mount(ProfileSummary, {
      props: {
        stats: [{ key: 'member-since', label: 'عضویت', value: '۱۴۰۴/۰۱/۰۱' }],
        customerContext: {
          managementName: 'مشتری نمونه',
          ownerAccountName: 'مالک نمونه',
          showTier: false,
        },
      },
    })
    const actions = mount(ProfileActions, {
      props: {
        title: 'اقدام‌های عمومی',
        actions: [
          {
            key: 'message',
            label: 'ارسال پیام',
            tone: 'info',
            icon: MessageCircle,
          },
        ],
      },
    })

    expect(presence.classes()).toContain('profile-presence-status--own')
    expect(presence.attributes('style') || '').not.toContain('absolute')
    expect(summary.get('[aria-label="خلاصه وضعیت پروفایل"]').text()).toContain('عضویت')
    expect(summary.text()).toContain('پروفایل مشتری')
    expect(summary.text()).not.toContain('سطح')
    await actions.get('.profile-action-card').trigger('click')
    expect(actions.emitted('select')?.[0]?.[0]).toMatchObject({ key: 'message' })
  })

  it('renders the contact section with a raw phone value and a single address error', async () => {
    const contact = mount(ProfileContactSection, {
      props: {
        mobileNumber: '09120000000',
        address: 'تهران، خیابان نمونه',
        isOwnProfile: true,
      },
    })

    const phoneValue = contact.get('.info-row .value')
    expect(phoneValue.attributes('dir')).toBe('ltr')
    expect(phoneValue.text()).toBe('09120000000')
    expect(contact.get('.address-value').text()).toBe('تهران، خیابان نمونه')

    await contact.get('.address-edit-trigger').trigger('click')
    expect(contact.emitted('start-address-edit')).toHaveLength(1)

    await contact.setProps({
      addressEditing: true,
      addressError: 'آدرس باید حداقل ۵ کاراکتر داشته باشد.',
    })

    expect(contact.findAll('.ui-form-field__error')).toHaveLength(1)
    expect(contact.findAll('.address-error-text')).toHaveLength(0)
    expect(
      contact.findAll('[role="alert"]').filter((node) => node.text().includes('آدرس باید حداقل ۵ کاراکتر داشته باشد.')),
    ).toHaveLength(1)

    await contact.get('.address-edit-form').trigger('submit')
    expect(contact.emitted('save-address')).toHaveLength(1)

    const cancelButton = contact.findAll('button').find((node) => node.text() === 'انصراف')
    expect(cancelButton).toBeTruthy()
    await cancelButton!.trigger('click')
    expect(contact.emitted('cancel-address-edit')).toHaveLength(1)
  })

  it('renders trade history cards in Toman with Persian digits and ASCII trade numbers', () => {
    const panel = mount(ProfileTradeHistoryPanel, {
      props: {
        title: 'تاریخچه معاملات من',
        emptyText: 'هنوز هیچ معامله‌ای انجام نداده‌اید.',
        hasLoadedOnce: true,
        profileUserId: 50,
        perspectiveUserId: 50,
        shouldHideCustomerTradeRelationshipDetails: true,
        trades: [
          {
            id: 1,
            trade_number: 10001,
            created_at: '2026-05-20T09:00:00Z',
            quantity: 1200,
            commodity_name: 'سکه',
            price: 111000,
            trade_type: 'SELL',
            settlement_type: 'tomorrow',
            counterparty_name: 'خریدار بیرونی',
            offer_user_id: 50,
            offer_user_name: 'owner50',
            responder_user_id: 90,
            responder_user_name: 'partner90',
          },
        ],
      },
    })

    expect(panel.get('.trade-number').text()).toBe('#10001')
    expect(panel.get('.trade-price').text()).toBe('۱۱۱٬۰۰۰ تومان')
    expect(panel.get('.trade-price').text()).not.toContain('ریال')
    expect(panel.get('.trade-amount').text()).toBe('۱٬۲۰۰ عدد')
    expect(panel.get('.trade-settlement').text()).toBe('فردایی')
    expect(panel.get('.trade-settlement').classes()).toContain('trade-settlement--tomorrow')
    expect(panel.get('.trade-badge').text()).toBe('خرید')
    expect(panel.get('.trade-badge').classes()).toContain('buy')
    expect(panel.find('.profile-link-btn').exists()).toBe(false)
  })

  it('renders day_after_tomorrow trade settlement labels, chip variants, and filter chips', () => {
    const panel = mount(ProfileTradeHistoryPanel, {
      props: {
        title: 'تاریخچه معاملات من',
        emptyText: 'هنوز هیچ معامله‌ای انجام نداده‌اید.',
        hasLoadedOnce: true,
        profileUserId: 50,
        perspectiveUserId: 50,
        shouldHideCustomerTradeRelationshipDetails: true,
        settlementType: 'day_after_tomorrow',
        trades: [
          {
            id: 2,
            trade_number: 10002,
            created_at: '2026-05-20T09:00:00Z',
            quantity: 5,
            commodity_name: 'سکه',
            price: 222000,
            trade_type: 'BUY',
            settlement_type: 'day_after_tomorrow',
            counterparty_name: 'فروشنده بیرونی',
            offer_user_id: 50,
            offer_user_name: 'owner50',
            responder_user_id: 90,
            responder_user_name: 'partner90',
          },
        ],
      },
    })

    expect(panel.get('.trade-settlement').text()).toBe('پس‌فردایی')
    expect(panel.get('.trade-settlement').classes()).toContain('trade-settlement--day_after_tomorrow')
    expect(panel.findAll('.history-filter-chip__label').map((chip) => chip.text())).toContain('تسویه: پس‌فردایی')
  })
})
