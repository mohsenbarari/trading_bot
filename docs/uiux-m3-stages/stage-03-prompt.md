# Stage 3 Prompt (Cline-Pass): Adaptive M3 Navigation Shell, Directional Route Transitions & Global Overlays

## Context & Workspace
- Working directory: `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
- Node toolchain: Always prepend `PATH="/root/.local/share/node-m3/bin:$PATH"` for every `npm` / `npx` / `node` command.
- Goal: Implement **Stage 3** of `docs/NATIVE_MATERIAL3_UIUX_MASTER_PLAN.md` — upgrade the top-level navigation shell (`router/index.ts`, `BottomNav.vue`, `App.vue`), wire RTL-aware M3 directional route transitions (`useRouteTransition` + `m3/motion.css`), update the Stage 4 shared-dependency & Playwright stability guards cleanly, and unify all global overlays (`OvertimeApprovalModal.vue`, `SessionApprovalModal.vue`, `AppToasts.vue`, `PWAInstallOverlay.vue`) onto Material Design 3 tokens and working non-scoped Teleport styles.

## Strict Boundaries (DO NOT TOUCH)
Do NOT modify:
- `/root/trading-bot/trading_bot` (`main`) or any backend/Docker/env files.
- `frontend/src/views/DashboardView.vue` (Stage 4) or `frontend/src/views/MarketView.vue` + Market 20 files + `AppFilterChips.vue` (Stage 10).
- `frontend/src/components/ChatView.vue` + `frontend/src/components/chat/**` + Messenger 85 files (Stage 9).
- `frontend/src/components/AdminMessagesView.vue`, `frontend/src/components/TradingSettings.vue` (Stage 7).
- `package-lock.json`.

---

## Exact Tasks

### 1. Add `routeDepth` Metadata to `frontend/src/router/index.ts`
Update `routeMeta(name: string, access: Record<string, boolean> = {}, routeDepth = 1)` so every route record carries `meta.routeDepth`:
- `routeDepth: 1` (Top-level destinations & public entry): `home`, `login`, `market`, `operations`, `account`, `messenger`, `invite-landing`, `web-register`, `system-recovery`.
- `routeDepth: 2` (Secondary hubs / sub-screens): `setup-password`, `operations-customers`, `operations-accountants`, `account-security`, `account-storage`, `account-notifications`, `public-profile`, `profile`, `settings`, `admin`, `admin-invitations`, `admin-channels`, `admin-users`, `admin-commodities`, `admin-messages`, `admin-system`, `notifications`, `share-receive`.
- `routeDepth: 3` (Detail pages): `operations-customers-detail`, `operations-accountants-detail`, `admin-user-profile`.
Keep all existing `uiShellClass`, `uiV2Scope`, `uiRouteTestId`, and access flags identical.

### 2. Harden `useRouteTransition` & Polish `m3/motion.css`
- **`frontend/src/composables/useRouteTransition.ts`**:
  - Inside `useRouteTransition`, guard `typeof router?.afterEach === 'function'` before calling `router.afterEach(...)` so unit tests that mock `useRouter()` without `afterEach` (e.g., `App.test.ts`) never throw.
  - When `typeof router?.afterEach !== 'function'`, also watch `() => [route?.path, (route?.meta as RouteTransitionMeta | undefined)?.routeDepth]` (with previous meta snapshot) so reactive route mocks still compute push/pop/tab transitions accurately! Keep `useRouteTransition.test.ts` green and add a test for a router mock without `afterEach`.
- **`frontend/src/styles/m3/motion.css`**:
  - Set `.m3-route-tab-leave-active`, `.m3-route-push-leave-active`, and `.m3-route-pop-leave-active` duration to `var(--md-sys-motion-duration-short3)` (`150ms`) with `var(--md-sys-motion-easing-emphasized-accelerate)` while keeping `-enter-active` at `var(--md-sys-motion-duration-medium2)` (`300ms`, or `medium1` `250ms` for push/pop) with `var(--md-sys-motion-easing-emphasized-decelerate)`. This pairs cleanly with `<Transition mode="out-in">` for zero layout jump and snappy mobile latency.
  - Ensure `@media (prefers-reduced-motion: reduce)` still passes `design-system-m3-guard.mjs`.

### 3. Upgrade `frontend/src/components/BottomNav.vue` (Adaptive M3 Nav Bar + Desktop Rail)
Keep existing test/contract hooks intact (`.bottom-nav-wrapper`, `.bottom-nav-bar`, `.nav-item`, `.nav-icon-wrap`, `.nav-label`, `.icon-active`, `.ui-v2-bottom-nav*`, `.nav-unread-badge`, `.fab-container`, `.fab-btn`, `.fab-nav`, `.fab-item`, `.fab-unread-badge`) while upgrading to adaptive M3:
1. **Fix `P1-3` (Operations visibility for inactive non-admin owners)**:
   - Import `isAdminRole` from `../utils/currentUser`.
   - Hide `'operations'` when `(!hasResolvedUser.value || isAccountant.value || isCustomer.value || (isInactiveAccount.value && !isAdminRole(currentUserSummary.value?.role)))`.
2. **Fix `P1-7` (`public-profile` mapping)**:
   - Remove `'public-profile'` from `account`'s `routeNames` so visiting `/users/:id` does not falsely highlight the `حساب` tab.
3. **Add `v-ripple` and `appUnreadCount` badge**:
   - Apply `v-ripple` on interactive `<router-link>` `.nav-item` and `.fab-item` elements (and `.fab-btn`).
   - Show an unread dot / compact count badge (`nav-app-unread-badge` / `.fab-app-unread-badge`) on `حساب` (`item.name === 'account'`) whenever `notificationStore.appUnreadCount > 0`.
   - Keep `chatUnreadCount` + `@` mention badge on `پیام‌رسان`; replace hardcoded `#7c3aed` with `var(--md-sys-color-tertiary)` / `var(--md-sys-color-on-tertiary)` tokens.
4. **Adaptive Layout (`< 1024px` M3 Navigation Bar; `>= 1024px` RTL M3 Navigation Rail)**:
   - On `< 1024px`: `.bottom-nav-bar` is fixed at the bottom (`min-height: var(--md-sys-nav-bar-height, 80px)`, `padding-bottom: calc(0.35rem + var(--ds-safe-area-bottom, 0px))`), tonal surface `var(--md-sys-color-surface-container)`, hairline `border-top: 1px solid var(--md-sys-color-outline-variant)`. Active item `.nav-icon-wrap.icon-active` renders a `64px × 32px` M3 pill (`border-radius: var(--md-sys-shape-corner-full)`, `background: var(--md-sys-color-secondary-container)`, `color: var(--md-sys-color-on-secondary-container)`).
   - On `@media (min-width: 1024px)`: `.bottom-nav-wrapper` becomes a right-side RTL Navigation Rail (`top: 0; bottom: 0; inset-inline-start: 0; inset-inline-end: auto; width: var(--md-sys-nav-rail-width, 88px);`), `.bottom-nav-bar` stacks vertically (`flex-direction: column; justify-content: flex-start; padding-top: 1.5rem; gap: 0.75rem; height: 100%; background: var(--md-sys-color-surface-container-low); border-top: 0; border-inline-end: 1px solid var(--md-sys-color-outline-variant);`), and active pill is `56px × 32px`.
   - Keep every `.nav-item` >= `48px × 48px`, add `:focus-visible` ring (`2px solid var(--md-sys-color-primary)`), and remove all raw Tailwind hexes/rgba literals so Dark Mode adapts automatically.
   - Keep the draggable Market FAB behavior (`clampFabPoint`, `localStorage['fab_position']`, mouse/touch drag, placement flip) 100% intact, styling `.fab-btn` and `.fab-nav` with `--md-sys-color-surface-container-high`, `--md-sys-color-primary-container` when open, `--md-sys-elevation-level3`, and `--md-sys-z-fab`.
5. **Update `frontend/src/components/BottomNav.test.ts`**:
   - Update the inactive non-admin test (`'عادی'` inactive) to assert `عملیات` is hidden, add a test confirming inactive `'مدیر ارشد'` retains `عملیات`, add a test confirming `'public-profile'` does NOT mark `حساب` active, and add a test confirming `notificationStore.appUnreadCount > 0` renders an unread indicator on `حساب`.

### 4. Upgrade `frontend/src/App.vue`, Tokens, Guard & E2E Contract
1. **Nav clearance CSS variables** (`frontend/src/assets/main.css`):
   - Define `--md-sys-nav-bar-height: 80px;` and `--md-sys-nav-rail-width: 88px;` in `:root` (and update `--ds-bottom-nav-height: var(--md-sys-nav-bar-height);` so existing legacy pages reading `--ds-bottom-nav-height` stay aligned).
2. **`frontend/src/App.vue`**:
   - Wire `const { transitionName: m3RouteTransitionName } = useRouteTransition()` for non-protected routes:
     `const routeTransitionName = computed(() => (isProtectedLegacyShell.value ? 'fade' : m3RouteTransitionName.value))`
     Wait: keep `<Transition :name="routeTransitionName" :mode="isProtectedLegacyShell ? undefined : 'out-in'">` (or `<transition :name="routeTransitionName" mode="out-in">` when non-legacy, and test `TransitionStub` cleanly). Keep `AppDesignSystemScope` and `.app-route--persian-typography` / `reducedMotionRouteClass` intact on route vnodes so typography & reduced-motion boundary tests keep passing cleanly.
   - Remove the duplicate cold-boot spinner (`<div v-if="!isFirstRouteReady" ...animate-spin...>`) because `index.html` `#boot-loader` already renders until `data-app-mounted="1"`! Replace with `<div v-if="!isFirstRouteReady" class="app-boot-placeholder" aria-hidden="true"></div>`.
   - Unify the connecting banner onto clean M3 tonal warning styling (`.ui-v2-connection-banner.app-connection-banner` using `var(--md-ext-color-warning-container)` / `var(--md-ext-color-on-warning-container)`, `padding-top: var(--ds-safe-area-top, 0px)`, M3 SVG spinner disabled under `prefers-reduced-motion: reduce`; keep legacy branch text for `isProtectedLegacyShell` only if needed or unify banner styling cleanly). Note: keep `.ui-v2-connection-banner` text `'ارتباط در حال بازیابی است…'` and `isProtectedLegacyShell` text `'در حال اتصال...'` if `App.test.ts` checks them, or update cleanly in Stage 3. Keeping both `v-if`/`v-else-if` branches with clean M3 warning surface tokens on `.ui-v2-connection-banner` + safe-area top is super safe!
   - Fix `shouldReserveDailyNavigation`: exclude BOTH `'messenger'` AND `'market'` (`route.name !== 'messenger' && route.name !== 'market' && ...`) so `/market` gets `.app-route-scroll--no-daily-nav` instead of wasting unused bottom scroll space!
   - Fix `P1-8` (single bottom-clearance layer):
     - In `App.vue` `<style>`, give `.app-route-scroll:not(.app-route-scroll--no-daily-nav)` on mobile (`< 1024px`) `padding-bottom: calc(var(--md-sys-nav-bar-height, 80px) + var(--ds-safe-area-bottom, 0px));` and `scroll-padding-bottom: calc(var(--md-sys-nav-bar-height, 80px) + var(--ds-safe-area-bottom, 0px));`.
     - On `@media (min-width: 1024px)`, give `.app-route-scroll:not(.app-route-scroll--no-daily-nav)` `padding-bottom: 0; scroll-padding-bottom: var(--ds-safe-area-bottom, 0px); padding-inline-start: var(--md-sys-nav-rail-width, 88px);`.
     - Remove redundant `padding-block-end: 2rem;` from `.app-route-v2-scope`.
   - Also keep `m3-route-*` reduced-motion behavior cleanly in `m3/motion.css` (plus keep `.app-reduced-motion-route.fade-enter-active` rule if legacy routes need it while never using bare `.fade-enter-active` in reduced motion).
3. **Update Guard (`frontend/scripts/lib/stage4-protected-surface-guard.mjs` + `frontend/scripts/stage4-protected-surface-guard.test.mjs`)**:
   - Update `assertStage4SharedDependencyIsolation(sources)` cleanly to verify the Stage 3 `App.vue` contract: `useRouteTransition` is wired, `isProtectedLegacyShell.value ? 'fade' : m3RouteTransitionName.value` (protecting `'market'` & `'messenger'` legacy fade isolation while enabling directional M3 transitions + reduced-motion collapse via `useRouteTransition` on all non-legacy routes), `assertNoBareFadeReducedMotion` still passes for `App.vue` & `main.css`, and `JalaliDatePicker` + `AppEmptyState` checks remain 100% unchanged. Update the corresponding test cases in `stage4-protected-surface-guard.test.mjs`.
4. **Update E2E visual settle blocker list (`frontend/e2e/helpers/nativeAppV2Contract.ts`)**:
   - Add `.m3-route-tab-enter-active`, `.m3-route-tab-leave-active`, `.m3-route-push-enter-active`, `.m3-route-push-leave-active`, `.m3-route-pop-enter-active`, `.m3-route-pop-leave-active` to `VISUAL_SETTLE_BLOCKERS`, and add `.m3-route-tab-leave-active, .m3-route-tab-leave-to, .m3-route-push-leave-active, .m3-route-push-leave-to, .m3-route-pop-leave-active, .m3-route-pop-leave-to` to `outgoing` in `waitForVisualStability`.
5. **Update `frontend/src/App.test.ts`**:
   - Assert `.app-boot-placeholder` renders (and no duplicate `.animate-spin`) while `!isFirstRouteReady`.
   - Assert directional M3 transition names (`m3-route-tab`, `m3-route-push`, `m3-route-pop`) on non-legacy routes and `'fade'` on `protected-legacy` routes (`market`, `messenger`).
   - Assert `/market` has `app-route-scroll--no-daily-nav` while still rendering `AuthenticatedShell` (without daily nav bar, since Market uses draggable FAB).

### 5. Fix & Unify Global Overlays (`P0-2`, `P0-6`, Toast/Snackbar, PWA Install)
1. **`frontend/src/components/OvertimeApprovalModal.vue` (`P0-2`)**:
   - Move styles targeting Teleported `AppBottomSheet` props (`overtime-owner-layer`, `overtime-owner-sheet`, `overtime-owner-body`, `overtime-owner-actions`) into an UNSCOPED `<style>` block so `z-index: var(--md-sys-z-overtime)` and the 2-column `.overtime-owner-actions` grid actually apply to the Teleported DOM!
   - Style icon badge, offer summary box, quantity text, countdown (`tabular-nums`), error text, and `.overtime-requester-banner` / `.overtime-requester-card` using pure M3 tokens (`--md-sys-color-primary-container` / `--md-sys-color-on-primary-container`, `--md-sys-color-surface-container`, `--md-sys-color-inverse-surface` / `--md-sys-color-inverse-on-surface`, `--md-sys-elevation-level3`, `--md-sys-z-overtime`), with `bottom: calc(5.25rem + var(--ds-safe-area-bottom, 0px))` so it clears composers cleanly. Preserve all `useOvertimeApprovalRuntime` and `offerOvertimeCopy` bindings.
2. **`frontend/src/components/SessionApprovalModal.vue` (`P0-6`)**:
   - Remove the `<Teleport v-if="!v2Portal">` legacy Tailwind branch completely!
   - Always render the single unified M3 `AppBottomSheet` (`:open="showModal"`) and always call `setSecurityLayerActive(SECURITY_LAYER_ID, Boolean(active))` regardless of `v2Portal` (fixes missing security layer / legacy modal on `/market`). Keep `v2Portal` prop as an optional no-op/passthrough (`backdropAttrs` defaulting to M3 portal scope) only if `AppAuthenticatedShell` passes it, so existing callers don't break.
   - Move Teleported prop styles (`session-approval-layer` with `z-index: var(--md-sys-z-security)`, `session-approval-sheet`, `session-approval-header`, `session-approval-body`, `session-approval-actions*`) into an UNSCOPED `<style>` block so they actually apply!
   - Fix the broken white title (`title-class="text-white"` on a light sheet): use `var(--md-sys-color-on-surface)` on surface-container-high with a clean M3 primary-container security emblem. Keep `show-close="false"`, `close-on-backdrop="false"`, `close-on-escape="false"`, focus trap, `aria-modal`, and dual `aria-describedby`.
   - Update `frontend/src/components/SessionApprovalModal.test.ts` to verify unified M3 dialog regardless of `v2Portal`, forced-choice keyboard/Escape rules, and unscoped classes.
3. **`frontend/src/components/AppToasts.vue`**:
   - Restyle floating toasts onto M3 Snackbar/Banner surfaces: `top: calc(1rem + var(--ds-safe-area-top, 0px))`, `z-index: var(--md-sys-z-snackbar)` (`ui-v2-toast-layer` class preserved), `48×48px` close button (`type="button"`, `aria-label="بستن اعلان"`, using M3 `v-ripple` and high-contrast `currentColor`), always pause/block on `isSecurityLayerActive` (`toastLayerBlocked = computed(() => isSecurityLayerActive.value)`), RTL-clean swipe-to-dismiss, and M3 motion transitions disabled cleanly under reduced motion.
   - Update `frontend/src/components/AppToasts.test.ts` cleanly.
4. **`frontend/src/components/PWAInstallOverlay.vue`**:
   - Fix the duplicate iOS guide string: use distinct concise `:description` (`'برای افزودن نسخه وب روی آیفون، دکمه راهنما را بزنید.'` when iOS & `!showIosGuide`, `'مراحل نصب در سافاری:'` when `showIosGuide`) and keep step-by-step `'در سافاری دکمه اشتراک را بزنید و «افزودن به صفحه اصلی» را انتخاب کنید.'` only in `<p v-if="isIOS && showIosGuide" class="pwa-install-guide">`.
   - Move `.pwa-install-layer`, `.pwa-install-sheet`, `.pwa-install-body`, `.pwa-install-actions` out of `<style scoped>` into an unscoped `<style>` block so the Teleported 2-column button grid actually renders.
   - Ensure `.pwa-install-icon` and `.pwa-install-guide` use M3 tokens (`var(--md-sys-color-surface-container)`, `var(--md-sys-color-on-surface)`). Preserve `PWAInstallOverlay.test.ts`.

---

## Verification Gate (MUST pass before finishing)
Run inside `/root/trading-bot/wt-m3-unification/frontend` with `PATH="/root/.local/share/node-m3/bin:$PATH"`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage3 npm run build`
5. `git status` — confirm NO forbidden files (`DashboardView.vue`, `MarketView.vue`, Messenger components, `AdminMessagesView.vue`, `TradingSettings.vue`, `package-lock.json`) were modified.
