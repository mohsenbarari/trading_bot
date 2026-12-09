# Master Plan: Unified Native Material Design 3 (Gold M3) & Information Architecture Overhaul

**Target Branch:** `feat/native-m3-unification`  
**Execution Engine:** Cline CLI (`--provider cline-pass --model cline-pass/deepseek-v4.1-flash-1017`, zero usage billing) via `scripts/run_cline_task.py`  
**Architecture, Forensic Audit & Gate Ownership:** Gemini  
**Last Updated:** 2026-12-09

---

## 1. Executive Summary & Forensic Diagnosis

A complete forensic audit of the Vue 3 + TypeScript PWA (`151` `.vue` files, `30` routes, `7` CSS stylesheets, `5` UI guard suites, and `e2e/` acceptance specs) identified four structural causes preventing the app from delivering a cohesive, native Android/iOS Material Design 3 experience:

1. **Four Competing Visual Dialects & `324` Fragmented CSS Tokens**:
   - **iOS Grouped-List (`--ds-native-*` in `src/assets/main.css`)**: `#f2f2f7` canvas, frosted `BottomNav`, `box-shadow: none` hairlines.
   - **Opt-In Figma Design System V2 (`--ui-v2-*` in `src/styles/design-system-v2.*.css`)**: `#f4f7fa` slate canvas, deep navy ink, `1px #8091a3` borders, opaque `#f4f7fa` modal backdrops, and `1,088` LOC of one-off `stage5-*.css` patches.
   - **Orphaned Tailwind v4 + Legacy Amber Gradients**: `tailwind.config.js` is never loaded under Tailwind v4 (`@theme` in `main.css` is commented out), while raw Tailwind classes (`bg-amber-500`, `from-red-500`, `shadow-lg`) leak across `App.vue`, `SessionApprovalModal.vue`, and Market overlays.
   - **Messenger Custom Tokens (`--messenger-*` in `src/styles/messenger-design-tokens.css`)**: `51` tokens plus `317` standalone hex literals and `359` `rgba()` literals scoped to `.messenger-page`, causing every `<Teleport to="body">` modal to lose its tokens and reduced-motion rules.
2. **Three-Way Route Scoping Fragmentation (`src/router/uiRouteContract.ts`)**:
   - `10` routes run `v2Scope: 'route'`, `16` run `v2Scope: 'section'`, and `4` (`market`, `messenger`, `admin-channels`, `share-receive`) run `v2Scope: 'off'`. Even `SettingsView.vue` renders under different design systems depending on route (`/account/security` vs. `/settings`), while `/admin/*` declares `section` scope without ever mounting `AppDesignSystemScope`.
3. **Zero Native Motion, Gesture, or Adaptive Shell Physics**:
   - `App.vue` uses simultaneous opacity `fade` (`200ms`) without `mode="out-in"` or RTL directional push/pop navigation.
   - Overlays (`AppBottomSheet`, `AppResponsiveDialog`, `AppConfirmDialog`, `AppActionOverflow`, `HelpPopover`, `JalaliDatePicker`) mount/unmount with zero `<Transition>` and zero drag-to-dismiss physics.
   - `v-ripple` (`src/directives/ripple.ts`) is unused outside `chat/`, handles only `mousedown`, and lacks cleanup/reduced-motion handling.
   - Desktop viewports (`1440px`) stretch a mobile bottom tab bar; Dark Mode and dynamic `<meta name="theme-color">` are absent; `index.html` sets `maximum-scale=1.0, user-scalable=no` (WCAG 2.2 AA failure).
4. **Verified Defects & Dead Code**:
   - `21` confirmed production defects (`P0-1`..`P0-8`, `P1-1`..`P1-8`, `P2-1`..`P2-5`), including DOM XSS in `ChatSearchGlobalList.vue`, broken z-index stacking in `OvertimeApprovalModal.vue` and `PublicProfile.vue`/`UserProfile.vue`, currency unit mismatch (`ریال` vs. `تومان`), infinite back-button loop on `/account`, unreachable `ساخت کانال` in `/operations`, unconfirmed accountant logout bypass on Home, and `~5,800+` LOC of unmounted dead modals/views (`OwnerCustomerManagerModal.vue`, `OwnerAccountantManagerModal.vue`, `ProfileView.vue`, `PublicProfileView.vue`, `CircleTimer.vue`, `LocationViewerModal.vue`, `ChatSkeleton.vue`, `ConversationSkeleton.vue`, `ChatEmptyState.vue`).

---

## 2. Locked Owner Decisions & Domain Mandates

