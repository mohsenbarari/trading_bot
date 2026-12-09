# Stage 4 Prompt (Cline-Pass): Core Hubs (Home, Account Hub, Settings, Notifications)

## Context & Workspace
- Working directory: `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
- Node toolchain: Always prepend `PATH="/root/.local/share/node-m3/bin:$PATH"` for every `npm` / `npx` / `node` command.
- Goal: Implement **Stage 4** of `docs/NATIVE_MATERIAL3_UIUX_MASTER_PLAN.md` across Home (`DashboardView.vue`, `DashboardDailySections.vue`), `AccountHubView.vue` + `TelegramConnectPanel.vue`, `SettingsView.vue` + `OfferOvertimePreferencePanel.vue`, and `NotificationsView.vue`, while strictly preserving every protected contract and guard.

## Strict Boundaries (DO NOT TOUCH OR BREAK)
1. **Market Hero 6-Slice Lock (`DashboardView.vue`)**:
   - `frontend/scripts/check-stage3-protected-regions.mjs` and `check-stage4-protected-surfaces.mjs` enforce exact SHA-256 identity on 6 slices of `DashboardView.vue`:
     1) `market-computed`: from `const isMarketOpen = computed(() => marketRuntime.value.is_open)` up to right before `\n\nconst isGloballyLockedAccount = computed`
     2) `open-market`: `function openMarket() { ... }`
     3) `template-hero`: `<!-- Market Entry — Hero Button --> ... <div class="hero-cta-tail">ورود</div>\n        </button>`
     4) `hero-disabled-css`: `.hero-btn:disabled { ... }`
     5) `hero-focus-css`: `.user-info-center:focus-visible, ...` (including `.today-trades-refresh:focus-visible` — DO NOT duplicate `.today-trades-refresh` anywhere else in `DashboardView.vue`!)
     6) `hero-css`: `/* ═══ Hero Button ═══ */` through `\n\n</style>`
   - **Rule**: Leave all 6 slices **100% byte-identical**. Put ALL new/edited scoped CSS in `DashboardView.vue` ABOVE `/* ═══ Hero Button ═══ */`.
2. **Do NOT modify**: `MarketView.vue`, the 20 Market files, `AppFilterChips.vue`, `ChatView.vue`, `components/chat/**`, `AdminMessagesView.vue`, `TradingSettings.vue`, or `package-lock.json`.
3. **AppEmptyState Semantic Roles (`stage4-protected-surface-guard.mjs`)**:
   - Every `<AppEmptyState>` in `NotificationsView.vue` and `SettingsView.vue` MUST keep explicit `role="status"` or `role="alert"`.
4. **Today's Trades Horizontal Layout**:
   - `DashboardDailySections.vue` MUST keep one horizontal table row per trade inside `.dashboard-trades__scroller` (`tabindex="0"`, `role="region"`, `white-space: nowrap;`). Never stack trade cells into mobile vertical cards.
5. **Overtime Settings Scope**:
   - `OfferOvertimePreferencePanel.vue` must stay strictly inside Account/Settings, never in `/market`. Before touching `offerOvertimeCopy.ts`, grep all tests importing it and preserve all invariants.

---

## Exact Tasks

### 1. Home (`frontend/src/views/DashboardView.vue` & `DashboardDailySections.vue`)
1. **`DashboardView.vue`**:
   - **Fix `P0-5` (remove duplicate `"حساب"` menu sheet & unconfirmed logout)**:
     - Remove `accountMenuOpen`, `accountMenuBusy`, `accountMenuTrigger`, `closeAccountMenu`, `toggleAccountMenu`, `openAccountMenuAndFocusFirst`, `openProfile`, `logout`, the `<AppBottomSheet>` account menu, and unused imports (`AppBottomSheet`, `AppListItem`, `ChevronDown`, `LogOut`, `UserRound`, `apiFetch`, `forceLogout`, `nextTick`).
     - Turn `.user-info-center` into a direct `v-ripple` `<button type="button">` that navigates to `/profile` (`router.push('/profile')`), with `aria-label="مشاهده پروفایل ${currentUserDisplayName}"`. Style `.avatar` (`48×48px`) using `var(--md-sys-color-primary-container)` and `var(--md-sys-color-on-primary-container)`.
   - **Fix `P1-7` (visible unread indicator on Bell)**:
     - Add explicit `.notif-btn { position: relative; }` and `.notif-dot` styling above `/* ═══ Hero Button ═══ */`: `.notif-dot` positioned at `top: 8px; inset-inline-end: 8px; width: 10px; height: 10px; border-radius: var(--md-sys-shape-corner-full); background: var(--md-sys-color-error); border: 2px solid var(--md-sys-color-surface);` (no text inside `.notif-dot`).
   - **Pull-to-Refresh (`usePullToRefresh`)**:
     - Add a template ref `dashboardRoot` on `.dashboard-page` and resolve its closest `.app-route-scroll` container on mount (`pullScrollTarget`). Wire `usePullToRefresh({ scrollElementRef: pullScrollTarget, onRefresh: refreshDashboard })` to call both `fetchUser()` and `dailySectionsRef.value?.refresh()` and show a compact M3 tonal pull indicator pill (`isPulling || isRefreshing`) above `.dashboard-home-top` when active.
   - Restyle non-protected Home surfaces (`.dashboard-page-title`, `.dashboard-notice`) onto M3 tokens cleanly for Light + Dark themes while keeping `.dashboard-content { min-width: 0; }` and all 6 protected slices untouched.
2. **`DashboardDailySections.vue`**:
   - Keep `.dashboard-coworkers, .dashboard-commodities` inset group rules (`border: 0`, `border-radius: var(--ds-inset-group-radius)`).
   - Upgrade `.dashboard-trades` (keeping single horizontal row per trade): add sticky lead column (`position: sticky; inset-inline-start: 0; z-index: 2; background: var(--md-sys-color-surface-container-lowest);`) on `.dashboard-trades__table thead th:first-child` and `.dashboard-trades__table tbody th` + subtle scroll-edge gradient fade on `.dashboard-trades` (`mask-image` or pseudo-element fade).
   - Replace the text Refresh button in `.dashboard-today-trades__heading` with `<AppIconButton type="button" class="dashboard-today-trades__refresh" label="به‌روزرسانی معاملات امروز" :disabled="tradesLoading" @click="loadTodayTrades()"><RefreshCw :size="18" :class="{ 'animate-spin': tradesLoading }" aria-hidden="true" /></AppIconButton>`.
   - Replace the manual Coworkers search `<AppInput>` + `<AppButton>` submit pair with `<AppSearchField v-model="coworkersQuery" placeholder="جستجو در همکاران" label="جستجو در همکاران" />` inside `<form class="dashboard-directory-search" @submit.prevent="searchCoworkers">`, plus a `300ms` debounced watch on `coworkersQuery` (only triggering when `coworkersOpen.value && coworkersAvailable.value`; cleanup timer on `onUnmounted`).
   - Expose `defineExpose({ refresh: () => loadTodayTrades({ silent: true }) })`.
   - Use M3 surface/text/border tokens throughout CSS so Light + Dark themes both look sharp.
   - Add tests / update `DashboardDailySections.test.ts` cleanly if needed.
3. **Update `DashboardView.test.ts` & `nativeAppV2Overlays.ts`**:
   - In `frontend/e2e/helpers/nativeAppV2Overlays.ts`: remove `dashboard-account-sheet` (from `DashboardView.vue`) and add `{ id: 'account-hub-logout-confirm', file: 'frontend/src/views/AccountHubView.vue', family: 'account', role: 'dialog', name: 'خروج از حساب', modal: true, escapeCloses: true, marketProtected: false, notes: 'AppConfirmDialog' }`.
   - In `DashboardView.test.ts`: update the `.user-info-center` / `dashboard-account-sheet` tests to assert clicking `.user-info-center` navigates directly to `/profile` (no duplicate sheet or unconfirmed logout in Home) and keep all other tests (especially `retains the byte-locked six-section Market interior contract`) passing 100%.

### 2. Account Hub (`frontend/src/views/AccountHubView.vue` & `components/account/TelegramConnectPanel.vue`)
1. **Fix `P1-1` (no Back button on L1 destination) & Header**:
   - Remove `<AppBackButton class="account-return-control" ... @click="router.back()" />`.
   - Replace `.account-compact-header` with `<AppTopBar title="حساب" :sticky="false">` (no leading back button) and a compact profile summary card / row inside Group 1 (`پروفایل`) showing the user avatar initial, `displayName`, optional `accountRestriction` status badge, and trailing `<ChevronLeft :size="18" />` linking to `/profile`.
   - Remove redundant `.account-hub-page { padding-bottom: ... }` (`App.vue` handles bottom nav / desktop rail clearance).
2. **Clean 4-Group M3 Settings Organization (`AppInsetGroup`)**:
   - **Group 1 — پروفایل**: Interactive profile row (`class="hub-action"`) → `router.push({ name: 'profile' })`.
   - **Group 2 — معاملات و اتصالات**:
     - `وقت اضافه لفظ‌ها` row (when `canEditOfferOvertimePreference(user)`): interactive `AppListItem` (`class="hub-action"`, `title="وقت اضافه لفظ‌ها"`, `:description="overtimeSubtitle"` showing e.g. `'غیرفعال'` or `'۳ دقیقه'` with `toPersianDigits`) → `router.push({ name: 'settings' })`.
     - `<TelegramConnectPanel>` (when `showTelegramConnectPanel`). Upgrade `TelegramConnectPanel.vue` with `v-ripple`, M3 tokens (`--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-surface-container`, `--md-sys-color-error`, `--md-sys-color-outline-variant` divider), keeping `border: 0` and no `12px` radius on `.telegram-connect-panel`.
     - `ظاهر برنامه` row: clean M3 setting row (`class="account-theme-row"`) containing `<AppSegmentedButton :model-value="themePreference" :options="[{ key: 'system', label: 'سیستم' }, { key: 'light', label: 'روشن' }, { key: 'dark', label: 'تیره' }]" label="ظاهر برنامه" @update:model-value="onThemeSelect" />`.
     - `نصب اپلیکیشن` row (only when `!isInstalled && (isInstallable || isIOS)`): triggers `installApp()` on Android/desktop or opens an M3 `AppBottomSheet` with Safari Share instructions on iOS.
   - **Group 3 — اعلان‌ها**:
     - `مرکز اعلان‌ها` row (`class="hub-action"`, `title="اعلان‌ها"`) → `router.push({ name: 'account-notifications' })`, showing a compact unread badge (`AppStatusBadge` when `notificationStore.appUnreadCount > 0`) alongside `<ChevronLeft>`.
     - `اعلان مرورگر` row (moved here from `NotificationsView.vue`): `AppSwitch` (`:model-value="pushState === 'subscribed'"`, `:disabled="isPushBusy || !canEnablePush && pushState !== 'subscribed'"` — when `canEnablePush` is true, toggling triggers `enablePush()`; also displays truthful `AppStatusBadge` `pushStatusLabel`, `pushStateDescription`, `'فقط برای همین مرورگر.'`, and retry button when `pushState === 'error'`).
   - **Group 4 — امنیت و حافظه**:
     - `نشست‌های فعال` (strictly hidden for accountants: `!isAccountant`) → `router.push({ name: 'account-security' })`.
     - `حافظه و داده‌ها` (`:description="storageSubtitle"` hydrated asynchronously via `getStorageCacheSize()`, e.g. `'۱۲.۵۰ MB'` or omitted gracefully on failure without claiming `'0.00 MB'`) → `router.push({ name: 'account-storage' })`.
     - Confirmed Logout row (`خروج از این دستگاه`, destructive error color, strictly hidden for accountants `!isAccountant`!) opening `<AppConfirmDialog>` to confirm logout, perform best-effort `DELETE` of current session (`/api/sessions/active` -> find `is_current`), call `storeLocalLogoutReceipt(...)`, and finish with `forceLogout()`.
3. **Update `frontend/src/views/AccountHubView.test.ts`**:
   - Assert NO `.account-return-control` / `router.back()` exists on L1 `/account`.
   - Update assertions for the 4 groups, `'وقت اضافه لفظ‌ها'` with current minutes subtitle, `AppSegmentedButton` theme switcher calling `setThemePreference`, `AppSwitch` Web Push state & activation, inline storage size subtitle, confirmed logout dialog (and verify it stays completely hidden for accountants), while keeping all accountant restriction tests, Telegram receipt security tests, and partial/stale identity tests 100% green.

### 3. Settings (`frontend/src/views/SettingsView.vue` & `OfferOvertimePreferencePanel.vue`)
1. **Navigation & Chrome (`SettingsView.vue`)**:
   - Replace `AppPageHeader` + `router.push({ name: 'account' })` with `<AppTopBar :title="pageTitle" subtitle="حساب">` + leading `<AppBackButton class="settings-return-control" label="بازگشت به حساب" text="حساب" @click="goBack" />` wired to `useSafeBack({ name: 'account' })` (`P1-1` history-safe back!).
   - Remove redundant `.settings-page { padding-bottom: ... }`.
   - Clean engineering jargon in `SettingsView.vue`:
     - `'نشست‌های این سرور'` → `'نشست‌های فعال'`
     - `'این نشست در همین سرور پایان یابد؟ لغو یا Escape هیچ تغییری ایجاد نمی‌کند.'` → `'این نشست پایان یابد؟'`
     - `'همه نشست‌های دیگر این سرور پایان می‌یابند؛ نشست فعلی این دستگاه باز می‌ماند. لغو یا Escape هیچ تغییری ایجاد نمی‌کند.'` → `'همه نشست‌های دیگر حساب شما پایان می‌یابند و نشست فعلی این دستگاه باز می‌ماند.'`
     - `'از حساب روی همین دستگاه خارج می‌شوید. نشست‌های دیگر تغییر نمی‌کنند. لغو یا Escape هیچ تغییری ایجاد نمی‌کند.'` → `'از حساب روی این دستگاه خارج می‌شوید. نشست‌های دیگر تغییر نمی‌کنند.'`
     - `'دریافت نشست‌های این سرور انجام نشد.'` / `'نشست‌های این سرور دریافت نشد'` → `'دریافت نشست‌های فعال انجام نشد.'` / `'نشست‌های فعال دریافت نشد'`
     - `'نشست انتخاب‌شده در همین سرور پایان یافت.'` → `'نشست انتخاب‌شده پایان یافت.'`
     - `'نشست‌های دیگر این سرور پایان یافتند. نشست فعلی این دستگاه حفظ شد.'` → `'نشست‌های دیگر پایان یافتند و نشست فعلی این دستگاه حفظ شد.'`
     - Keep `'در همین دستگاه'`/`'فقط فایل‌های ذخیره‌شده پیام‌رسان روی همین دستگاه'`/`'به معنی صفر بودن فضا نیست'` and `'برای همین مرورگر'` truthful device-local distinctions!
   - Restyle `.sessions-list`, `.session-card`, `.session-icon`, `.storage-info` onto M3 tokens for Dark + Light themes, keeping `overflow-wrap: anywhere` (and NO `word-break: break-all`) on `.session-name` and explicit `role="status"` on `AppEmptyState`.
   - Update `SettingsView.test.ts` cleanly for `useSafeBack` (`replace` / `back`) and updated jargon-free copy while preserving every security, receipt validation, hostile response, accountant restriction, storage clear, and Escape cancellation test!
2. **`OfferOvertimePreferencePanel.vue` & `offerOvertimeCopy.ts`**:
   - First grep references to `offerOvertimeCopy` across `src/` so Market tests aren't broken; check if `toPersianDigits` can safely format `formatCurrentPreferenceLine` / `formatSaveSuccessDetail` (only update if all existing Market/Overtime tests still pass cleanly, or adjust `OfferOvertimePreferencePanel.test.ts` if needed without altering Market semantics).
   - Restyle `OfferOvertimePreferencePanel.vue` onto M3 tokens (`--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-primary`, `--md-ext-color-success`, `--md-sys-color-error`). Keep `OfferOvertimePreferencePanel` strictly inside Settings.

### 4. Notifications (`frontend/src/views/NotificationsView.vue`)
1. **Remove Web Push card**:
   - Remove `push-section`, `pushState`, `refreshPushState`, `enablePush`, and `webPush` imports from `NotificationsView.vue` (Web Push is now in `AccountHubView.vue`).
2. **Navigation, Pull-to-Refresh, Padding**:
   - Use `<AppTopBar title="اعلان‌ها" subtitle="حساب">` + `<AppBackButton class="notifications-return" label="بازگشت به حساب" text="حساب" @click="goBack" />` wired to `useSafeBack({ name: 'account' })`.
   - Remove `padding-bottom: calc(var(--ds-bottom-nav-height) + var(--ds-safe-area-bottom) + 4rem);` from `.notifications-list`.
   - Wire `usePullToRefresh` onto the closest `.app-route-scroll` container to invoke `notificationStore.openNotificationCenter()`, showing a compact M3 pull indicator when pulling/refreshing.
3. **List Rows & Affordances**:
   - Show `.notif-route-affordance` (`ChevronLeft`) on ALL safely routable notifications (`v-if="canOpenNotificationRoute(notif)"`, including `category === 'trade'`) with `v-ripple` on clickable `<button>` rows.
   - Restyle `.notifications-list`, `.notif-item`, `.notif-icon`, `.unread-dot`, `.notif-line-field`, `.notif-time` onto M3 tonal surface/error/info/success/warning tokens cleanly for Light + Dark mode, keeping `overflow-wrap: anywhere` and `role="status"` / `role="alert"` on all `<AppEmptyState>` elements!
4. **Update `frontend/src/views/NotificationsView.test.ts`**:
   - Remove the Web Push card tests (covered in `AccountHubView.test.ts`), update `.notifications-return` expectation to `routerReplaceMock` (`useSafeBack`), and update `.notif-route-affordance` test to assert routable trade notifications now also render the trailing chevron.

### 5. Update Durable Memory
- Update `docs/memory/areas/frontend-uiux.md` concisely (under ~500 words) noting Stages 3 & 4 completion (adaptive M3 nav bar/rail, directional transitions, unified global overlays, single bottom-clearance layer, Home direct profile tap + sticky trade table + search, AccountHub 4-group M3 layout + Web Push + Theme Switcher + confirmed Logout, jargon-free SettingsView, Pull-to-Refresh).

---

## Verification Gate (MUST pass before finishing)
Run inside `/root/trading-bot/wt-m3-unification/frontend` with `PATH="/root/.local/share/node-m3/bin:$PATH"`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage4 npm run build`
5. Verify with `git status` that NO protected Market/Messenger/Admin files were touched outside Stage 4 scope.
