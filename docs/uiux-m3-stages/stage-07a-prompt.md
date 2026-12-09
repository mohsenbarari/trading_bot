# Stage 7A: Unified M3 Admin Shell, `useBackButton` Leak Fix, `UserProfile`, `UserManager`, `CreateInvitationView`, and `CommodityManager`

You are executing **Stage 7A** of the Unified Gold Material Design 3 (M3) & Information Architecture overhaul in the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

Always prepend Node v24.22.1 to `PATH` for every Node/npm command:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH"
```

Do NOT commit your edits. Leave all verified Stage 7A changes uncommitted in `/root/trading-bot/wt-m3-unification` so the reviewer can perform a line-by-line audit before committing.

---

## Strict Boundaries & Frozen Surfaces (DO NOT TOUCH)

1. **DO NOT modify** any Market files (`src/views/MarketView.vue`, `src/components/OffersList.vue`, `src/components/OfferCard*`, `src/views/DashboardView.vue`, `src/components/ui/AppFilterChips.vue`, or any Market composable/helper).
2. **DO NOT modify** any Messenger files (`src/views/MessengerView.vue`, `src/components/ChatView.vue`, `src/components/chat/*`, `src/components/messenger-v2/*`, `src/services/chat/*`, `src/stores/chat/*`).
3. **DO NOT modify** the Stage 7B protected admin sub-views (`src/components/CreateChannelView.vue`, `src/components/AdminMessagesView.vue`, `src/components/TradingSettings.vue`). Stage 7B handles those in the next stage.
4. **DO NOT modify** `src/router/index.ts` or change the 30 top-level flat routes (`router/index.test.ts` asserts `expect(routes).toHaveLength(30)` and flat `component` loaders for all 7 admin sub-routes: `admin-invitations`, `admin-channels`, `admin-users`, `admin-user-profile`, `admin-commodities`, `admin-messages`, `admin-system`).
5. **Protected Guard Contracts (`npm run guard:ui` / `stage4-protected-surface-guard.mjs`)**:
   - Keep `arrow-key-navigation` on BOTH `<JalaliDatePicker>` instances in `src/components/UserProfile.vue` (`STAGE7_JALALI_CONSUMER_PATHS` & `JalaliDatePicker.test.ts`).
   - Keep explicit `role="status"` or `role="alert"` on EVERY `<AppEmptyState>` in `src/components/CommodityManager.vue`, `src/components/UserManager.vue`, and `src/components/CreateInvitationView.vue` (`STAGE7_EMPTY_STATE_CONSUMER_PATHS`).
   - **Preserve the exact total empty-state opt-in count (`19`)** across Stage 7 files so `stage4-protected-surface-guard.test.mjs` stays green without weakening any guard! (Do NOT add extra `<AppEmptyState>` tags — reuse the single existing `<AppEmptyState role="status">` in `CommodityManager.vue` when filtered results are empty.)
   - Keep zero `HelpPopover` calls in `src/components/UserProfile.vue` (`HelpPopover.test.ts` asserts 0).
   - Never use Tailwind `@apply`, raw hex colors (`#...`), hardcoded `rgba(...)` overlays, or bare `.fade-enter-active` / `.fade-leave-active` CSS transitions (violates reduced-motion).

---

## Deliverable 1 — Fix `src/composables/useBackButton.ts` (+ `useBackButton.test.ts`)

Read `src/composables/useBackButton.ts` and `src/composables/useBackButton.test.ts` completely before editing.

1. **Eliminate the infinite 100ms polling leak**:
   - Currently `startListening()` starts `setInterval(initTelegramBackButton, 100)` forever if `window.Telegram?.WebApp?.BackButton` is absent (which is true in every normal mobile/desktop web browser and PWA!).
   - Bound polling with `const MAX_TELEGRAM_INIT_ATTEMPTS = 20` (2 seconds total at 100ms). Track attempts in a module variable reset in `clearBackStack()`, increment each tick, and once `attempts >= MAX_TELEGRAM_INIT_ATTEMPTS` (or once `tg?.BackButton` is detected and attached), `clearInterval(telegramInitInterval)` and set `telegramInitInterval = null`.
   - Keep lazy detection within 200ms working so the existing `'handles lazy loading of Telegram WebApp BackButton via polling'` test passes.

2. **Implement real per-instance cleanup in `useBackButton()`**:
   - Track handlers registered through a composable instance (e.g. a `const instanceHandlers = new Set<BackHandler>()` per `useBackButton()` call) and return instance-scoped `{ pushBackState, popBackState, clearBackStack }` wrappers:
     - `instancePushBackState(onBack)` tracks `onBack` in `instanceHandlers` and delegates to module `pushBackState(onBack)`.
     - `instancePopBackState()` pops and removes the popped handler from `instanceHandlers` cleanly.
     - `instanceClearBackStack()` removes only `instanceHandlers` or delegates cleanly (Wait: inspect whether any caller expects `clearBackStack()` from `useBackButton()` to clear the stack; if `clearBackStack()` removes `instanceHandlers` from `backStack` AND updates `Telegram?.WebApp?.BackButton`, check all callers of `useBackButton()` first with grep!).
     - In `onUnmounted()`, remove any remaining handlers belonging to `instanceHandlers` from `backStack` (iterate/splice without touching other active components' handlers!) and call `updateTelegramBackButton()`.
   - Preserve all named module-level exports (`pushBackState`, `popBackState`, `popBackStateAfterHistory`, `discardBackState`, `clearBackStack`, `useBackButton`) so existing callers and tests stay intact.

3. **Add unit tests in `src/composables/useBackButton.test.ts`**:
   - Test that when `window.Telegram` never loads, polling stops cleanly after ~2000ms (use fake timers, advance 5000ms, verify `setInterval` callback stops firing).
   - Test that unmounting a component using `useBackButton()` cleans up ONLY handlers pushed by that instance while leaving another active component's or module-level handler intact on `backStack`.

---

## Deliverable 2 — Refactor `src/views/AdminView.vue`, Delete `AdminPanel.{vue,test.ts}`, Update `AdminView.test.ts`

Read `src/views/AdminView.vue` and `src/views/AdminView.test.ts` completely before editing.

1. **Delete dead `AdminPanel`**:
   - Delete `src/components/AdminPanel.vue` and `src/components/AdminPanel.test.ts`.
   - Note: `/admin` redirects to `/operations` in `src/router/index.ts`. Remove `AdminPanel` import and the `v-if="currentSection === 'menu'"` `<AdminPanel>` template branch from `src/views/AdminView.vue`.
   - If `AdminView.vue` ever receives an unmapped/menu state or a section the current user cannot access (e.g., `settings` or `admin_messages` for a non-super-admin), redirect via `void router.replace({ name: 'operations' })` (instead of `{ name: 'admin' }`) and do not render any stale `AdminPanel` menu. Keep rendering cleanly guarded while redirecting.

2. **Eliminate `useBackButton` double-pushing in `AdminView.vue`**:
   - Remove the `import { pushBackState, popBackState, clearBackStack } from '../composables/useBackButton'` import and ALL `pushBackState`, `popBackState`, and `clearBackStack` calls in `AdminView.vue`. Vue Router owns route-level navigation history.
   - Use `useSafeBack({ name: 'operations' })` from `'../composables/useSafeBack'` for returning from top-level L2 admin sub-routes (`admin-invitations`, `admin-channels`, `admin-users`, `admin-commodities`, `admin-messages`, `admin-system`):
     - When `isUserDirectoryProfileSubview.value` is true (`admin-user-profile`, L3): `handleAdminSubviewReturn()` must call `captureUserDirectoryScroll(false)`, `queueUserDirectoryScrollRestore()`, `cancelRouteUserProfileRequest()`, reset `selectedUserForProfile` & `routeUserProfileError`, and `void router.push({ name: 'admin-users', query: buildUserDirectoryRouteQuery() })`.
     - Otherwise (all other admin sub-routes, L2): `handleAdminSubviewReturn()` calls `cancelRouteUserProfileRequest()`, `clearUserDirectoryScrollRestore()`, resets state, and calls `goBack()` from `useSafeBack({ name: 'operations' })`.
   - Preserve `adminSubviewReturnLabel` (`'بازگشت به فهرست کاربران'` for `user_profile`, `'بازگشت به پنل مدیریت'` for L2 admin sub-routes) so existing E2E and stage8 acceptance descriptors stay compatible.

3. **Upgrade `AdminView.vue` chrome to unified Gold M3**:
   - Replace the raw `.admin-subview-nav` wrapper (`<div class="admin-subview-nav"><AppBackButton ... /><h1 class="admin-subview-title">...</h1></div>`) with `<AppTopBar :title="currentSectionMeta.title" sticky>`:
     - Place `<AppBackButton class="admin-subview-return" :label="adminSubviewReturnLabel" @click="handleAdminSubviewReturn" />` inside the `#leading` slot of `<AppTopBar>`.
     - Note: `AppTopBar` already renders a single `<h1>` with `:title`, so do NOT render a second `<h1>` inside `AdminView.vue`!
   - Remove `<transition name="fade" mode="out-in">` around the dynamic subview body and delete `.fade-enter-active`, `.fade-leave-active`, `.fade-enter-from`, `.fade-leave-to` from `<style scoped>`.
   - Upgrade `AdminView.vue` `<style scoped>` exclusively to unified M3 tokens (`--md-sys-*`, `--md-ext-*`, `--ds-*`), ensuring clean full-bleed / `surface` integration and `min-inline-size: 0` so neither desktop nor 390px mobile overflows.
   - Preserve ALL route user profile fetching (`loadRouteUserProfile`, request cancellation, error retry `.admin-route-profile-error`), `UserManager` scroll restoration (`captureUserDirectoryScroll`, `restoreUserDirectoryScroll`, `handleUserDirectorySettled`, `handleUserDirectoryQueryChange`), and `handleOpenPublicProfile` behavior!

4. **Update `src/views/AdminView.test.ts`**:
   - Remove the stale `AdminPanel` and `pushBackState`/`popBackState`/`clearBackStack` assertions and instead mock `useRouter().back` / history (`window.history.state.back`) cleanly as needed for `useSafeBack`.
   - Keep and verify ALL core behavioral tests: native sub-route rendering (`admin-invitations`, `admin-channels`, `admin-users`, `admin-user-profile`, `admin-commodities`, `admin-messages`, `admin-system`), `AppTopBar` single `<h1>`, `.admin-subview-return` returning to `operations` via `useSafeBack` or to `admin-users` from `user_profile`, unauthorized/unmapped section redirecting via `router.replace({ name: 'operations' })`, user directory query sync & scroll restoration, profile abort/cancellation, retry state, and public profile navigation.

---

## Deliverable 3 — Clean & M3-Upgrade `src/components/UserProfile.vue` (+ `UserProfile.test.ts`)

Read `src/components/UserProfile.vue` (especially L1–600, L1140–2283) and `src/components/UserProfile.test.ts` before editing.

1. **Remove debug logs & Escape trap**:
   - Delete ALL 7 `console.log(...)` calls (lines ~432, 515, 516, 532, 544, 548, 562).
   - Remove `:close-on-escape="false"` from BOTH date picker `<AppResponsiveDialog>` modals (`showBlockDateModal` and `showLimitDateModal`) so Escape closes them cleanly (WCAG 2.2 AA). You may also allow closing via close button or backdrop unless explicit close-prevention is required by a test — check `UserProfile.test.ts` first!
   - Keep `arrow-key-navigation` on both `<JalaliDatePicker>` instances.
   - Keep zero `HelpPopover` calls.

2. **Preserve test & E2E selectors**:
   - Keep `.admin-user-profile`, `.profile-details`, `.detail-item`, `.back-btn` ("بازگشت به لیست" and settings "بازگشت"), `.settings-btn`, `.delete-btn`, `.sessions-config-box`, `.admin-sensitive-readonly`, `.edit-section`, `.form-select`, `.save-btn`, `.cancel-btn`, `.duration-list`, `.duration-btn`, `.limitations-form`, `.custom-date-trigger`, `.integrated-footer`, `.native-time-picker`, and `panel-class="modal-content"` intact so every test in `src/components/UserProfile.test.ts` and `e2e/customer-owner-flow.spec.ts` passes cleanly!
   - Note: `e2e/customer-owner-flow.spec.ts:1160` clicks `adminProfile.getByRole('button', { name: 'بازگشت به لیست کاربران', exact: true })` inside `.admin-user-profile`, so keep `<ProfileIdentityHeader :hide-back-button="!isAdminView" ...>` intact in `UserProfile.vue`.

3. **Eliminate unscoped `<style>` & `modal-overlay` override**:
   - Remove `backdrop-class="modal-overlay"` and `backdrop-class="modal-overlay date-modal-overlay"` from all 4 `<AppResponsiveDialog>` usages in `UserProfile.vue` so they inherit the unified M3 backdrop from `src/styles/m3/overlays.css`. Also remove `'src/components/UserProfile.vue'` from `modalOverlayAllowlist` in `frontend/scripts/check-ui-ux-guards.mjs` if no `*modal-overlay` string remains in `UserProfile.vue` (verify `npm run guard:ui`).
   - Remove `panel-class="modal-content date-modal-content"` and `body-class="date-modal-body"` hardcoded `#fff` / `#333` header overrides; keep `panel-class="modal-content"` (used by `UserProfile.test.ts`).
   - Delete the ENTIRE unscoped `<style>` block (L1741–1938)! Remember Vue `<Teleport to="body">` attaches `UserProfile`'s scope ID to the root nodes placed inside `<AppResponsiveDialog>` slots (`<div class="date-picker-wrapper">`, `<div class="native-time-picker">`, `<div class="integrated-footer ds-native-actions ds-native-actions--split">`). Put their M3-tokenized styles (`.integrated-footer`, `.native-time-picker`, `.date-picker-wrapper`, `.date-picker-wrapper :deep(.vpd-container)`, `.date-picker-wrapper :deep(.vpd-wrapper)`, `.date-picker-wrapper :deep(.vpd-actions)`, `.date-picker-wrapper :deep(.vpd-main)`, `.date-picker-wrapper :deep(.vpd-days)`, `.date-picker-wrapper :deep(.vpd-input-group)`, `.custom-date-trigger`, etc.) inside `<style scoped>` using `--md-sys-*` / `--md-ext-*` tokens so Dark Mode & Light Mode both render with >=4.5:1 AA contrast and NO global CSS leaks!
   - Add `inputmode="numeric"` on numeric inputs (max concurrent sessions, max blocked users, limitations inputs) and polish `.admin-user-profile` cards, detail rows, action rows, and status colors (`isRestricted` danger token instead of bare `.text-red`) using unified Gold M3 tonal tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-outline-variant`, `--md-sys-color-error`, `--md-sys-shape-corner-large`).

---

## Deliverable 4 — M3 Upgrade for `UserManager.vue`, `CreateInvitationView.vue`, and `CommodityManager.vue`

Read each component and its unit test (`UserManager.test.ts`, `CreateInvitationView.test.ts`, `CommodityManager.test.ts`) before editing.

1. **`src/components/UserManager.vue`**:
   - Upgrade surfaces, avatars, role/relation badges, stale/refresh notices, flagged-user summary rows, and focus rings to unified Gold M3 (`--md-sys-*`, `--md-ext-*`) with verified Light + Dark AA contrast.
   - Add `inputmode="search"` on `#user-directory-search` and ensure all interactive buttons/rows (`AppButton`, `.user-flag-resolve`, `.user-item`) maintain >=48px minimum touch target height (`48px` / `3rem`) on touch viewports.
   - Preserve ALL selectors used by tests/E2E: `.user-directory-tabs`, `.user-search-form`, `#user-directory-search`, `.user-search-submit`, `.user-search-clear`, `.users-list`, `.users-list-item`, `.user-item`, `.role-badge`, `AppFilterChips`, `AppInsetGroup`, and `<AppEmptyState ... role="status">`.

2. **`src/components/CreateInvitationView.vue`**:
   - Upgrade the form card (`surface-container-low` + `outline-variant`), generated invitation links card (`primary-container` / `secondary-container` or elevated tonal card), SMS status box, and pending invitations section/rows to unified Gold M3 tokens (`--md-sys-*`, `--md-ext-*`) with verified Light + Dark AA contrast and >=48px touch targets on buttons.
   - Add `inputmode="tel"` to `#mobile_number` `<AppInput>`.
   - Preserve ALL selectors & semantics: `#account_name`, `#mobile_number`, `#role`, `.invitation-form`, `.success-box`, `.pending-section` (`aria-labelledby="pending-invitations-title"`), `.pending-list`, `.pending-row`, `.delete-pending-btn`, `AppConfirmDialog`, and `<AppEmptyState ... role="status">`.

3. **`src/components/CommodityManager.vue`**:
   - **RTL Forward Chevron Fix**: Replace `ArrowRight` with `ChevronLeft` (`<ChevronLeft :size="18" aria-hidden="true" />`) on commodity list items (line ~672) and update icon imports (`lucide-vue-next`).
   - **>=48px Touch Targets on Alias Actions**: Replace or resize `.commodity-icon-control` (currently 36×36px `2.25rem`!) to `min-inline-size: 48px; min-block-size: 48px;` (or use `<AppIconButton size="md">` without shrinking CSS) with unified M3 tonal hover/focus states (`surface-container-highest` / `error-container`).
   - **Client-Side Commodity Search Filter**: Add a clean M3 search `<AppInput>` (e.g. `id="commodity-directory-search"`, `type="search"`, `inputmode="search"`, placeholder `"جستجوی کالا یا نام مستعار..."` with an accessible clear button when non-empty) inside the list card above the list so admins with many commodities can filter quickly by commodity `name` or any `alias.alias`!
     - Filter strictly client-side via a `computed` `filteredCommodities` — do NOT add a duplicate `<AppEmptyState>`! Reuse the existing single `<AppEmptyState v-else-if="hasLoadedList && filteredCommodities.length === 0" :title="commodities.length === 0 ? 'هنوز کالایی ثبت نشده است' : 'کالایی مطابق جستجو یافت نشد'" role="status">` (showing `"افزودن کالای جدید"` action when `commodities.length === 0`, or `"پاک کردن جستجو"` when search filtered everything out) so `stage7EmptyStateOptIns` stays exact at `19`!
   - Upgrade all feedback banners (`.commodity-feedback--success` / `--error`), cards, locked-Imam hint, and form footers to unified Gold M3 (`--md-sys-*`, `--md-ext-*`) with Dark + Light AA contrast.
   - Preserve `.commodity-back-control`, `.list-item-btn`, `.alias-item`, `AppConfirmDialog`, and all `CommodityManager.test.ts` & `AppPrimitives.test.ts` contracts.

---

## Verification (Mandatory Before Finishing)

Run all 4 gates from `/root/trading-bot/wt-m3-unification/frontend` and report exact observed pass/fail outputs:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH" npm run guard:ui
PATH="/root/.local/share/node-m3/bin:$PATH" npm run test:unit:run
PATH="/root/.local/share/node-m3/bin:$PATH" npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage7a PATH="/root/.local/share/node-m3/bin:$PATH" npm run build
```

Reminder: **DO NOT commit**. Leave changes cleanly in the working tree for Gemini forensic review.
