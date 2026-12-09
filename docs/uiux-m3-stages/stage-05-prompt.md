# Stage 5 Execution Prompt — Profile & Public Profile Native Material Design 3 Unification

You are running via Cline-Pass inside the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
Execute Stage 5 completely, cleanly, and with zero regressions.

---

## 0. Hard Constraints & Environment Rules

1. **Workspace isolation**: Edit ONLY files inside `/root/trading-bot/wt-m3-unification`. Never touch `/root/trading-bot/trading_bot`, production containers, `.env`, or backend code.
2. **Node toolchain**: Always prepend `PATH="/root/.local/share/node-m3/bin:$PATH"` before running `npm`, `npx`, or `node` commands inside `/root/trading-bot/wt-m3-unification/frontend`.
3. **Never touch protected areas**:
   - Do NOT modify any Market runtime files (`MarketView.vue`, `OffersList.vue`, `AppOfferCard.vue`, `OfferPreviewModal.vue`, `TradeLotSuggestionAlert.vue`, `useOffers.ts`, etc.).
   - Do NOT modify `DashboardView.vue` Market Hero slices or Messenger (`ChatView.vue`, `components/chat/*`), `AdminMessagesView.vue`, `TradingSettings.vue`, `CreateChannelView.vue`.
4. **Unified Gold Material Design 3 tokens only**:
   - Use ONLY `--md-sys-*` and `--md-ext-*` CSS custom properties for colors, surfaces, typography, shapes, motion, and z-index.
   - NO raw hex colors (`#...`), NO `rgba(...)` scrims/shadows/overlays, NO hardcoded `z-index: 3000`, NO `!important` button overrides.
   - Use shared UI primitives from `@/components/ui` (`AppBottomSheet`, `AppConfirmDialog`, `AppButton`, `AppIconButton`, `AppFilterChips`, `AppFormField`, `AppSelect`, `AppInput`, `AppTextarea`, `AppInsetGroup`, `AppListItem`, `AppActionOverflow`, `AppEmptyState`, `AppErrorState`, `AppLoadingState`, `AppSkeleton`, `AppStatusBadge`).
   - Do NOT use `rg` (it is not installed); use `grep -rnE`.

---

## 1. Delete Dead Profile Views & Update Descriptor Registry

1. Delete these dead unrouted files (verify no remaining router/app imports):
   - `frontend/src/views/ProfileView.vue`
   - `frontend/src/views/ProfileView.test.ts`
   - `frontend/src/views/PublicProfileView.vue`
   - `frontend/src/views/PublicProfileView.test.ts`
2. Update `frontend/scripts/lib/stage8-full-acceptance-descriptors.mjs`:
   - In the `'public-profile'` and `'profile'` entries (around lines 711–758), replace `'frontend/src/views/PublicProfileView.vue'` / `'PublicProfileView'` and `'frontend/src/views/ProfileView.vue'` / `'ProfileView'` with `'frontend/src/views/ProfileWorkspaceView.vue'` and `'ProfileWorkspaceView'`.

---

## 2. Upgrade `frontend/src/views/ProfileWorkspaceView.vue` & Tests

1. Use `useSafeBack` instead of `router.back()` / `router.push('/')` / `router.push({ name: 'account' })`:
   - Initialize `const { goBack } = useSafeBack(() => (isSelfRoute.value ? { name: 'account' } : { name: 'home' }))` (or pass a computed/conditional fallback) and call `goBack()` in `handleNavigate('home')`. Inspect `frontend/src/composables/useSafeBack.ts` first to match its exact parameter type! If `useSafeBack` takes a `RouteLocationRaw` static fallback, instantiate `const { goBack: goBackSelf } = useSafeBack({ name: 'account' })` and `const { goBack: goBackPublic } = useSafeBack({ name: 'home' })`, then call `isSelfRoute.value ? goBackSelf() : goBackPublic()`.
