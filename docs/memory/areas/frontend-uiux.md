# Frontend UI/UX

Load for Vue/PWA refactoring, Design System V2, Figma/Sites evidence, or shared UI work.

## Decisions

- 2026-12-09 | Native M3 Stage 7B (CreateChannel, AdminMessages, TradingSettings) on `feat/native-m3-unification`: fixed `P0-7` (`:currentUserId` in `AdminView`), confirmed destructive channel/unpin/calendar-override actions via `AppConfirmDialog` (0 native `confirm()`), defaulted `AdminMessagesView` to `market` + M3 tokens across all 3 views, and registered exact `native-m3-*` guard dispositions (locking other 84 Messenger files).
- 2026-12-09 | Native M3 Stage 7A (Admin Shell & Core Admin Surfaces) on `feat/native-m3-unification`: retired dead `AdminPanel`, unified `AdminView` on `<AppTopBar>` + `useSafeBack` (removed route double-pushing), bounded `useBackButton` Telegram polling to 2s with per-instance `onUnmounted` cleanup, cleaned `UserProfile` (0 `console.log`, scoped M3 styles, Escape enabled), and upgraded `UserManager`/`CreateInvitationView`/`CommodityManager` (`ChevronLeft`, 48px targets, client-side commodity search keeping 19 opt-ins).
- 2026-12-09 | Native M3 Stage 6B (Customer & Accountant Workspaces) on `feat/native-m3-unification`: retired remaining Stage 5 CSS (`stage5-{customer,accountant,overlays}.css`), unified `AppPage wide` + `AppTopBar` + M3 master-detail + extended `AppFab` + `useWorkspaceRouteSync` (150ms debounced passive scroll), and extracted `RelationPendingCard.vue` / `RelationSessionsTab.vue` (19 Stage 7 opt-ins preserved).
- 2026-12-09 | Native M3 Stage 6A (Operations Consolidation & Workspace Dialogs): consolidated `/admin` → `/operations`, unified `adminAccess.ts`, upgraded `OperationsView` & `WorkspaceAccountDeletionDialog`, and pruned dead workspace tiles/CSS.
- 2026-12-09 | Native M3 Stage 5 (Profile & Public Profile): deleted dead `ProfileView`/`PublicProfileView`, split `PublicProfile` into `ProfileContactSection`/`ProfileTradeHistoryPanel` (Toman/fa-IR, filter `AppBottomSheet`), wired `useSafeBack`, and removed duplicate coworker/shortcut/admin modal stacks.


- 2026-12-09 | Native M3 Stage 3–4 (Shell, Overlays & Core Hubs) on `feat/native-m3-unification`: `BottomNav` adapts between mobile Navigation Bar and desktop `>=1024px` RTL Rail; `App.vue` owns RTL `useRouteTransition` + single nav/rail clearance + unified M3 overlays (`OvertimeApprovalModal`, `SessionApprovalModal`, snackbar `AppToasts`, `PWAInstallOverlay`). Home (`DashboardView`, `DashboardDailySections`) keeps its byte-locked 6 Market Hero slices, routes avatar direct to `/profile` (no duplicate sheet/unconfirmed logout), uses `usePullToRefresh` + sticky today-trades column + scroll-edge fade + debounced coworker search. `AccountHubView` is a 4-group L1 M3 hub (no Back control, theme `AppSegmentedButton`, overtime/Telegram, unread + Web Push `AppSwitch`, security/storage + accountant-hidden confirmed Logout `AppConfirmDialog`); `SettingsView`/`NotificationsView` use `AppTopBar` + `useSafeBack({ name: 'account' })`.
- 2026-12-09 | Native M3 Stage 2A–2B on `feat/native-m3-unification`: pointer-event `v-ripple`, `useVisualViewportInset`, `useRouteTransition`, `useSafeBack`, `usePullToRefresh`, `styles/m3/{overlays,components}.css` (10 overlay + 21 component selectors registered in `guard:ui`), `AppTopBar`/`AppSwitch`/`AppSegmentedButton`/`AppFab`/`AppSkeleton`, upgraded `App*` controls/sheets/dialogs, and purged ~5.3k LOC dead modals/shells.
- 2026-12-09 | Native M3 Stage 1 on `feat/native-m3-unification`: unified Gold M3 (`styles/m3/{tokens,typography,motion,surfaces}.css`), Tailwind v4 `@theme` in `main.css` (deleted `tailwind.config.js`), `--ds-*`/V2 token bridges, `useTheme` (`app_theme_mode`: `system|light|dark`) + `useThemeColor`, zoom-enabled `index.html` + M3 boot loader, and `guard:ui` (`check-design-system-m3-guards.mjs`).
- 2026-08-28 | Native App V2 on `candidate/webapp-native-app-v2` passed independent supervisor audit for all 29 non-Market routes: common native widths/spacing, concise copy, peer-visible phone/address, settled initial screenshots, fail-closed fixtures, keyboard/overlay contracts and multi-browser gates. Market and protected interiors stayed frozen. The track is complete and ready for controlled main integration; it is not by itself deployment authority.
- 2026-08-22 | Market is owner-frozen; feed, meter, overtime, calendar confirm, and delivery interiors stay unchanged without explicit owner scope.
- 2026-08-21 | Native standardization V1 receipts on `main` `428dd1a0` stay historical. Production/Sites stay untouched.
- 2026-08-20 | Native means installed PWA: 48px back, bottom primary CTA, shared destructive dialog, keyboard-safe forms, and grouped lists. Today trades stay a horizontal row.

## Constraints

- Messenger restyle may not change schema, WebSocket, upload, cache, `album_id + album_index`, permissions, legacy default, or rollback.
- Current-user authority is token-bound; owner-relation DELETE locks `expected_action`.
- New product CSS uses `--ds-*`. Product inputs use `--ds-control-*` or `App*`.
- M3 Stage 1+: `--ds-*`/`--ui-v2-*` names stay frozen but must alias `--md-sys-*`/`--md-ext-*`; never reintroduce a second palette. `main.css` keeps all four `src/styles/m3/*` imports directly after `@import "tailwindcss"`, and no bare `.fade-enter-active` may return under reduced motion.
- Acceptance: WCAG 2.2 AA, keyboard/Escape, reduced motion, 200% zoom, no overflow/unnamed/nested/obscured CTA. Do not declare owner-approved or production-ready.
