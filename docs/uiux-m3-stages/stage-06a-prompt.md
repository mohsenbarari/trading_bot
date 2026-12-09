# Stage 6A Execution Prompt — Operations Hub Consolidation, Unified Admin Permissions & Workspace Primitives M3 Upgrade

You are running via Cline-Pass inside the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
Execute Stage 6A completely, cleanly, and with zero regressions.

---

## 0. Hard Constraints & Environment Rules

1. **Workspace isolation**: Edit ONLY files inside `/root/trading-bot/wt-m3-unification`. Never touch `/root/trading-bot/trading_bot`, production containers, `.env`, or backend code.
2. **Node toolchain**: Always prepend `PATH="/root/.local/share/node-m3/bin:$PATH"` before running `npm`, `npx`, or `node` commands inside `/root/trading-bot/wt-m3-unification/frontend`.
3. **Never touch protected / Stage 6B areas**:
   - Do NOT modify any Market runtime files (`MarketView.vue`, `OffersList.vue`, `AppOfferCard.vue`, `OfferPreviewModal.vue`, `TradeLotSuggestionAlert.vue`, `useOffers.ts`, etc.).
   - Do NOT modify `DashboardView.vue` Market Hero slices, Messenger (`ChatView.vue`, `components/chat/*`), `AdminMessagesView.vue`, `TradingSettings.vue`, `CreateChannelView.vue`.
   - Do NOT modify `CustomerWorkspaceView.vue`, `AccountantWorkspaceView.vue`, `design-system-v2.stage5-customer.css`, `design-system-v2.stage5-accountant.css`, or `design-system-v2.stage5-overlays.css` (those are reserved for Stage 6B).
4. **Unified Gold Material Design 3 tokens only**:
   - Use ONLY `--md-sys-*` and `--md-ext-*` CSS custom properties for colors, surfaces, typography, shapes, motion, and z-index.
   - NO raw hex colors (`#...`), NO `rgba(...)` overlays/scrims, NO `!important` button overrides.
   - Do NOT use `rg` (not installed); use `grep -rnE`.

---

## 1. Unify `frontend/src/utils/adminAccess.ts` & Align Backend Permissions

1. Upgrade `frontend/src/utils/adminAccess.ts` so it is the single source of truth for admin role & section authorization:
   - Keep existing exports: `SUPER_ADMIN_ROLE`, `MIDDLE_MANAGER_ROLE`, `RoleOption`, `readCachedCurrentUserRole`, `isAdminRoleValue`, `isCachedMiddleManager`, `isCachedSuperAdmin`, `getInvitableRoleOptions`.
   - Add exports:
     - `export type AdminSectionKey = 'create_invitation' | 'create_channel' | 'manage_users' | 'manage_commodities' | 'admin_messages' | 'settings'`
     - `export function isSuperAdminRole(role: string | null | undefined): boolean` (`role === SUPER_ADMIN_ROLE`)
     - `export function isMiddleManagerRole(role: string | null | undefined): boolean` (`role === MIDDLE_MANAGER_ROLE`)
     - `export function canAccessAdminSection(role: string | null | undefined, section: AdminSectionKey | string): boolean`:
       - `'create_invitation'` and `'manage_users'` -> allowed for `مدیر ارشد` AND `مدیر میانی` (`isAdminRoleValue(role)`).
       - `'create_channel'`, `'manage_commodities'`, `'admin_messages'`, `'settings'` -> allowed ONLY for `مدیر ارشد` (`isSuperAdminRole(role)`). (Matches backend `verify_super_admin_or_dev_key`!)
       - All other roles / `null` / `undefined` / unknown section strings -> `false`.
2. In `frontend/src/utils/currentUser.ts`:
   - Delegate `isAdminRole(role)` directly to `isAdminRoleValue(role)` imported from `./adminAccess`.
3. In `frontend/src/views/AdminView.vue`:
   - Around lines 134–141, replace the buggy local `canAccessAdminSection(section: string)` helper (which mistakenly fell through to `manage_commodities`) with a call to `canAccessAdminSection(readCachedCurrentUserRole(), section)` imported from `../utils/adminAccess`! Update `AdminView.test.ts` if any test asserted the bogus fallback.