2. In `handleNavigate(view, payload)`:
   - Keep `view === 'settings'` when `!isSelfRoute.value && payload?.userId` pushing `{ name: 'admin-user-profile', params: { id: String(payload.userId) } }`.
   - Remove the misrouted self-profile `view === 'settings'` -> `'account-storage'` branch.
   - Keep `operations_customers`, `operations_accountants`, `chat`, and `public_profile`/`profile` navigation handlers intact.
   - Keep `initialOwnerWorkspace` forwarding and `hasUnsafePublicProfileQuery` query canonicalization intact.
3. Update `frontend/src/views/ProfileWorkspaceView.test.ts` as needed so it tests safe-back and admin settings routing cleanly.

---

## 3. Decompose `frontend/src/components/PublicProfile.vue` (`3,262L` → Modular M3 Panes)

Extract two well-structured, typed modular components under `frontend/src/components/profile/` and export both from `frontend/src/components/profile/index.ts`:

### 3A. `frontend/src/components/profile/ProfileContactSection.vue`
- Renders `اطلاعات شخصی` inside `<AppInsetGroup title="اطلاعات شخصی">`.
- Displays `شماره تماس` row (`.info-row`) with raw mobile text (`dir="ltr"`, e.g. `09120000000` unchanged so E2E exact text checks still pass!).
- Displays `آدرس` row (`.info-row.address-row`):
  - Read state: `.address-display-frame` with `.address-value` and `<AppIconButton v-if="isOwnProfile" class="address-edit-trigger" label="ویرایش آدرس" title="ویرایش آدرس" size="sm" @click.stop="emit('start-address-edit')">`.
  - Edit state: `<form class="address-edit-form" @submit.prevent="emit('save-address')">` using `<AppFormField label="آدرس" :error="addressError || undefined">` wrapping `<AppTextarea>`.
  - **CRITICAL FIX**: Remove the duplicate `<p v-if="addressError" class="error-text address-error-text">` line — `AppFormField :error` already renders the error once!
  - Actions: `.address-edit-actions.ds-native-actions.ds-native-actions--split` with `انصراف` (`variant="secondary"`, `size="sm"`) and `ذخیره آدرس` (`type="submit"`, `size="sm"`).
- Style using unified M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-outline-variant`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-shape-corner-medium`). Remove all `--ds-*` hardcoded colors/radii in this component's `<style scoped>`.

### 3B. `frontend/src/components/profile/ProfileTradeHistoryPanel.vue`
Move the entire Trade History UI + filter state/toolbar/sheet + trade list cards into `ProfileTradeHistoryPanel.vue` (inside `<ProfileTradeHistory :title="title">`), keeping all parent API/filter/export callbacks clean via props/emits or `v-model` bindings:
1. **Fix `P0-4` (Currency & Number Formatting)**:
   - Replace `ریال` with **`تومان`** on trade prices (`{{ formatTradePrice(trade.price) }} تومان`).
   - Format `trade.price` and `trade.quantity` with `.toLocaleString('fa-IR')`.
   - **CRITICAL E2E INVARIANT**: Keep `#{{ trade.trade_number }}` with ASCII digits in `.trade-number` so `e2e/trade-history-accountant.spec.ts` checks like `#${fixture.oldMutualTradeNumber}` continue to match!
