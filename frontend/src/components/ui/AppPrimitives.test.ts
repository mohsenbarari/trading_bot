import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import { defineComponent, nextTick, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import {
  AppActionCard,
  AppActionOverflow,
  AppBottomSheet,
  AppButton,
  AppDangerZone,
  AppCheckbox,
  AppChip,
  AppDisclosure,
  AppEmptyState,
  AppErrorState,
  AppFilterChips,
  AppFormField,
  AppInput,
  AppInsetGroup,
  AppListItem,
  AppLoadingState,
  AppMasterDetail,
  AppMetricCard,
  AppNumberStepper,
  AppOfferCard,
  AppOfferCustomerContext,
  AppOfferEmptyState,
  AppOfferHistoryStamp,
  AppOfferLoadingSkeletonList,
  AppOfferPrice,
  AppOfferQuantityBadge,
  AppOfferSideBadge,
  AppOfferTradeErrorToast,
  AppPage,
  AppBackButton,
  AppPageHeader,
  AppResponsiveDialog,
  AppSearchField,
  AppSettlementBadge,
  AppSectionCard,
  AppSelect,
  AppStatusBadge,
  AppTabs,
  AppTextarea,
  AppConfirmDialog,
  AppToast,
  AppToolbar,
  AppTradeActionButton,
  AppWorkspace,
} from './index'

const protectedEmptyStateConsumerSources = [
  'src/views/MarketView.vue',
  'src/components/CreateChannelView.vue',
].map((sourcePath) => readFileSync(resolve(process.cwd(), sourcePath), 'utf8'))
const stage7EmptyStateConsumerSources = [
  'src/views/NotificationsView.vue',
  'src/views/CustomerWorkspaceView.vue',
  'src/views/SettingsView.vue',
  'src/views/OperationsView.vue',
  'src/views/AccountantWorkspaceView.vue',
  'src/components/profile/ProfileTradeHistoryPanel.vue',
  'src/components/CommodityManager.vue',
  'src/components/UserManager.vue',
  'src/components/CreateInvitationView.vue',
].map((sourcePath) => readFileSync(resolve(process.cwd(), sourcePath), 'utf8'))

function emptyStateTags(source: string) {
  return [...source.matchAll(/<AppEmptyState\b[^>]*>/g)].map((match) => match[0])
}

describe('ui primitives', () => {
  it('renders buttons, action cards, metrics, badges, chips, and sections with stable contracts', async () => {
    const button = mount(AppButton, {
      props: { variant: 'secondary' },
      slots: {
        icon: '<span class="button-icon">i</span>',
        default: 'ذخیره',
      },
    })
    expect(button.classes()).toContain('ui-button--secondary')
    expect(button.find('.button-icon').exists()).toBe(true)

    const action = mount(AppActionCard, {
      props: {
        title: 'مدیریت مشتریان',
        description: 'مشاهده و ویرایش روابط',
        badge: 'جدید',
        tone: 'primary',
      },
      slots: {
        icon: '<span>●</span>',
      },
    })
    await action.trigger('click')
    expect(action.emitted('select')).toHaveLength(1)
    expect(action.classes()).toContain('ui-action-card--primary')
    expect(action.text()).toContain('جدید')

    const metric = mount(AppMetricCard, {
      props: { label: 'تعداد', value: '۱۲', hint: 'فعال', tone: 'success' },
    })
    expect(metric.classes()).toContain('ui-metric-card--success')
    expect(metric.text()).toContain('۱۲')

    const badge = mount(AppStatusBadge, {
      props: { tone: 'warning' },
      slots: { default: 'در انتظار' },
    })
    expect(badge.classes()).toContain('ui-status-badge--warning')

    const chip = mount(AppChip, {
      props: { tone: 'primary' },
      slots: { default: 'امامی' },
    })
    expect(chip.classes()).toContain('ui-chip--primary')
    expect(chip.text()).toBe('امامی')

    const section = mount(AppSectionCard, {
      props: { title: 'تنظیمات', description: 'بخش‌های قابل ویرایش' },
      slots: { actions: '<button>عملیات</button>', default: '<p>محتوا</p>' },
    })
    expect(section.find('.ui-section-card__actions').exists()).toBe(true)
    expect(section.text()).toContain('محتوا')

    const offerCard = mount(AppOfferCard, {
      props: {
        hasTimer: true,
        timerCritical: true,
        timerStyle: { '--t-pct': '42', '--t-ratio': '0.42' },
      },
      slots: { default: '<div class="offer-card-inner">لفظ بازار</div>' },
    })
    expect(offerCard.attributes('data-test')).toBe('offer-card')
    expect(offerCard.attributes('data-decision-focus')).toBe('false')
    expect(offerCard.classes()).toEqual(expect.arrayContaining(['offer-card-wrap', 'has-timer', 'timer-critical']))
    expect(offerCard.classes()).not.toContain('is-traded')
    expect(offerCard.classes()).not.toContain('is-decision-focus')
    expect(offerCard.attributes('style')).toContain('--t-pct: 42')
    expect(offerCard.attributes('data-lifecycle-state')).toBe('critical')
    expect(offerCard.find('[data-test="offer-deadline-perimeter"]').exists()).toBe(false)
    expect(offerCard.text()).toContain('لفظ بازار')

    const completedOfferCard = mount(AppOfferCard, {
      props: { history: true, traded: true, partiallyTraded: false },
      slots: { default: '<div>معامله کامل</div>' },
    })
    expect(completedOfferCard.classes()).toEqual(expect.arrayContaining(['is-traded', 'is-fully-traded']))
    expect(completedOfferCard.attributes('data-lifecycle-state')).toBe('fully-traded')

    const focusedOfferCard = mount(AppOfferCard, {
      props: { decisionFocus: true },
      slots: { default: '<div>انتخاب‌شده</div>' },
    })
    expect(focusedOfferCard.attributes('data-decision-focus')).toBe('true')
    expect(focusedOfferCard.classes()).toContain('is-decision-focus')

    const tradeButton = mount(AppTradeActionButton, {
      props: { side: 'buy', pending: true, busy: true },
      slots: { default: 'تایید 5 عدد؟' },
    })
    expect(tradeButton.attributes('data-test')).toBe('trade-action-button')
    expect(tradeButton.attributes('data-state')).toBe('pending')
    expect(tradeButton.classes()).toEqual(expect.arrayContaining(['trade-btn', 'pending', 'busy']))
    expect(tradeButton.attributes('disabled')).toBeDefined()

    const sideBadge = mount(AppOfferSideBadge, { props: { side: 'sell' } })
    expect(sideBadge.classes()).toEqual(expect.arrayContaining(['role-badge', 'sell']))
    expect(sideBadge.text()).toBe('فروش')

    const cashSettlement = mount(AppSettlementBadge, { props: { settlementType: 'cash' } })
    expect(cashSettlement.classes()).toContain('ui-settlement-badge--cash')
    expect(cashSettlement.text()).toContain('نقد حاضر ☀️')

    const tomorrowSettlement = mount(AppSettlementBadge, {
      props: { settlementType: 'tomorrow', context: 'trade' },
    })
    expect(tomorrowSettlement.classes()).toContain('ui-settlement-badge--tomorrow')
    expect(tomorrowSettlement.text()).toContain('فردایی')

    const dayAfterTomorrowSettlement = mount(AppSettlementBadge, {
      props: { settlementType: 'day_after_tomorrow' },
    })
    expect(dayAfterTomorrowSettlement.classes()).toContain('ui-settlement-badge--day_after_tomorrow')
    expect(dayAfterTomorrowSettlement.text()).toContain('پس‌فردا ⚠️')

    const dayAfterTomorrowTradeSettlement = mount(AppSettlementBadge, {
      props: { settlementType: 'day_after_tomorrow', context: 'trade' },
    })
    expect(dayAfterTomorrowTradeSettlement.classes()).toContain('ui-settlement-badge--day_after_tomorrow')
    expect(dayAfterTomorrowTradeSettlement.text()).toContain('پس‌فردایی')

    const quantityBadge = mount(AppOfferQuantityBadge, { slots: { default: '12 عدد' } })
    expect(quantityBadge.classes()).toContain('quantity-badge')
    expect(quantityBadge.attributes('data-test')).toBe('offer-quantity')
    expect(quantityBadge.text()).toBe('12 عدد')

    const historyStamp = mount(AppOfferHistoryStamp, {
      props: { label: 'معامله‌شده 20 عدد', traded: true },
    })
    expect(historyStamp.attributes('data-test')).toBe('history-stamp')
    expect(historyStamp.classes()).toEqual(expect.arrayContaining(['history-ribbon', 'traded-ribbon']))
    expect(historyStamp.text()).toBe('معامله‌شده 20 عدد')
    expect(historyStamp.find('.history-ribbon__icon').exists()).toBe(true)
    expect(historyStamp.find('.history-ribbon__icon').attributes('aria-hidden')).toBe('true')

    const offerPrice = mount(AppOfferPrice, { props: { value: 50000 } })
    expect(offerPrice.attributes('data-test')).toBe('offer-price')
    expect(offerPrice.classes()).toContain('price')
    expect(offerPrice.text()).toBe('50,000')

    const emptyPrice = mount(AppOfferPrice, { props: { value: 0 } })
    expect(emptyPrice.text()).toBe('---')

    const customerContext = mount(AppOfferCustomerContext, {
      props: { managementName: 'مشتری تست', tierLabel: 'سطح 1' },
    })
    expect(customerContext.attributes('data-test')).toBe('customer-context-row')
    expect(customerContext.classes()).toContain('customer-context-row')
    expect(customerContext.get('[data-test="customer-context-tier"]').classes()).toContain('customer-context-tier')
    expect(customerContext.text()).toContain('مشتری تست')
    expect(customerContext.text()).toContain('سطح 1')

    const loadingSkeleton = mount(AppOfferLoadingSkeletonList, { props: { count: 3 } })
    expect(loadingSkeleton.attributes('data-test')).toBe('offers-loading-skeleton')
    expect(loadingSkeleton.classes()).toContain('offers-list')
    expect(loadingSkeleton.findAll('.skeleton-card')).toHaveLength(3)

    const offerEmpty = mount(AppOfferEmptyState)
    expect(offerEmpty.attributes('data-test')).toBe('offers-empty-state')
    expect(offerEmpty.classes()).toContain('empty-state')
    expect(offerEmpty.text()).toContain('هیچ لفظ فعالی یافت نشد.')

    const tradeErrorToast = mount(AppOfferTradeErrorToast, { props: { message: 'خطا در انجام معامله' } })
    expect(tradeErrorToast.attributes('data-test')).toBe('offer-trade-error-toast')
    expect(tradeErrorToast.text()).toBe('خطا در انجام معامله')
  })

  it('supports keyboard-friendly tabs and emits model updates', async () => {
    const wrapper = mount(AppTabs, {
      props: {
        modelValue: 'all',
        label: 'فیلترها',
        options: [
          { key: 'all', label: 'همه' },
          { key: 'active', label: 'فعال' },
          { key: 'pending', label: 'دعوت‌ها' },
        ],
      },
      attachTo: document.body,
    })

    expect(wrapper.attributes('role')).toBe('tablist')
    expect(wrapper.findAll('[role="tab"]')).toHaveLength(3)
    await wrapper.findAll('[role="tab"]')[1]!.trigger('click')
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['active'])

    const tabButtons = wrapper.findAll<HTMLButtonElement>('[role="tab"]')
    const defaultTabScrollIntoViewSpy = vi.fn()
    Object.defineProperty(tabButtons[1]!.element, 'scrollIntoView', {
      configurable: true,
      value: defaultTabScrollIntoViewSpy,
    })
    tabButtons[0]!.element.focus()
    await tabButtons[0]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.[1]).toEqual(['active'])
    expect(document.activeElement).toBe(tabButtons[1]!.element)
    expect(defaultTabScrollIntoViewSpy).not.toHaveBeenCalled()
    await tabButtons[1]!.trigger('keydown', { key: 'Home' })
    await nextTick()
    expect(document.activeElement).toBe(tabButtons[0]!.element)
    delete (tabButtons[1]!.element as Partial<HTMLButtonElement>).scrollIntoView
    wrapper.unmount()
  })

  it('reveals keyboard-selected tabs only when explicitly opted in', async () => {
    const wrapper = mount(AppTabs, {
      props: {
        modelValue: 'all',
        label: 'بخش‌های پرونده',
        revealSelectionOnKeyboard: true,
        options: [
          { key: 'all', label: 'همه' },
          { key: 'active', label: 'فعال' },
        ],
      },
      attachTo: document.body,
    })
    const tabButtons = wrapper.findAll<HTMLButtonElement>('[role="tab"]')
    const nextTab = tabButtons[1]!.element
    const nativeFocus = nextTab.focus.bind(nextTab)
    const focusSpy = vi.fn((options?: FocusOptions) => nativeFocus(options))
    const scrollIntoViewSpy = vi.fn()
    Object.defineProperty(nextTab, 'focus', { configurable: true, value: focusSpy })
    Object.defineProperty(nextTab, 'scrollIntoView', {
      configurable: true,
      value: scrollIntoViewSpy,
    })

    tabButtons[0]!.element.focus()
    await tabButtons[0]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()

    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true })
    expect(scrollIntoViewSpy).toHaveBeenCalledWith({ block: 'nearest', inline: 'nearest' })

    delete (nextTab as Partial<HTMLButtonElement>).focus
    delete (nextTab as Partial<HTMLButtonElement>).scrollIntoView
    wrapper.unmount()
  })

  it('connects form fields to inputs and exposes validation state', async () => {
    const field = mount(AppFormField, {
      props: {
        label: 'نام مشتری',
        hint: 'نام فارسی مشتری را وارد کنید.',
      },
      slots: {
        default: `<template #default="{ id, describedby, invalid }">
          <input class="field-input" :id="id" :aria-describedby="describedby" :aria-invalid="invalid" />
        </template>`,
      },
    })
    const input = field.get('.field-input')
    expect(input.attributes('id')).toBeTruthy()
    expect(input.attributes('aria-describedby')).toBeTruthy()
    expect(field.text()).toContain('نام فارسی مشتری')

    const appInput = mount(AppInput, { props: { modelValue: 'علی' } })
    await appInput.get('input').setValue('محمد')
    expect(appInput.emitted('update:modelValue')?.[0]).toEqual(['محمد'])

    const numericInput = mount(defineComponent({
      components: { AppInput },
      setup() {
        const amount = ref<number | string>(0)
        return { amount }
      },
      template: '<AppInput v-model.number="amount" type="number" />',
    }))
    await numericInput.get('input').setValue('42')
    expect((numericInput.vm as unknown as { amount: number | string }).amount).toBe(42)
    await numericInput.get('input').setValue('')
    expect((numericInput.vm as unknown as { amount: number | string }).amount).toBe('')

    const booleanCheckbox = mount(defineComponent({
      components: { AppCheckbox },
      setup() {
        const enabled = ref(false)
        return { enabled }
      },
      template: '<AppCheckbox v-model="enabled" />',
    }))
    expect(booleanCheckbox.get('input').classes()).toContain('ui-checkbox')
    await booleanCheckbox.get('input').setValue(true)
    expect((booleanCheckbox.vm as unknown as { enabled: boolean }).enabled).toBe(true)

    const arrayCheckbox = mount(defineComponent({
      components: { AppCheckbox },
      setup() {
        const selected = ref<string[]>(['users'])
        return { selected }
      },
      template: '<AppCheckbox v-model="selected" value="customers" />',
    }))
    await arrayCheckbox.get('input').setValue(true)
    expect((arrayCheckbox.vm as unknown as { selected: string[] }).selected).toEqual(['users', 'customers'])
    await arrayCheckbox.get('input').setValue(false)
    expect((arrayCheckbox.vm as unknown as { selected: string[] }).selected).toEqual(['users'])

    const controlledCheckbox = mount(AppCheckbox, { props: { checked: true } })
    expect((controlledCheckbox.get('input').element as HTMLInputElement).checked).toBe(true)

    const select = mount(AppSelect, {
      props: {
        modelValue: 'tier1',
        options: [
          { value: 'tier1', label: 'سطح ۱' },
          { value: 'tier2', label: 'سطح ۲' },
        ],
      },
    })
    await select.get('select').setValue('tier2')
    expect(select.emitted('update:modelValue')?.[0]).toEqual(['tier2'])

    const textarea = mount(AppTextarea, { props: { modelValue: 'توضیح' } })
    await textarea.get('textarea').setValue('شرح وظیفه')
    expect(textarea.emitted('update:modelValue')?.[0]).toEqual(['شرح وظیفه'])
    const focusSpy = vi.spyOn(HTMLTextAreaElement.prototype, 'focus').mockImplementation(() => undefined)
    const originalScrollIntoView = HTMLTextAreaElement.prototype.scrollIntoView
    const scrollSpy = vi.fn()
    Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollIntoView', {
      configurable: true,
      value: scrollSpy,
    })
    ;(textarea.vm as unknown as { focus: () => void; scrollIntoView: () => void }).focus()
    ;(textarea.vm as unknown as { focus: () => void; scrollIntoView: () => void }).scrollIntoView()
    expect(focusSpy).toHaveBeenCalled()
    expect(scrollSpy).toHaveBeenCalled()
    focusSpy.mockRestore()
    if (originalScrollIntoView) {
      Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollIntoView', {
        configurable: true,
        value: originalScrollIntoView,
      })
    } else {
      delete (HTMLTextAreaElement.prototype as Partial<HTMLTextAreaElement>).scrollIntoView
    }
  })

  it('renders shared empty, loading, error, and danger states', () => {
    const empty = mount(AppEmptyState, {
      props: { title: 'موردی وجود ندارد', message: 'بعد از ایجاد، اینجا نمایش داده می‌شود.' },
      slots: { actions: '<button>افزودن</button>' },
    })
    expect(empty.attributes('role')).toBeUndefined()
    expect(empty.text()).toContain('افزودن')

    const announcedEmpty = mount(AppEmptyState, {
      props: { title: 'نتیجه‌ای پیدا نشد', role: 'status' },
    })
    expect(announcedEmpty.attributes('role')).toBe('status')

    const loading = mount(AppLoadingState, { props: { label: 'در حال دریافت مشتریان' } })
    expect(loading.attributes('role')).toBe('status')

    const error = mount(AppErrorState, {
      props: { title: 'خطا', message: 'دوباره تلاش کنید.' },
    })
    expect(error.attributes('role')).toBe('alert')

    const danger = mount(AppDangerZone, {
      props: { title: 'اقدامات حساس', description: 'این عملیات نیاز به تأیید دارد.' },
      slots: { default: '<button>قطع رابطه</button>' },
    })
    expect(danger.text()).toContain('قطع رابطه')
  })

  it('keeps protected empty-state consumers inert while Stage 7 consumers opt in explicitly', () => {
    for (const source of protectedEmptyStateConsumerSources) {
      const tags = emptyStateTags(source)
      expect(tags.length).toBeGreaterThan(0)
      for (const tag of tags) {
        expect(tag).not.toMatch(/\srole=/)
      }
    }

    for (const source of stage7EmptyStateConsumerSources) {
      const tags = emptyStateTags(source)
      expect(tags.length).toBeGreaterThan(0)
      for (const tag of tags) {
        expect(tag).toMatch(/\srole="(?:status|alert)"/)
      }
    }
  })

  it('renders list items and confirm dialogs with action events', async () => {
    const item = mount(AppListItem, {
      props: {
        title: 'حسن رضایی',
        description: 'مشتری سطح ۲',
        meta: 'فعال',
        interactive: true,
      },
      slots: {
        leading: '<span>ح</span>',
      },
    })
    expect(item.element.tagName).toBe('BUTTON')
    expect(item.text()).toContain('فعال')
    await item.trigger('click')
    expect(item.emitted('select')).toHaveLength(1)

    const trigger = document.createElement('button')
    trigger.textContent = 'open'
    document.body.appendChild(trigger)
    trigger.focus()

    const dialog = mount(AppConfirmDialog, {
      props: {
        open: true,
        title: 'قطع رابطه',
        message: 'این عملیات نیاز به تأیید دارد.',
        confirmLabel: 'قطع رابطه',
        tone: 'danger',
      },
      attachTo: document.body,
    })
    await nextTick()
    const portalDialog = document.body.querySelector<HTMLElement>('[role="dialog"]')
    const portalBackdrop = document.body.querySelector<HTMLElement>('.ui-dialog-backdrop')
    expect(portalDialog).not.toBeNull()
    expect(portalBackdrop).not.toBeNull()
    // Vue Test Utils stubs `<Transition>` with a `<transition-stub>` wrapper; the
    // teleport host is still the document body.
    const portalHost = portalBackdrop?.parentElement
    const portalContainer = portalHost?.tagName === 'TRANSITION-STUB' ? portalHost.parentElement : portalHost
    expect(portalContainer).toBe(document.body)
    expect(document.activeElement).toBe(portalDialog?.querySelector('button'))
    expect(document.body.classList.contains('ui-overlay-open')).toBe(true)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(dialog.emitted('cancel')).toHaveLength(1)
    const portalButtons = portalDialog?.querySelectorAll('button') || []
    ;(portalButtons[0] as HTMLButtonElement).click()
    ;(portalButtons[1] as HTMLButtonElement).click()
    expect(dialog.emitted('cancel')).toHaveLength(2)
    expect(dialog.emitted('confirm')).toHaveLength(1)

    await dialog.setProps({ busy: true, error: 'ارتباط با سرور برقرار نشد.' })
    expect(portalDialog?.querySelector('[role="alert"]')?.textContent).toBe('ارتباط با سرور برقرار نشد.')
    expect((portalButtons[0] as HTMLButtonElement).disabled).toBe(true)
    expect((portalButtons[1] as HTMLButtonElement).disabled).toBe(true)
    expect(portalButtons[1]?.getAttribute('aria-busy')).toBe('true')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    ;(portalButtons[1] as HTMLButtonElement).click()
    expect(dialog.emitted('cancel')).toHaveLength(2)
    expect(dialog.emitted('confirm')).toHaveLength(1)

    await dialog.setProps({ busy: false, confirmDisabled: true })
    expect((portalButtons[0] as HTMLButtonElement).disabled).toBe(false)
    expect((portalButtons[1] as HTMLButtonElement).disabled).toBe(true)
    dialog.unmount()
    await nextTick()
    expect(document.body.classList.contains('ui-overlay-open')).toBe(false)
    trigger.remove()
  })

  it('applies an official backdrop class without leaking attributes onto the teleport fragment', async () => {
    const dialog = mount(AppConfirmDialog, {
      props: {
        open: true,
        title: 'تأیید',
        message: 'ادامه داده شود؟',
        backdropClass: 'ui-v2-workspace-confirm-backdrop',
      },
      attachTo: document.body,
    })
    await nextTick()
    const portalBackdrop = document.body.querySelector<HTMLElement>('.ui-dialog-backdrop')
    expect(portalBackdrop?.classList.contains('ui-v2-workspace-confirm-backdrop')).toBe(true)
    expect(dialog.attributes('class')).toBeUndefined()
    dialog.unmount()
  })

  it('renders page, workspace, master-detail, toolbar, and page header primitives', () => {
    const page = mount(AppPage, {
      props: { narrow: true },
      slots: { default: '<section>محتوای صفحه</section>' },
    })
    expect(page.classes()).toContain('ui-page--narrow')
    expect(page.text()).toContain('محتوای صفحه')

    const workspace = mount(AppWorkspace, {
      slots: { default: '<section>فضای کاری</section>' },
    })
    expect(workspace.classes()).toContain('ui-workspace')

    const header = mount(AppPageHeader, {
      props: {
        eyebrow: 'عملیات',
        title: 'مشتریان',
        description: 'مدیریت روابط مشتریان',
      },
      slots: {
        back: '<button class="test-back">بازگشت</button>',
        actions: '<button>افزودن</button>',
      },
    })
    expect(header.text()).toContain('مدیریت روابط مشتریان')
    expect(header.classes()).toContain('ui-page-header--has-back')
    expect(header.find('.ui-page-header__back').exists()).toBe(true)
    expect(header.find('.ui-page-header__actions').exists()).toBe(true)

    const backButton = mount(AppBackButton, {
      props: { label: 'بازگشت به حساب', text: 'حساب' },
    })
    expect(backButton.classes()).toContain('ui-back-button')
    expect(backButton.attributes('aria-label')).toBe('بازگشت به حساب')
    expect(backButton.text()).toContain('حساب')

    const masterDetail = mount(AppMasterDetail, {
      slots: {
        master: '<p>لیست</p>',
        detail: '<p>جزئیات</p>',
      },
    })
    expect(masterDetail.text()).toContain('جزئیات')

    const toolbar = mount(AppToolbar, {
      slots: {
        leading: '<span>فیلتر</span>',
        default: '<input aria-label="جستجو" />',
        actions: '<button>اعمال</button>',
      },
    })
    expect(toolbar.find('.ui-toolbar__actions').exists()).toBe(true)
  })

  it('renders disclosures with accessible toggle and controlled panels', async () => {
    const disclosure = mount(AppDisclosure, {
      props: {
        title: 'لیست همکاران',
        description: 'اعضای قابل مشاهده پروژه',
        open: false,
        titleId: 'project-users-title',
        panelId: 'project-users-panel',
        toggleClass: 'custom-toggle',
        panelClass: 'custom-panel',
      },
      slots: {
        leading: '<span>icon</span>',
        meta: '<span>meta</span>',
        default: '<p>محتوا</p>',
      },
    })

    const toggle = disclosure.get('.ui-disclosure__toggle')
    expect(toggle.classes()).toContain('custom-toggle')
    expect(disclosure.attributes('aria-labelledby')).toBe('project-users-title')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(toggle.attributes('aria-controls')).toBe('project-users-panel')
    expect(disclosure.find('#project-users-panel').exists()).toBe(false)

    await toggle.trigger('click')
    expect(disclosure.emitted('toggle')).toHaveLength(1)

    await disclosure.setProps({ open: true })
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(disclosure.get('#project-users-panel').classes()).toContain('custom-panel')
    expect(disclosure.get('#project-users-panel').text()).toContain('محتوا')
  })

  it('supports search fields, filter chips, and number steppers', async () => {
    const search = mount(AppSearchField, {
      props: { modelValue: '', placeholder: 'جستجوی مشتری' },
    })
    await search.get('input').setValue('علی')
    expect(search.emitted('update:modelValue')?.[0]).toEqual(['علی'])

    const chips = mount(AppFilterChips, {
      props: {
        modelValue: 'all',
        label: 'فیلتر مشتریان',
        idPrefix: 'customer-filter',
        focusSelectionOnKeyboard: true,
        options: [
          { key: 'all', label: 'همه' },
          { key: 'active', label: 'فعال' },
        ],
      },
      attachTo: document.body,
    })
    await chips.findAll('[role="tab"]')[1]!.trigger('click')
    expect(chips.emitted('update:modelValue')?.[0]).toEqual(['active'])
    expect(chips.findAll('[role="tab"]')[0]!.attributes('id')).toBe('customer-filter-all-tab')
    expect(chips.findAll('[role="tab"]')[0]!.attributes('aria-controls')).toBe(
      'customer-filter-all-panel',
    )

    const chipTabs = chips.findAll<HTMLButtonElement>('[role="tab"]')
    const optInChip = chipTabs[1]!.element
    const nativeFocus = optInChip.focus.bind(optInChip)
    const focusSpy = vi.fn((options?: FocusOptions) => nativeFocus(options))
    const scrollIntoViewSpy = vi.fn()
    Object.defineProperty(optInChip, 'focus', { configurable: true, value: focusSpy })
    Object.defineProperty(optInChip, 'scrollIntoView', {
      configurable: true,
      value: scrollIntoViewSpy,
    })
    chipTabs[0]!.element.focus()
    await chipTabs[0]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()
    expect(chips.emitted('update:modelValue')?.at(-1)).toEqual(['active'])
    expect(document.activeElement).toBe(chipTabs[1]!.element)
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true })
    expect(scrollIntoViewSpy).toHaveBeenCalledWith({ block: 'nearest', inline: 'nearest' })
    await chipTabs[1]!.trigger('keydown', { key: 'Home' })
    await nextTick()
    expect(document.activeElement).toBe(chipTabs[0]!.element)
    delete (optInChip as Partial<HTMLButtonElement>).focus
    delete (optInChip as Partial<HTMLButtonElement>).scrollIntoView
    chips.unmount()

    const stepper = mount(AppNumberStepper, {
      props: { modelValue: 0.5, min: 0, max: 2, step: 0.1, label: 'درصد کمیسیون' },
    })
    await stepper.findAll('button')[1]!.trigger('click')
    expect(stepper.emitted('update:modelValue')?.[0]).toEqual([0.6])
    await stepper.get('input').setValue('1.23')
    expect(stepper.emitted('update:modelValue')?.[1]).toEqual([1.23])
  })

  it('keeps legacy filter-chip focus behavior unless focus-follow-selection is opted in', async () => {
    const chips = mount(AppFilterChips, {
      props: {
        modelValue: 'all',
        label: 'فیلتر بازار',
        options: [
          { key: 'all', label: 'همه' },
          { key: 'active', label: 'فعال' },
        ],
      },
      attachTo: document.body,
    })
    const tabs = chips.findAll<HTMLButtonElement>('[role="tab"]')
    const defaultChipScrollIntoViewSpy = vi.fn()
    Object.defineProperty(tabs[1]!.element, 'scrollIntoView', {
      configurable: true,
      value: defaultChipScrollIntoViewSpy,
    })
    tabs[0]!.element.focus()
    await tabs[0]!.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()

    expect(chips.emitted('update:modelValue')?.at(-1)).toEqual(['active'])
    expect(document.activeElement).toBe(tabs[0]!.element)
    expect(defaultChipScrollIntoViewSpy).not.toHaveBeenCalled()
    delete (tabs[1]!.element as Partial<HTMLButtonElement>).scrollIntoView
    chips.unmount()
  })

  it('renders toast, bottom sheet, and responsive dialog primitives', async () => {
    const toast = mount(AppToast, {
      props: { title: 'ذخیره شد', message: 'تغییرات با موفقیت ذخیره شد.', tone: 'success' },
    })
    expect(toast.attributes('role')).toBe('status')
    expect(toast.attributes('aria-live')).toBe('polite')
    expect(toast.classes()).toContain('ui-toast--success')

    const alertToast = mount(AppToast, {
      props: { title: 'خطا', role: 'alert', tone: 'danger' },
      slots: {
        icon: '<span class="toast-icon">!</span>',
        default: '<p>پیام با slot</p>',
      },
    })
    expect(alertToast.attributes('role')).toBe('alert')
    expect(alertToast.attributes('aria-live')).toBe('assertive')
    expect(alertToast.find('.ui-toast__icon .toast-icon').exists()).toBe(true)
    expect(alertToast.text()).toContain('پیام با slot')

    const sheetTrigger = document.createElement('button')
    sheetTrigger.textContent = 'open-sheet'
    document.body.appendChild(sheetTrigger)
    sheetTrigger.focus()

    const sheet = mount(AppBottomSheet, {
      props: { open: true, title: 'فیلترها' },
      slots: { default: '<p>گزینه‌ها</p>', actions: '<button>اعمال</button>' },
      attachTo: document.body,
    })
    await nextTick()
    const sheetDialog = document.body.querySelector('.ui-bottom-sheet') as HTMLElement | null
    expect(sheetDialog).toBeTruthy()
    expect(sheetDialog?.getAttribute('aria-labelledby')).toBeTruthy()
    expect(document.activeElement).toBe(sheet.findComponent(AppButton).element)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(sheet.emitted('close')).toHaveLength(1)
    await sheet.findComponent(AppButton).trigger('click')
    expect(sheet.emitted('close')).toHaveLength(2)
    sheet.unmount()
    await nextTick()
    expect(document.activeElement).toBe(sheetTrigger)
    sheetTrigger.remove()

    const dialogTrigger = document.createElement('button')
    dialogTrigger.textContent = 'open-dialog'
    document.body.appendChild(dialogTrigger)
    dialogTrigger.focus()

    const dialog = mount(AppResponsiveDialog, {
      props: {
        open: true,
        title: 'جزئیات',
        backdropClass: 'legacy-backdrop',
        panelClass: 'legacy-panel',
        bodyClass: 'legacy-body',
        actionsClass: 'legacy-actions',
      },
      slots: {
        default: '<input aria-label="نام" />',
        actions: '<button>ذخیره</button>',
      },
      attachTo: document.body,
    })
    await nextTick()
    const dialogElement = document.body.querySelector('.ui-responsive-dialog') as HTMLElement | null
    const dialogInput = document.body.querySelector('.ui-responsive-dialog input') as HTMLInputElement | null
    const dialogButtons = Array.from(document.body.querySelectorAll('.ui-responsive-dialog button')) as HTMLButtonElement[]
    expect(document.body.querySelector('.ui-responsive-dialog-backdrop')?.classList.contains('legacy-backdrop')).toBe(true)
    expect(dialogElement).toBeTruthy()
    expect(dialogElement?.classList.contains('legacy-panel')).toBe(true)
    expect(document.body.querySelector('.ui-responsive-dialog__body')?.classList.contains('legacy-body')).toBe(true)
    expect(document.body.querySelector('.ui-responsive-dialog__actions')?.classList.contains('legacy-actions')).toBe(true)
    expect(dialogInput).toBeTruthy()
    expect(dialogButtons).toHaveLength(2)
    expect(document.activeElement).toBe(dialog.findComponent(AppButton).element)
    await dialog.findComponent(AppButton).trigger('keydown', { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(dialogButtons[1]!)
    dialogButtons[1]!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(dialog.findComponent(AppButton).element)
    dialog.unmount()
    await nextTick()
    expect(document.activeElement).toBe(dialogTrigger)
    dialogTrigger.remove()

    const guardedDialog = mount(AppResponsiveDialog, {
      props: {
        open: true,
        title: 'انتخاب تاریخ',
        showClose: false,
        closeOnBackdrop: false,
        closeOnEscape: false,
      },
      slots: {
        default: '<button>ادامه</button>',
      },
      attachTo: document.body,
    })
    await nextTick()
    expect(document.body.querySelectorAll('.ui-responsive-dialog button')).toHaveLength(1)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(guardedDialog.emitted('close')).toBeUndefined()
    const guardedBackdrop = document.body.querySelector('.ui-responsive-dialog-backdrop') as HTMLElement | null
    expect(guardedBackdrop).toBeTruthy()
    guardedBackdrop!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(guardedDialog.emitted('close')).toBeUndefined()
    guardedDialog.unmount()
    await nextTick()
  })

  it('keeps grouped list rows, wrapped button labels, and a 16px page gutter', () => {
    const css = readFileSync(resolve(process.cwd(), 'src/assets/main.css'), 'utf8')
    expect(css).toMatch(/--ds-page-padding:\s*16px/)
    expect(css).toMatch(/--ds-inset-group-radius:\s*12px/)
    expect(css).not.toMatch(/--ds-page-padding:\s*14px/)
    expect(css).toMatch(/\.ui-button\s*\{[\s\S]*?white-space:\s*normal/)
    expect(css).toMatch(/\.ui-list-item\s*\{[\s\S]*?min-height:\s*var\(--ds-native-row-min-height/)
    expect(css).toMatch(/\.ui-tabs__tab,\s*\n\s*\.ui-filter-chip\s*\{[\s\S]*?min-width:\s*var\(--ds-touch-target, 48px\)/)
    expect(css).toMatch(/\.app-route-scroll--market-frozen \.ui-tabs__tab,[\s\S]*?min-width:\s*0/)
    expect(css).toMatch(
      /\.ui-disclosure__leading\s*\{[\s\S]*?width:\s*var\(--ds-native-row-min-height\)/,
    )
    expect(css).not.toMatch(/\.ui-list-item--interactive:hover\s*\{[\s\S]*?transform:\s*translateY/)
    expect(css).not.toMatch(/\.ui-list-item--interactive:hover\s*\{\s*background:/)

    const longLabel = 'کپی لینک تلگرام و بررسی دعوت باز مشتری'
    const button = mount(AppButton, {
      props: { block: true },
      slots: { default: longLabel },
    })
    expect(button.classes()).toContain('ui-button--block')
    expect(button.get('.ui-button__label').text()).toBe(longLabel)
    expect(css).toMatch(/\.ui-button__label\s*\{[\s\S]*?overflow-wrap:\s*anywhere/)
    button.unmount()

    const grouped = mount(AppListItem, {
      props: { title: 'حسن رضایی', interactive: true },
    })
    expect(grouped.classes()).toContain('ui-list-item--grouped')
    expect(grouped.classes()).not.toContain('ui-list-item--card')
    grouped.unmount()

    const card = mount(AppListItem, {
      props: { title: 'کارت جدا', variant: 'card' },
    })
    expect(card.classes()).toContain('ui-list-item--card')
    card.unmount()
  })

  it('keeps inset groups off the page edge and overflow actions inside a menu', async () => {
    const page = mount({
      components: { AppInsetGroup, AppListItem },
      template: `
        <main class="ui-page" style="width: 390px">
          <AppInsetGroup title="پروفایل">
            <AppListItem title="پروفایل من" />
            <AppListItem title="نشست‌های فعال" />
          </AppInsetGroup>
        </main>
      `,
    })
    const group = page.get('.ui-inset-group')
    expect(group.findAll('.ui-list-item')).toHaveLength(2)
    expect(page.get('.ui-page').classes()).toContain('ui-page')
    const css = readFileSync(resolve(process.cwd(), 'src/assets/main.css'), 'utf8')
    expect(css).toMatch(/\.ui-page[\s\S]*?padding:[\s\S]*?var\(--ds-page-padding\)/)
    expect(css).toMatch(/\.ui-inset-group__body\s*\{[\s\S]*?border-radius:\s*var\(--ds-inset-group-radius/)
    page.unmount()

    const overflow = mount(AppActionOverflow, {
      props: {
        actions: [
          { id: 'copy-web', label: 'کپی لینک وب' },
          { id: 'cancel', label: 'لغو دعوت', tone: 'danger' },
        ],
      },
      slots: {
        default: '<button type="button" class="ui-button">بررسی دعوت</button>',
      },
    })
    expect(overflow.get('.ui-action-overflow__primary').text()).toContain('بررسی دعوت')
    expect(overflow.find('.ui-action-overflow__panel').exists()).toBe(false)
    await overflow.get('button[aria-label="بیشتر"]').trigger('click')
    expect(overflow.find('[role="menu"]').exists()).toBe(true)
    await overflow.get('button[role="menuitem"]').trigger('click')
    expect(overflow.emitted('select')?.[0]).toEqual(['copy-web'])
    expect(overflow.find('[role="menu"]').exists()).toBe(false)
    overflow.unmount()
  })

  it('makes the overflow menu keyboard-complete without nested unnamed controls', async () => {
    const overflow = mount(AppActionOverflow, {
      attachTo: document.body,
      props: {
        actions: [
          { id: 'copy-web', label: 'کپی لینک وب' },
          { id: 'inspect', label: 'بررسی', disabled: true },
          { id: 'cancel', label: 'لغو دعوت', tone: 'danger' },
        ],
      },
      slots: {
        default: '<button type="button" class="ui-button">بررسی دعوت</button>',
      },
    })

    const trigger = overflow.get('button[aria-label="بیشتر"]').element as HTMLButtonElement
    trigger.focus()
    await trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()
    await nextTick()

    const menu = overflow.get('[role="menu"]')
    expect(menu.attributes('aria-label')).toBe('بیشتر')
    const items = overflow.findAll('[role="menuitem"]')
    expect(items).toHaveLength(3)
    expect(document.activeElement).toBe(items[0]!.element)
    const overflowCss = readFileSync(resolve(process.cwd(), 'src/assets/main.css'), 'utf8')
    expect(overflowCss).toMatch(/\.ui-action-overflow__item\s*\{[\s\S]*?min-height:\s*var\(--ds-native-row-min-height/)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(items[2]!.element)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(items[0]!.element)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(items[2]!.element)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(items[0]!.element)

    await items[1]!.trigger('click')
    expect(overflow.emitted('select')).toBeUndefined()
    expect(overflow.find('[role="menu"]').exists()).toBe(true)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(overflow.find('[role="menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger)

    overflow.unmount()
  })
})