- **D1 — Full Market Visual M3 Harmonization (Frozen Trading Contracts + Card Density Mandate)**:
  - Harmonize `/market` (`20` files + Home Market Hero + `AppFilterChips` + `OvertimeApprovalModal`) onto unified Gold M3 visuals in Stage 10 while keeping 100% of trading logic, 2-tap confirm, zero-origin overtime meter, silent first-page replace, Settings-only overtime preference, buy/sell/settlement semantics, and E2E selectors intact.
  - **Owner Market Card Density & Graphics Mandate**: Offer card vertical height and spacing MUST hit the exact balanced sweet spot — neither cluttered/cramped nor bloated with dead whitespace — so **~4–5 active offer cards** remain cleanly visible on a `390×844` mobile viewport, paired with high-craft dynamic M3 graphics, crisp elevation, fluid meter/sticker motion, and zero visual noise.
- **D2 — Unified Material Design 3 Guard**:
  - Supersede the frozen Stage 2–4 Figma V2 boundary guard (`check-design-system-v2-guards.mjs`) and Stage 8B 2-import lock (`check-stage8b-typography.mjs`) with `check-design-system-m3-guards.mjs`, enforcing a single M3 system across the entire app while keeping token-existence, trade-color, WCAG 2.2 AA, and Stage 3/4 behavioral guards strict and fail-closed.
- **D3 — Light + Dark Gold M3 Theme & AA Contrast Fix**:
  - Implement Light + Dark M3 schemes (`system` / `light` / `dark`), AA-safe Burnished Gold primary (`#8C5A00` / `#FFFFFF` on Light = `5.9:1`; `#F8BD48` / `#452B00` on Dark; `#FFDF9E` / `#2C1A00` tonal containers), warm neutral 5-tier tonal surface ladder, and dynamic `<meta name="theme-color">`.
- **D4 — Structural IA Overhaul & Adaptive Navigation**:
  - Merge hidden `/admin` into `/operations` (redirect `/admin` → `/operations`, restore `ساخت کانال`, share `adminAccess.ts`), strip duplicate coworkers & broken shortcuts from `/profile`, link Home avatar directly to `/profile`, consolidate confirmed Logout in `AccountHubView` obeying accountant restriction, fix L1 `/account` infinite back loop, and add a right-side RTL M3 Navigation Rail for `>= 1024px`.
- **D5 — Messenger M3 Restyle + Desktop Split-Pane**:
  - Upgrade active Messenger (`ChatView` + `components/chat/*`) in-place to Gold M3 + `>= 1024px` 2-pane split view + fix XSS, notch overlap, hidden sticky dates, broken album cancel-download, contrast, and touch targets — while keeping `messenger_ui_version = 'legacy'` default, rollback gate, REST/WS schema, upload/download queues, IndexedDB stores, permissions, and `album_id + album_index` completely frozen.

---

## 3. Complete Forensic Defect Ledger

### 3.1 P0 — Security, Data Integrity & Overlay Stacking
- **`P0-1` (`ChatSearchGlobalList.vue:49-57`)**: `highlightText()` escapes regex chars in `searchQuery` but injects unescaped `msg.content` into `v-html` (**DOM XSS**); list also has `0` top padding under the `56px` `ChatHeader`.
- **`P0-2` (`OvertimeApprovalModal.vue:42-45`)**: Passing scoped `backdrop-class="overtime-owner-layer"` / `actions-class` into Teleported `AppBottomSheet` fails to match, dropping owner overtime prompts to `z-index: 100` underneath Market modals (`1200`), requester banner (`9996`), lot suggestion (`9998`), and `AppToasts` (`9999`).
- **`P0-3` (`PublicProfile.vue:2646` + `UserProfile.vue:1865`)**: Admin modal renders at `z-index: 3000` while nested Jalali date picker inside `UserProfile` renders at `z-index: 2010` **behind** its parent.
- **`P0-4` (`PublicProfile.vue:2246`)**: Displays trade prices in **`ریال`** (Latin digits) while Dashboard and Market display **`تومان`** (`fa-IR`), violating canonical Toman contract.
- **`P0-5` (`DashboardView.vue:210-234`)**: Avatar sheet performs unconfirmed immediate logout, skips `storeLocalLogoutReceipt`, and allows accountants to log out (contradicting `SettingsView.vue:668-673`).
- **`P0-6` (`SessionApprovalModal.vue:91, 236-337`)**: Legacy `!v2Portal` branch on `/market` lacks `role="dialog"`, `aria-modal`, focus trap, Escape block, and fails to pause/inert `AppToasts` (`z-[9999]` collision).
- **`P0-7` (`AdminView.vue:825-830`)**: Does not pass `:currentUserId` to `CreateChannelView.vue`, showing `"عضو نیستید"` and disabling leave/delete/avatar/messenger actions even for the creator.
- **`P0-8` (`AppConfirmDialog.vue:46`)**: Teleports to `body` without `data-ui-system="v2-portal"`, dropping V2 confirm-dialog CSS in workspaces.