2. **Compact M3 Toolbar + Filter `AppBottomSheet`**:
   - Keep `<AppFilterChips :options="presetChipOptions" ... label="بازه‌های آماده تاریخچه معاملات" focus-selection-on-keyboard />` directly visible in `.history-toolbar`.
   - Below the preset chips, render a compact primary action row:
     - Primary button: `<AppButton type="button" size="sm" @click="emit('apply-filters')">اعمال فیلتر</AppButton>`
     - Advanced Filter sheet button: `<AppButton type="button" size="sm" variant="secondary" class="history-advanced-filter-btn" @click="filterSheetOpen = true">` labelled `فیلترهای پیشرفته` with an optional `<AppStatusBadge v-if="activeFilterCount > 0" tone="primary">{{ activeFilterCount.toLocaleString('fa-IR') }}</AppStatusBadge>`
     - Overflow menu: `<AppActionOverflow class="history-filter-actions" :actions="overflowActions" more-label="اقدام‌های دیگر تاریخچه" @select="(id) => emit('overflow', id)" />` (with items `حذف فیلتر`, `خروجی Excel`, `خروجی PDF`).
   - Move the 6 filter fields into `<AppBottomSheet :open="filterSheetOpen" title="فیلتر تاریخچه معاملات" close-label="بستن" panel-class="history-filter-sheet" @close="filterSheetOpen = false">`:
     - `.history-filter-grid`: fixed responsive 2-column grid on `>= 540px` (`grid-template-columns: repeat(2, minmax(0, 1fr))`), 1-column on `< 540px`, `.history-filter-field-wide { grid-column: 1 / -1; }`.
     - Inside `.history-filter-grid`, keep:
       - `از تاریخ` `<JalaliDatePicker ... arrow-key-navigation trigger-test-id="history-from-date" />`
       - `تا تاریخ` `<JalaliDatePicker ... arrow-key-navigation trigger-test-id="history-to-date" />`
       - `کالا` `<AppSelect ... />` (`.history-filter-field-wide`)
       - `جهت معامله` `<AppSelect ... />`
       - `نوع تسویه` `<AppSelect ... />`
       - `طرف دیگر معامله` `<AppSelect ... />` (when own & `!shouldHideCustomerTradeRelationshipDetails`, `.history-filter-field-wide`)
     - Sheet footer (`#footer`): `<AppButton type="button" variant="secondary" @click="resetAndCloseSheet">حذف فیلتر</AppButton>` + `<AppButton type="button" variant="primary" @click="applyAndCloseSheet">اعمال فیلتر</AppButton>`.
   - **Active filter summary chips**: When any filter is active, render removable filter chips cleanly below the toolbar (keep `.history-filter-summary` present and readable, with single-tap clear per active filter).
   - **Guard Requirement**: Keep `arrow-key-navigation` explicitly present on BOTH `<JalaliDatePicker>` instances, and keep `role="status"` explicitly present on EVERY `<AppEmptyState>` in `ProfileTradeHistoryPanel.vue`!
3. **M3 Trade Card Craft & Touch Targets**:
   - Keep `.history-section-card`, `.mini-trade-card`, `.profile-link-btn`, `.history-pagination-error`, `.history-load-more-row` selectors intact.
   - Style `.mini-trade-card` with M3 surface/outline tokens (`--md-sys-color-outline-variant`, `--md-sys-color-surface-container`, `--md-sys-typescale-*`), buy/sell badges with `--md-ext-color-buy-container` / `--md-ext-color-on-buy-container` and `--md-ext-color-sell-container` / `--md-ext-color-on-sell-container`, settlement chip with `--md-ext-color-cash-container` / `--md-ext-color-tomorrow-container`, price in `--md-sys-color-primary`.
   - Make `.profile-link-btn` a `48px` min-height M3 primary interactive button (`min-height: var(--ds-touch-target, 48px); display: inline-flex; align-items: center; color: var(--md-sys-color-primary);`) with `v-ripple`.

---

## 4. IA & Modal-Stacking Fixes in `frontend/src/components/PublicProfile.vue`

1. **Fix `P1-2` & `P1-3` (IA De-duplication & Clean Boundaries)**:
   - Remove the entire `"میانبرهای مدیریت پروفایل"` section (`ownerOnlyActions`, `ownerActionItems`, `<ProfileActions v-if="showOwnerSections" ... />`) — Settings/Security/Storage/Logout belong exclusively in `/account`, and Customers/Accountants belong exclusively in `/operations`.
   - Remove the entire `"لیست همکاران"` section (`project-users-section`, `showProjectUsersSection`, `projectUsers*` directory state & handlers, `loadProjectUsersDirectory`, `submitProjectUsersSearch`, `loadMoreProjectUsers`, `openProjectUserProfile`, `#project-users-directory-search`). Note: keep `loadHistoryCounterpartyOptions` for the Trade History counterparty filter!
   - Remove dead `showCustomerListSection` (`customerRelations` list section).
   - Keep read-only `"لیست حسابداران"` (`accountantRelations` when `showOwnerSections && accountantRelations.length > 0`).