4. Create `frontend/src/utils/adminAccess.test.ts` (or update if exists) testing `isAdminRoleValue`, `isSuperAdminRole`, `isMiddleManagerRole`, and `canAccessAdminSection` across `'مدیر ارشد'`, `'مدیر میانی'`, `'عادی'`, `''`, `null`, and unknown section keys.

---

## 2. Consolidate `/admin` into `/operations` (Router + Guards + Descriptors + E2E)

1. In `frontend/src/router/index.ts` (around line 154):
   - Change the `admin` route (`path: '/admin'`, `name: 'admin'`) from `component: () => import('../views/AdminView.vue')` to `redirect: { name: 'operations', query: {}, hash: '' }`, keeping `meta: routeMeta('admin', { requiresAuth: true, requiresAdmin: true }, 2)` intact (identical pattern to `/notifications` redirecting to `account-notifications`).
   - Keep all 7 sub-routes (`admin-invitations`, `admin-channels`, `admin-users`, `admin-user-profile`, `admin-commodities`, `admin-messages`, `admin-system`) unchanged in this stage (their nested refactoring happens in Stage 7A).
2. Update `frontend/src/router/index.test.ts`:
   - Verify `routeByName.get('admin')?.component` is undefined, `routeByName.get('admin')?.redirect` equals `{ name: 'operations', query: {}, hash: '' }`, meta preserves `{ requiresAuth: true, requiresAdmin: true }`, and total routes remain `30`.
3. Update `frontend/scripts/lib/stage8-full-acceptance-descriptors.mjs` and `frontend/scripts/stage8-full-acceptance-contract.test.mjs`:
   - Update the `'admin'` route descriptor in `stage8-full-acceptance-descriptors.mjs` to mark it as a canonical redirect alias to `'operations'` (same pattern as `'notifications'`):
     ```js
     admin: {
       renderProfileId: 'middle-admin',
       canonical: { finalName: 'operations', finalPath: '/operations' },
       states: allCanonical(
         'Router redirect record; states execute on canonical operations.',
         'operations',
       ),
       touch: canonicalNa(
         'Router redirect record; interactions execute on canonical operations.',
         'operations',
       ),
       zoom: { internalStrip: null },
     },
     ```
     And update lines 881, 995, 1022, 1069 (`finalName: 'operations', finalPath: '/operations'`).
   - In `frontend/scripts/stage8-full-acceptance-contract.test.mjs` line 1016, update the `CANONICAL_ALIAS` check from `.toBe('account-notifications')` to `expect(['account-notifications', 'operations']).toContain(item.source?.targetRoute)`.
4. Update E2E specs if `/admin` directly checked old AdminView landing copy:
   - `frontend/e2e/non-messenger-viewport.spec.ts` line 35: `{ path: '/admin', label: 'admin', expectedText: 'عملیات' }`
   - `frontend/e2e/helpers/nativeAppV2Matrix.ts` lines 429–445 (`admin`): update `readyText` / `h1` from `'مرکز مدیریت'` to `'عملیات'`.

---

## 3. Upgrade `frontend/src/views/OperationsView.vue` & `OperationsView.test.ts`

1. Replace `WorkspaceShell` / `WorkspaceSection` V2 chrome with unified M3 layout (`<AppPage>` + non-sticky `<AppTopBar title="عملیات" :sticky="false" />` + `<AppInsetGroup>` + `<AppListItem>`):
   - Note: `OperationsView.test.ts` previously tested `.ds-workspace` / `data-ui-system="v2"` — update `OperationsView.test.ts` to assert M3 `AppTopBar`, `AppInsetGroup`, `AppListItem`, `.operations-action-tile`, and `.operations-empty-state` while preserving all permission/identity behaviors!
2. **Fix inactive owner bug (`P1-3`)**:
   - `canUseOwnerRelations` MUST exclude inactive accounts:
     `hasIdentity.value && user.value?.account_status !== 'inactive' && !isCustomer.value && !isAccountant.value`
   - So an inactive ordinary owner sees zero owner relation actions (empty state with "رفتن به حساب"), while an inactive `مدیر ارشد` sees admin actions without broken owner relation rows!
