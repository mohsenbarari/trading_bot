# Stage 6B Execution Prompt — M3 Customer & Accountant Workspaces Modular Redesign and Legacy Stage 5 CSS Retirement

You are running via Cline-Pass inside the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
Execute Stage 6B completely, cleanly, and with zero regressions.

---

## 0. Hard Constraints & Protected Contracts

1. **Workspace isolation**: Edit ONLY files inside `/root/trading-bot/wt-m3-unification`. Never touch `/root/trading-bot/trading_bot`, production containers, `.env`, or backend code.
2. **Node toolchain**: Always prepend `PATH="/root/.local/share/node-m3/bin:$PATH"` before running `npm`, `npx`, or `node` commands inside `/root/trading-bot/wt-m3-unification/frontend`.
3. **Never touch protected areas**:
   - Do NOT modify any Market runtime files (`MarketView.vue`, `OffersList.vue`, `AppOfferCard.vue`, `OfferPreviewModal.vue`, `TradeLotSuggestionAlert.vue`, `useOffers.ts`, etc.).
   - Do NOT modify `DashboardView.vue` Market Hero slices, Messenger (`ChatView.vue`, `components/chat/*`), `AdminMessagesView.vue`, `TradingSettings.vue`, `CreateChannelView.vue`.
4. **Frozen Domain, Security & Acceptance Contracts (MUST PRESERVE)**:
   - Keep `expected_action` owner relation DELETE semantics strictly intact (`close-relation` vs `delete-account` via `<WorkspaceAccountDeletionDialog>`, never bypass exact name + confirmation checkbox + submission lock).
   - Keep `<WorkspaceDetailHeader>` and `<WorkspaceFormActions>` rendered in BOTH `CustomerWorkspaceView.vue` and `AccountantWorkspaceView.vue` (`WorkspacePresentation.test.ts` checks this!).
   - Keep explicit `role="status"` or `role="alert"` on EVERY `<AppEmptyState>` in `CustomerWorkspaceView.vue`, `AccountantWorkspaceView.vue`, and `RelationSessionsTab.vue` (`stage4-protected-surface-guard.mjs` checks this!).
   - Preserve key E2E & Stage 8 acceptance hooks:
     - `.customer-workspace-view`, `.accountant-workspace-view`, `.workspace-relation-list`, `.customer-pending-card`, `.accountant-pending-card`, `.customer-detail-shell`, `.customer-detail-retry`, `.customer-workspace-create`, `.accountant-workspace-create`, and `.ds-workspace-back` on `<AppBackButton>` inside the top bar (`stage8-full-acceptance-contract.test.mjs:389` asserts `/ds-workspace-back/`).
     - Keep all E2E button texts, tab labels (`مشخصات`, `محدودیت‌ها`, `معاملات`, `آمار`, `نشست‌ها`, `حساس`, `شرح وظیفه`), invitation copy actions, and delete/confirm flows intact (`customer-owner-flow.spec.ts` and `accountant-owner-flow.spec.ts`).
5. **Unified Gold Material Design 3 tokens only**:
   - Use ONLY `--md-sys-*` and `--md-ext-*` CSS custom properties.
   - NO raw hex colors (`#...`), NO `rgba(...)` overlays, NO `z-index: 9999`, NO opaque overlay backdrops, NO `!important` button overrides.
   - Do NOT use `rg` (not installed); use `grep -rnE`.

---

## 1. Create Shared Composable `frontend/src/composables/useWorkspaceRouteSync.ts` (+ Unit Test)

Extract and unify the duplicated query-string canonicalization and scroll capture/restore logic currently repeated in both `CustomerWorkspaceView.vue` and `AccountantWorkspaceView.vue`:
- Must normalize canonical params (`q`, `filter`, `scroll`, `tab`) and legacy params (`panel`, `section`, `listScroll`).
- **Fix `P1-6` (Debounced Scroll Sync)**:
  - Attach a single passive scroll listener to `.app-route-scroll` (fallback `window`).
  - Update the reactive `savedScroll` locally without calling `router.replace` on every raw scroll tick; debounce optional URL query sync (`150ms`) ONLY when needed (or sync `scroll` cleanly on navigation + debounced idle settle) and clear pending timers/listeners cleanly in `onBeforeUnmount`.
  - Provide `buildCanonicalQuery`, `syncCanonicalQuery` (idempotent guard comparing serialized canonical signature to prevent infinite `router.replace` loops), `captureScroll`, and `restoreScroll`.
- Create `frontend/src/composables/useWorkspaceRouteSync.test.ts` testing:
  1. Legacy `listScroll` / `panel` / `section` normalization.
  2. Debounced scroll sync does NOT hammer `router.replace` during rapid scroll bursts and cleans up timers/listeners on unmount.
  3. Idempotent canonical query comparison prevents duplicate `router.replace` calls.

---

## 2. Extract Shared Workspace Components under `frontend/src/components/workspace/`

Create and export both from `frontend/src/components/workspace/index.ts`:

### 2A. `frontend/src/components/workspace/RelationPendingCard.vue`
Shared M3 card for pending invitations in both Customer and Accountant master lists:
- Props: `title`, `mobileNumber`, `smsStatusMessage` (from `invitationSmsStatusMessage`), `copiedSurface` (`'bot' | 'web' | null` or boolean), `hasRegistrationLink` (`boolean`), `feedback` (`{ tone: 'success' | 'danger'; message: string } | null`), `cardClass` (so caller can keep `.customer-pending-card` / `.accountant-pending-card`), `disabled`.
- Emits: `copy-bot`, `copy-web`, `cancel-invitation`, `select-detail`.
- UI: M3 surface container card (`--md-sys-color-surface-container-low`, `1px solid var(--md-sys-color-outline-variant)`, `--md-sys-shape-corner-large`), primary status badge (`در انتظار ثبت‌نام`), monospace LTR mobile display, clean `AppButton` actions (`v-ripple`, 48px touch targets) + inline `<WorkspaceNotice>` for feedback.

### 2B. `frontend/src/components/workspace/RelationSessionsTab.vue`
Shared M3 active sessions panel for both Customer and Accountant detail `نشست‌ها` tabs:
- Props: `sessions` (generic item `{ id: number | string; deviceName?: string; platform?: string; isPrimary?: boolean; isCurrent?: boolean; lastActiveLabel?: string }`), `loading`, `error`, `notice`, `emptyTitle`, `emptyMessage`.
- Emits: `retry`, `terminate`.
- UI: `<AppLoadingState>` while loading, `<WorkspaceNotice tone="danger" role="alert">` on error with retry button, `<AppEmptyState role="status">` when empty (**MUST retain explicit `role="status"`!**), M3 `<AppInsetGroup>` rows showing device name, platform, primary/current `<AppStatusBadge>`, last active label, and terminate button (`AppButton` `size="sm"` `variant="ghost"`).

---

## 3. Upgrade `CustomerWorkspaceView.vue` & `AccountantWorkspaceView.vue` onto Unified Gold M3

1. **Shell & Navigation (`AppPage` + `AppTopBar` + `useSafeBack` + Master-Detail)**:
   - Wrap the page cleanly with `<AppPage wide class="...">` + `<AppTopBar>` (preserving `.ds-workspace-back` on `<AppBackButton>` in `#leading` slot using `useSafeBack({ name: 'operations' })` when on the list route, and switching back to list + restoring scroll when on a mobile detail route!).
   - Keep `CustomerWorkspaceView.vue` / `AccountantWorkspaceView.vue` root hooks (`.customer-workspace-view` / `.accountant-workspace-view`).
   - Master-Detail M3 layout inside `<style scoped>`:
     - On `< 900px`: single-pane flow (when `hasDetailRoute` is true, detail view renders cleanly; when false, master list + search + filter chips + `<AppFab>` render cleanly).
     - On `>= 900px`: 2-pane M3 Master-Detail grid (`grid-template-columns: minmax(320px, 390px) minmax(0, 1fr)` when detail is open or master aside sits in a sticky bounded container), keeping `.workspace-relation-list` scrollable and accessible.
   - Add M3 `<AppFab>` (`position: fixed` or safe corner anchor above mobile nav / aligned cleanly on desktop) with `class="customer-workspace-create"` / `"accountant-workspace-create"` (or keep an accessible `<AppButton class="customer-workspace-create">` in the header `#actions` for desktop AND extended `<AppFab>` for mobile so tests clicking `.customer-workspace-create` or finding buttons by name always work on any viewport!). Keep only ONE element with `.customer-workspace-create` if tests use `wrapper.get('.customer-workspace-create')` — e.g. keep `.customer-workspace-create` on `<AppFab>` or topbar button consistently, OR render one `<AppFab class="customer-workspace-create" label="افزودن مشتری" ... />`! Note: check `CustomerWorkspaceView.test.ts` L384/537 & `AccountantWorkspaceView.test.ts` L293 which do `wrapper.get('.customer-workspace-create').trigger('click')`! Putting `.customer-workspace-create` / `.accountant-workspace-create` on `<AppFab extended ...>` (rendered in both desktop and mobile when list/workspace is visible) satisfies BOTH M3 FAB UX and every existing test (`wrapper.get` finds exactly 1 element with accessible label `افزودن مشتری` / `افزودن حسابدار`)! Make sure the `<AppFab>` sits at safe bottom-inline clearance (`bottom: calc(var(--md-sys-nav-height, 80px) + env(safe-area-inset-bottom, 0px) + 1rem)` on `<1024px`, `1.5rem` on `>=1024px`) so it NEVER overlaps `BottomNav`!
2. **Overlays (`AppBottomSheet` / `AppResponsiveDialog` / `AppConfirmDialog`)**:
   - Remove the legacy `.ui-v2-workspace-overlay-host` Teleport target and remove `backdrop-class="ui-v2-workspace-overlay-backdrop"`, `backdrop-class="ui-v2-workspace-confirm-backdrop"`, and `panel-class="ui-v2-workspace-overlay-panel"`.
   - Let `AppBottomSheet` (mobile create), `AppResponsiveDialog` (desktop create & customer limits review), and `AppConfirmDialog` use the unified M3 translucent scrim, level-3 surface-container-high, and animations from `styles/m3/overlays.css` (`teleport-to="body"` default)!