2. **Fix `P0-3` (Eliminate Triple Modal Stacking on Admin `"تنظیمات کاربر"`)**:
   - Remove `UserProfile` import, `showAdminUserManager`, `adminUserData`, `adminUserLoading`, `adminUserError`, `openAdminUserManager`, `closeAdminUserManager`, `handleAdminUserManagerNavigate`, the `<AppResponsiveDialog>` wrapping `<UserProfile>`, and all `.admin-user-modal*` CSS (especially `z-index: 3000`!).
   - When admin clicks `"تنظیمات کاربر"` (`admin_settings`) in `handleActionClick`, directly emit `emit('navigate', 'settings', { userId: profileData.value.id })` so `ProfileWorkspaceView` navigates smoothly to `/admin/users/:id`.
3. **Loading & Layout Cleanup**:
   - Replace `LoadingSkeleton` import with `AppSkeleton` (keeping `<div v-if="isLoading" class="loading-state-skeleton">` wrapper so route acceptance selectors keep working).
   - Change `.profile-content` bottom padding from `12rem` to `1.5rem` (since `App.vue` owns navigation bar & rail bottom clearance).
   - Keep `<AppConfirmDialog>` for public profile block/unblock actions, along with all block-status safety validation and `publicBlockFeedback`.
   - Remove dead `.mini-trade-card` / `.history-filter-*` / `.project-user*` / `.admin-user-modal*` / `.info-section` CSS that moved to child components or was deleted. Convert all remaining CSS in `PublicProfile.vue` to `--md-sys-*` / `--md-ext-*`.

---

## 5. Upgrade M3 Styling on All Subcomponents in `frontend/src/components/profile/`

- `ProfileIdentityHeader.vue`:
  - Style `.profile-header-row` as a sticky M3 tonal top bar (`position: sticky; top: 0; z-index: var(--md-sys-z-topbar, 10); background: var(--md-sys-color-surface); border-block-end: 1px solid var(--md-sys-color-outline-variant); padding: 0.65rem 0;`) with `min-height: 64px` layout.
  - Keep `<AppBackButton v-if="!hideBackButton" class="profile-nav-back" :label="backLabel" @click="emit('back')" />`, `<div class="header-title">`, `<component :is="titleTag" ... class="profile-identity-title">` (so `:title-tag="'p'"` stays supported), `<span class="skeleton-box">` loading state, `[data-test="profile-avatar-trigger"]`, `[data-test="profile-avatar-readonly"]`.
  - Upgrade avatar & edit indicator to M3 tokens:
    - Avatar circle: `background: var(--md-sys-color-primary-container); color: var(--md-sys-color-on-primary-container);`, read-only ring `box-shadow: var(--md-sys-elevation-level1);`
    - Edit indicator: `background: var(--md-sys-color-inverse-surface); color: var(--md-sys-color-inverse-on-surface); border: 2px solid var(--md-sys-color-surface);` (zero raw `rgba(...)`!).
    - Avatar busy scrim: `background: color-mix(in srgb, var(--md-sys-color-scrim) 56%, transparent); color: var(--md-sys-color-inverse-on-surface);`.
- `ProfilePresence.vue`:
  - Online state uses `--md-ext-color-success` with an `8px` circular `.profile-presence-dot` (`background: var(--md-ext-color-success);`), and offline state uses `--md-sys-color-on-surface-variant`.
- `ProfileSummary.vue`, `ProfileActions.vue`, `ProfileAdminControls.vue`, `ProfileRelationshipSection.vue`, `ProfileTradeHistory.vue`:
  - Replace all legacy `--ds-*` tokens with `--md-sys-*` / `--md-ext-*` tokens and remove all `!important` overrides (`background: transparent !important;` etc. are unnecessary with `AppListItem`).
  - Note: in `PublicProfile.vue`, ensure `:deep(.message-menu-btn .profile-action-card__icon)`, `:deep(.block-btn .profile-action-card__icon)`, `:deep(.unblock-btn .profile-action-card__icon)`, `:deep(.settings-btn .profile-action-card__icon)` use `--md-ext-color-*` / `--md-sys-color-*` tokens without `!important` hacks.

---

## 6. Update Guards, Overlay Registry, Unit Tests & E2E Spec