3. **Restore `ساخت کانال` (`admin-channels`) & unify admin gating**:
   - Use `canAccessAdminSection(userRole.value, key)` from `../utils/adminAccess` for all admin destinations:
     - `create_invitation` -> `'ارسال دعوت‌نامه'` (`UserPlus`, `{ name: 'admin-invitations' }`)
     - `create_channel` -> `'ساخت کانال'` (`MessageSquarePlus` or `Radio` from `lucide-vue-next`, `{ name: 'admin-channels' }`)
     - `manage_users` -> `'مدیریت کاربران'` (`Users`, `{ name: 'admin-users' }`)
     - `manage_commodities` -> `'مدیریت کالاها'` (`Package`, `{ name: 'admin-commodities' }`)
     - `admin_messages` -> `'پیام‌های مدیریت'` (`Megaphone`, `{ name: 'admin-messages' }`)
     - `settings` -> `'تنظیمات سیستم'` (`Settings`, `{ name: 'admin-system' }`)
   - Note: Check exact ordering — `مدیر ارشد` gets `ارسال دعوت‌نامه`, `ساخت کانال`, `مدیریت کاربران`, `مدیریت کالاها`, `پیام‌های مدیریت`, `تنظیمات سیستم` (or logical grouping inside `مدیریت`). `مدیر میانی` gets ONLY `ارسال دعوت‌نامه` and `مدیریت کاربران`.
4. **Layout & Guards**:
   - Remove the duplicate `@media (max-width: 767px) { ... padding-bottom: calc(var(--ds-bottom-nav-height) ...) }` clearance (`App.vue` owns bottom nav & desktop rail clearance).
   - Keep explicit `role="status"` on `<AppEmptyState>` (required by `stage4-protected-surface-guard.mjs` `STAGE7_EMPTY_STATE_CONSUMER_PATHS`!).
   - Style icon chips inside `.operations-action-tile` leading slots cleanly with M3 container tokens (`--md-sys-color-primary-container` / `--md-sys-color-on-primary-container` / `--md-sys-color-secondary-container`).
5. Update `frontend/src/views/OperationsView.test.ts` covering:
   - Super admin sees `مشتریان`, `حسابداران` (`روابط کاری`) + all 6 admin items including `ساخت کانال` (`admin-channels`).
   - Middle manager sees `مشتریان`, `حسابداران` + ONLY `ارسال دعوت‌نامه`, `مدیریت کاربران`.
   - Normal owner sees ONLY `مشتریان`, `حسابداران`.
   - Inactive normal owner sees NO owner relations -> empty state `'اقدام فعالی در این بخش ندارید'`.
   - Inactive super admin hides `مشتریان`/`حسابداران` while retaining all 6 admin tools.
   - Customer and accountant see empty state with `'رفتن به حساب'`.
   - Stale & error identity states work, and `OperationsView.vue` source has NO duplicate `padding-bottom` nav clearance.

---

## 4. Upgrade `WorkspaceAccountDeletionDialog.vue` to M3 & Retire `design-system-v2.stage5-account-deletion.css`