### 3.2 P1 — Information Architecture, Menus & Navigation
- **`P1-1` (`AccountHubView.vue:220-224` + `SettingsView.vue:274-276`)**: L1 `/account` renders `AppBackButton` calling `router.back()` while child routes call `router.push({ name: 'account' })`, causing an infinite back-button ping-pong loop.
- **`P1-2` (`PublicProfile.vue:605-607` + `ProfileWorkspaceView.vue:95-105`)**: `"تنظیمات کاربری"` routes to `/settings` (Offer Overtime) in `AccountHubView`, but routes to `/account/storage` (Messenger Cache Cleaner) in `/profile`.
- **`P1-3` (`PublicProfile.vue:610` + `BottomNav.vue:242-244`)**: Accountants on `/profile` and inactive owners on `BottomNav`/`OperationsView`/`Profile` see `مشتریان`/`حسابداران` links that hit `requiresOwnerAccess` and crash to 403 `SystemRecoveryView`.
- **`P1-4` (`OperationsView.vue:81-123` + `AdminPanel.vue:18-97`)**: `OperationsView` omits `ساخت کانال` (`/admin/channels`) and restricts `manage_commodities` to super-admin; `/admin` has no inbound links.
- **`P1-5` (`AdminView.vue:716-729` + `useBackButton.ts:84-86, 188-191`)**: Calling both `router.push` and `pushBackState` creates double history entries; `useBackButton` runs an eternal `100ms` `setInterval` outside Telegram and has an empty `onUnmounted()`.
- **`P1-6` (`AdminView.vue:263-278`, `CustomerWorkspaceView.vue:501-510`, `AccountantWorkspaceView.vue:404-412`)**: Unthrottled `router.replace()` on every scroll frame risks iOS Safari `SecurityError` (`100 calls / 30s`).
- **`P1-7` (`DashboardView.vue:338` + `BottomNav.vue:229`)**: `.notif-dot` has `0` CSS rules (`0×0px`), `appUnreadCount` has no nav badge, and `/users/:id` highlights the `حساب` tab.
- **`P1-8` (`AdminMessagesView.vue:44`, `TradingSettings.vue:303`, `CreateChannelView.vue:1167`)**: Blank default tab (`activePanel = null`) + hidden checkboxes (`opacity: 0`), native `confirm()`, zero confirm dialogs on destructive channel actions, stacked back buttons.

### 3.3 P2 — Accessibility, Mobile Ergonomics, Auth & Messenger
- **`P2-1` (Contrast)**: White `#fff` on amber `#f59e0b` (`2.14:1`) across Market confirm/price/inference & Messenger sent bubbles/badges/CTAs; `#fff` on `#fef3c7` (`1.1:1`) in `CreateChannelView` avatars.
- **`P2-2` (Auth)**: No `<form>`/`enterkeyhint`, no `۰-۹`/`٠-٩` normalization (`WebRegister` disables submit), `12px` inputs causing iOS auto-zoom, reload-on-OTP losing `form.mobile`, frozen `Loader2` spinner, RTL eye-toggle collision in `SetupPassword`, blank-confirm submit bug.
- **`P2-3` (Messenger)**: Unregistered `v-click-outside` (`ChatHeader`), notch overlap, hidden sticky dates, `pointer-events: none` breaking album cancel-download, drifting CSS map pin (`ChatLocationModal`), pointerup tap hazard in `ChatConversationList`, snap-back swipe-to-reply (`ChatMessageItem`), lagging drag in `AttachmentMenu`, `<48px` targets (`EmojiStickerPicker`, `ImageEditorModal`, `GalleryPreviewModal`, `ChatLightbox`, `ChatContextMenu`).
- **`P2-4` (Market)**: `60fps` `rAF` loop in `OffersList`, unhinted horizontal filter strip, `~136px` dead outer scroll padding, overtime requester banner overlapping composer, `32px` close & missing Escape on `CommodityInferenceSelectionModal`.
- **`P2-5` (Layout)**: Inverted `.ui-page--narrow` (`760px` > `.ui-page` `480px`), `350–460px` stacked bottom paddings, `136px` empty box inside `NotificationsView` card, broken `.history-filter-grid` (`span 2`), misaligned `32px` icon in `TelegramConnectPanel`.