1. **`frontend/scripts/lib/stage4-protected-surface-guard.mjs`**:
   - In `STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS`, `STAGE7_JALALI_CONSUMER_PATHS`, and `STAGE7_EMPTY_STATE_CONSUMER_PATHS`, replace `'frontend/src/components/PublicProfile.vue'` with `'frontend/src/components/profile/ProfileTradeHistoryPanel.vue'` (and keep `'frontend/src/components/PublicProfile.vue'` in `STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS` if still relevant or cleanly list `ProfileTradeHistoryPanel.vue`). Let's list `'frontend/src/components/profile/ProfileTradeHistoryPanel.vue'` in `STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS`, `STAGE7_JALALI_CONSUMER_PATHS`, and `STAGE7_EMPTY_STATE_CONSUMER_PATHS` since `ProfileTradeHistoryPanel.vue` now renders the `<JalaliDatePicker arrow-key-navigation>` and `<AppEmptyState role="status">` tags!
2. **`frontend/scripts/stage4-protected-surface-guard.test.mjs`**:
   - Update `stage7EmptyStateOptIns` from `21` to `19` (removing the 2 `<AppEmptyState>` elements from the deleted duplicate `لیست همکاران` section; `stage7JalaliOptIns` remains `4`). Check `stage4-protected-surface-guard.test.mjs` around line 301 AND any other place asserting `21`!
3. **`frontend/e2e/helpers/nativeAppV2Overlays.ts`**:
   - Keep `{ id: 'public-profile-sheet', file: 'frontend/src/components/PublicProfile.vue', ... }` (block/unblock `AppConfirmDialog`).
   - Add `{ id: 'profile-history-filter-sheet', file: 'frontend/src/components/profile/ProfileTradeHistoryPanel.vue', family: 'profile', role: 'dialog', name: 'فیلتر تاریخچه معاملات', modal: true, escapeCloses: true, marketProtected: false, notes: 'AppBottomSheet' }`.
4. **Update Unit Tests**:
   - `frontend/src/components/PublicProfile.test.ts`:
     - Update source/component assertions to reflect the modular `ProfileContactSection.vue` + `ProfileTradeHistoryPanel.vue` split, M3 tokens, removal of duplicate `"لیست همکاران"`, removal of `"تنظیمات کاربری"` / `"مشتریان"` / `"حسابداران"` shortcuts, `تومان` + `fa-IR` price formatting (with ASCII `#trade_number`), and admin `"تنظیمات کاربر"` emitting `navigate('settings', { userId })` directly without embedding `<UserProfile>`.
     - Test opening the `'فیلترهای پیشرفته'` bottom sheet (`AppBottomSheet`) when verifying filter controls (`history-from-date`, `history-to-date`, commodity/type/settlement/counterparty selects) and active-filter chips.
   - `frontend/src/components/profile/ProfilePresentation.test.ts`:
     - Keep all existing presentation tests green and add assertions covering `ProfileContactSection.vue` (single address error, raw phone text, edit button) and `ProfileTradeHistoryPanel.vue` (`تومان` unit + `fa-IR` price + ASCII `#number`).
   - `frontend/src/views/ProfileWorkspaceView.test.ts`:
     - Verify `useSafeBack` behavior on self vs public routes and admin settings navigation.
5. **Update E2E Spec**:
   - `frontend/e2e/trade-history-accountant.spec.ts` (around line 1024): open the `'فیلترهای پیشرفته'` button to reveal the Filter `AppBottomSheet`, set `history-from-date` & `history-to-date`, and click `'اعمال فیلتر'` inside the dialog (`page.getByRole('dialog', { name: 'فیلتر تاریخچه معاملات' }).getByRole('button', { name: 'اعمال فیلتر' })`).

---

## 7. Mandatory Self-Verification Before Finishing

Run all 4 commands inside `/root/trading-bot/wt-m3-unification/frontend` with `PATH="/root/.local/share/node-m3/bin:$PATH"` and confirm EVERY ONE exits `0`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage5 npm run build`

Do NOT create any `git commit` — leave all Stage 5 changes clean in the working tree for supervisor audit.