1. Upgrade `frontend/src/components/workspace/WorkspaceAccountDeletionDialog.vue`:
   - Preserve 100% of its strict safety & a11y contract (`role="dialog"`, `aria-modal="true"`, `aria-labelledby`, `aria-describedby` with 2 IDs, `data-ui-system="v2-portal"`, exact subject name match, acknowledgement checkbox, `submissionLocked` double-submit lock, `useOverlayA11y`, Escape cancel, focus trap/restore, safe error copy).
   - Add `setThemeScrimCount` bookkeeping (balanced watch on `props.open` + cleanup `syncScrim(false)` in `onBeforeUnmount`).
   - Wrap backdrop and dialog in `<Transition name="m3-sheet-scrim">` and `<Transition name="m3-dialog">` (keep `document.body.querySelector('[role="dialog"]')` and `document.body.querySelector('[data-ui-system="v2-portal"]')` working seamlessly in `WorkspaceAccountDeletionDialog.test.ts`!).
   - Move the dialog styles out of `design-system-v2.stage5-account-deletion.css` into an unscoped `<style>` block inside `WorkspaceAccountDeletionDialog.vue` (or extend `overlays.css`), using ONLY unified M3 tokens:
     - `.ui-v2-workspace-account-deletion-backdrop`: `position: fixed; inset: 0; z-index: var(--md-sys-z-dialog); display: flex; align-items: center; justify-content: center; padding: calc(1rem + env(safe-area-inset-top, 0px)) 1rem calc(1rem + env(safe-area-inset-bottom, 0px)); background: var(--md-sys-color-scrim); overscroll-behavior: contain;`
     - `.ui-v2-workspace-account-deletion-dialog`: `position: relative; width: min(100%, 460px); max-height: calc(100dvh - env(safe-area-inset-top, 0px) - env(safe-area-inset-bottom, 0px) - 2rem); display: flex; flex-direction: column; overflow: hidden; border: 1px solid var(--md-sys-color-error); border-radius: var(--md-sys-shape-corner-extra-large); background: var(--md-sys-color-surface-container-high); color: var(--md-sys-color-on-surface); box-shadow: var(--md-sys-elevation-level3);`
     - Header, consequences list (`--md-sys-color-surface-container`, `--md-sys-color-outline-variant`), acknowledgement label (`min-height: var(--ds-touch-target, 48px)`), status, error (`--md-sys-color-error-container` / `--md-sys-color-on-error-container`), and footer actions (`--md-sys-color-surface-container-high`). Zero raw hex or `rgba(...)`.
2. Delete `frontend/src/styles/design-system-v2.stage5-account-deletion.css` and remove its import line from `frontend/src/components/ui/AppDesignSystemScope.vue` (keep `stage5-customer.css`, `stage5-accountant.css`, `stage5-overlays.css` intact until Stage 6B!).

---

## 5. Purge Dead Workspace Tiles & Polish Remaining Workspace Helpers

1. Delete unused files (confirmed zero runtime consumers outside `workspace/index.ts` and `WorkspacePrimitives.test.ts`):
   - `frontend/src/components/workspace/WorkspaceActionTile.vue`
   - `frontend/src/components/workspace/WorkspaceStatTile.vue`
   - `frontend/src/components/workspace/WorkspaceDangerZone.vue`
2. Update `frontend/src/components/workspace/index.ts` to remove exports for `WorkspaceActionTile`, `WorkspaceStatTile`, and `WorkspaceDangerZone`.
3. Update `frontend/src/components/workspace/WorkspacePrimitives.test.ts` to test only the remaining live workspace primitives (`WorkspaceShell`, `WorkspaceSection`, `WorkspaceNotice`, plus `WorkspaceDetailHeader` / `WorkspaceFormActions` if helpful) cleanly without referencing the 3 deleted files.
4. Update `frontend/scripts/lib/design-system-v2-guard.mjs` (`STAGE4_ACTIVATION_BOUNDARY_PATHS` and `STAGE4_WORKSPACE_HELPER_BOUNDARY_PATHS`, lines 535–555) and `frontend/scripts/design-system-v2-guard.test.mjs` (lines 983–1033) to remove the 3 deleted workspace files (keeping `WorkspaceNotice.vue`, `WorkspaceSection.vue`, `WorkspaceShell.vue`, `WorkspaceAccountDeletionDialog.vue` protected cleanly, and in `design-system-v2-guard.test.mjs` line 1020 check `/WorkspaceSection.vue` instead of `/WorkspaceActionTile.vue`).
5. Polish `WorkspaceSection.vue`, `WorkspaceDetailHeader.vue`, `WorkspaceFormActions.vue`, and `WorkspaceNotice.vue` if they use any legacy CSS tokens instead of `--md-sys-*` / `--md-ext-*` while keeping `WorkspacePresentation.test.ts` (`position: static`, `safe-area-inset-bottom`, V2 adapter classes) green.

---

## 6. Mandatory Self-Verification Before Finishing

Run all 4 commands inside `/root/trading-bot/wt-m3-unification/frontend` with `PATH="/root/.local/share/node-m3/bin:$PATH"` and confirm EVERY ONE exits `0`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage6a npm run build`

Check `git status -s` afterwards and leave all Stage 6A changes clean in the working tree WITHOUT creating a commit (supervisor will audit Stage 6A first).