3. **Typography, Keypads & Digits**:
   - Add `inputmode="tel"` to mobile number `<AppInput>` fields, `inputmode="numeric"` to integer quantity/limit fields, and `inputmode="decimal"` to commission rate fields.
   - Format numeric counts, trade numbers/prices/quantities/commissions in M3 display badges/cards with `.toLocaleString('fa-IR')` where appropriate (WITHOUT altering raw phone input/display test expectations or `expected_action` values).
4. **Scoped M3 Styles & Bottom Clearance**:
   - Write crisp M3 `<style scoped>` rules for both views using ONLY `--md-sys-*` / `--md-ext-*` tokens (tonal surfaces, 1px hairline `--md-sys-color-outline-variant`, `AppStatusBadge`, `v-ripple` interactive rows, keyboard-safe static `WorkspaceFormActions` flow, `prefers-reduced-motion` transition resets).
   - Remove any duplicate bottom-nav clearance CSS (`App.vue` owns navigation bottom clearance). On `.workspace-relation-list`, include bottom padding (`padding-bottom: 5rem;`) when `.AppFab` is visible so the last row is never covered by the FAB.

---

## 4. Retire ALL Remaining Legacy Stage 5 CSS Files & Update Tests/Guards

1. Delete these 3 legacy CSS files:
   - `frontend/src/styles/design-system-v2.stage5-customer.css`
   - `frontend/src/styles/design-system-v2.stage5-accountant.css`
   - `frontend/src/styles/design-system-v2.stage5-overlays.css`
2. In `frontend/src/components/ui/AppDesignSystemScope.vue`:
   - Remove the 3 deleted `stage5-*.css` imports (keeping only `design-system-v2.tokens.css` and `design-system-v2.components.css` for now).
3. Update `frontend/src/styles/designSystemV2.test.ts`:
   - Remove the `workspaceOverlayCss` read of `design-system-v2.stage5-overlays.css` and update the first test (`keeps create-form actions in normal scroll flow...`) to inspect `WorkspaceFormActions.vue` / `styles/m3/overlays.css` (or verify `CustomerWorkspaceView.vue` / `AccountantWorkspaceView.vue` inline actions use `position: static`) instead of the deleted `stage5-overlays.css`.
4. Update `frontend/src/views/CustomerWorkspaceView.test.ts` and `frontend/src/views/AccountantWorkspaceView.test.ts`:
   - Remove the `readFileSync('src/styles/design-system-v2.stage5-*.css')` imports and update tests that checked legacy `.ui-v2-workspace-*` / `#customer-workspace-overlay-host` / `#accountant-workspace-overlay-host` / `.ui-v2-workspace-overlay-panel` classes to verify the new unified M3 architecture (`.ui-bottom-sheet` / `.ui-responsive-dialog` / `.ui-confirm-dialog` teleported to `document.body`, `<AppFab>` `.customer-workspace-create` / `.accountant-workspace-create`, debounced scroll sync, `RelationPendingCard`, `RelationSessionsTab`, M3 scoped responsive grid & reduced-motion CSS).
   - **CRITICAL**: Retain EVERY behavioral & safety test (limits/duty updates, `expected_action` close vs delete account lock, double-submit lock, invitation copy feedback, errors/retries/stale/abort guards, tabs, financial stats, confirmation dialogs)!
5. Update `frontend/scripts/lib/stage4-protected-surface-guard.mjs` & `frontend/scripts/stage4-protected-surface-guard.test.mjs`:
   - Add `'frontend/src/components/workspace/RelationSessionsTab.vue'` to `STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS` and `STAGE7_EMPTY_STATE_CONSUMER_PATHS`.
   - Make sure EVERY `<AppEmptyState>` in `CustomerWorkspaceView.vue`, `AccountantWorkspaceView.vue`, and `RelationSessionsTab.vue` has an explicit `role="status"` or `role="alert"`.
   - Update `stage7EmptyStateOptIns` in `frontend/scripts/stage4-protected-surface-guard.test.mjs` to match the exact updated count across `STAGE7_EMPTY_STATE_CONSUMER_PATHS`!
6. Check `frontend/e2e/helpers/nativeAppV2Overlays.ts` (`overlayInventoryGaps()`): ensure zero missing and zero stale entries (if `CustomerWorkspaceView.vue` / `AccountantWorkspaceView.vue` / child components keep or add overlays, keep inventory accurate).

---

## 5. Mandatory Self-Verification Before Finishing

Run all 4 commands inside `/root/trading-bot/wt-m3-unification/frontend` with `PATH="/root/.local/share/node-m3/bin:$PATH"` and confirm EVERY ONE exits `0`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage6b npm run build`

Do NOT create any `git commit` — leave all Stage 6B changes clean in the working tree for supervisor audit.