---

## 4. Target Material Design 3 Specification & Information Architecture

### 4.1 Token Architecture (`frontend/src/styles/m3/`)
- **`tokens.css`**: `:root` Light + `:root[data-theme='dark']` + `@media (prefers-color-scheme: dark)` under `[data-theme-mode='system']`:
  - Light Primary `#8C5A00` / On-Primary `#FFFFFF` / Primary-Container `#FFDF9E` / On-Primary-Container `#2C1A00`.
  - Dark Primary `#F8BD48` / On-Primary `#452B00` / Primary-Container `#633F00` / On-Primary-Container `#FFDF9E`.
  - 5-tier warm neutral surface hierarchy (`surface`, `surface-container-lowest..highest`, `on-surface`, `on-surface-variant`, `outline`, `outline-variant`, `scrim`, `inverse-surface`, `inverse-on-surface`).
  - Domain-locked `--md-ext-trade-buy-*`, `--md-ext-trade-sell-*`, `--md-ext-settlement-cash-*`, `--md-ext-settlement-tomorrow-*`, `--md-ext-market-open-*`, `--md-ext-market-closed-*`.
  - Z-index hierarchy (`--md-sys-z-sticky: 20`, `nav: 40`, `fab: 45`, `menu: 60`, `sheet: 100`, `dialog: 120`, `overtime: 140`, `security: 160`, `snackbar: 180`).
- **`typography.css`**: Vazirmatn scale (`display`, `headline`, `title`, `body`, `label` × `large/medium/small`), `font-synthesis: none`, `tabular-nums`, `16px` input minimum.
- **`motion.css`**: Emphasized Decelerate (`cubic-bezier(0.05, 0.7, 0.1, 1.0)`), Emphasized Accelerate (`cubic-bezier(0.3, 0.0, 0.8, 0.15)`), Standard (`cubic-bezier(0.2, 0.0, 0.0, 1.0)`), directional RTL route classes, sheet/dialog/menu transitions, strict `prefers-reduced-motion: reduce` collapse (`1ms`/`none`).
- **`surfaces.css`**: Elevations `L0–L5` + `color-mix` M3 state layers (`hover 8%`, `focus 12%`, `pressed 12%`, `dragged 16%`).
- **Compatibility Bridge**: `--ds-*` in `main.css` and `--messenger-*` in `messenger-design-tokens.css` alias `--md-sys-*` / `--md-ext-*` on `:root`.

### 4.2 Role-Based Navigation & Screen Hierarchy
- **Adaptive Shell**: M3 Navigation Bar (`80px` + safe area, animated `64×32px` indicator pill) on `< 1024px`; Right-side RTL Navigation Rail (`80px`/`220px`) on `>= 1024px`.
- **Tabs**:
  - `خانه` (`/`) — Daily cockpit (TopBar avatar → `/profile`, Bell with unread count → `/account/notifications`, Hero, Today's Trades horizontal row, Coworkers disclosure, Permitted Commodities).
  - `بازار` (`/market`) — Hidden for accountants & inactive accounts.
  - `پیام‌رسان` (`/chat`) — Desktop `>= 1024px` 2-pane split view + mobile full-screen, unread + `@` mention badge.
  - `عملیات` (`/operations`) — Hidden for customers, accountants, & inactive non-admin owners. Unified hub for `روابط کاری` (`مشتریان`, `حسابداران`) + `مدیریت` (`دعوت‌نامه‌ها`, `کاربران`, `کالاها`, `کانال‌ها`, `پیام‌های مدیریت`, `تنظیمات سیستم`). `/admin` redirects to `/operations`.
  - `حساب` (`/account`) — No L1 back button. 4-group native hub: Profile card (`/profile`), Trading & Connections (`وقت اضافه لفظ‌ها` `/settings`, `اتصال تلگرام`, `ظاهر برنامه` theme, `نصب اپلیکیشن`), Notifications (`مرکز اعلان‌ها` `/account/notifications` + `اعلان مرورگر` switch), Security & Storage (`/account/security`, `/account/storage`), and canonical confirmed Logout.

---

## 5. Phased Execution Plan (Stages 0–10)

| Stage | Scope | Mode |
|---|---|---|
| **Stage 0** | Worktree `feat/native-m3-unification`, isolated Node `24.22.1`, `npm ci`, baseline checks, Cline-Pass verification, Master Plan & memory updates. | Gemini |
| **Stage 1** | M3 Token Foundation (`src/styles/m3/*.css`), Tailwind v4 `@theme` repair, `useTheme` + `useThemeColor`, `index.html` zoom & boot-loader polish, Unified M3 Guard (`check-design-system-m3-guards.mjs`). | Cline → Gemini Audit |
| **Stage 2** | M3 Primitive Library (`AppTopBar`, `AppSwitch`, `AppSegmentedButton`, `AppFab`, `AppSkeleton`, upgraded `AppButton`/`AppInput`/`AppCheckbox`/`AppListItem`/`AppTabs`/`AppPage`/`AppBottomSheet` with drag-to-dismiss/`AppConfirmDialog`/`AppResponsiveDialog`/`AppActionOverflow`/`v-ripple` pointer directive, `useSafeBack`, `usePullToRefresh`, `useVisualViewportInset`) + ~5,800 LOC dead-code purge. | Cline (2 sub-tasks) → Gemini Audit |
| **Stage 3** | Adaptive Navigation Shell (`BottomNav` → Mobile Nav Bar + Desktop RTL Rail, directional RTL route transitions in `App.vue`, single bottom clearance) + Global Overlays (`OvertimeApprovalModal` P0-2 fix, `SessionApprovalModal` P0-6 fix, `AppToasts` M3 snackbar, `PWAInstallOverlay`). | Cline → Gemini Audit |
| **Stage 4** | Core Hubs (`DashboardView`, `DashboardDailySections`, `AccountHubView`, `TelegramConnectPanel`, `SettingsView`, `OfferOvertimePreferencePanel`, `NotificationsView`). | Cline → Gemini Audit |
| **Stage 5** | Profile & Public Profile modular redesign (`ProfileWorkspaceView`, `PublicProfile` → modular panes + Filter Bottom Sheet, fix `ریال`→`تومان` & `z-index` P0-3). | Cline → Gemini Audit |
| **Stage 6** | Operations & Customer/Accountant Workspaces (`OperationsView`, unified `adminAccess.ts`, `CustomerWorkspaceView`, `AccountantWorkspaceView`, shared `useWorkspaceRouteSync`, retire `stage5-*.css`). | Cline (2 sub-tasks) → Gemini Audit |
| **Stage 7** | Admin Suite (`AdminView` nested router, `UserProfile`, `UserManager`, `CreateInvitationView`, `CommodityManager`, `CreateChannelView`, `AdminMessagesView` + shared `AdminBroadcastComposer`, `TradingSettings`). | Cline (2 sub-tasks) → Gemini Audit |
| **Stage 8** | Auth, Onboarding & Utility Flows (`AuthFlowShell`, `LoginView` split + `AppOtpInput`, `WebRegister`, `SetupPassword`, `InviteLanding`, `ShareReceiveView`, `SystemRecoveryView`). | Cline → Gemini Audit |
| **Stage 9** | Messenger Native M3 Unification + Desktop 2-pane split view + XSS/safe-area/sticky-date/album-cancel/pin/touch-target fixes (preserving all frozen behavioral/upload/album/rollback contracts). | Cline (2 sub-tasks) → Gemini Audit |
| **Stage 10** | Market M3 Visual Harmonization (hitting balanced 4–5 card density on `390×844` + crisp dynamic graphics, preserving 100% of trading invariants/selectors) + Full Cross-Browser Matrix (`guard:ui`, `test:unit:run`, `build`, Playwright Chromium+Firefox+WebKit, Dark+Light+200% zoom, visual snapshots). | Cline → Gemini Audit |

---

## 6. Cline-Pass Invocation & Verification Protocol

Every Cline invocation MUST use:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH" python3 /root/trading-bot/trading_bot/scripts/run_cline_task.py \
  --cwd /root/trading-bot/wt-m3-unification \
  --provider cline-pass \
  --model cline-pass/deepseek-v4.1-flash-1017 \
  --timeout 900 \
  --prompt-file <PROMPT_FILE>
```
After every run:
1. Verify `report.provider == "cline-pass"`, `report.model == "cline-pass/deepseek-v4.1-flash-1017"`, `report.usage.totalCost == 0`.
2. Audit `git diff` manually for subtle layout, RTL, a11y, security, and contract issues; patch directly if needed.
3. Run `npm run guard:ui`, `npm run test:unit:run`, `npm run build` (and Playwright specs for affected surfaces) before committing the stage.
