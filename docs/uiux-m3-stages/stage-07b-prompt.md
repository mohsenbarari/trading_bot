# Stage 7B: Unified M3 `CreateChannelView` (+ `P0-7`), `AdminMessagesView`, `TradingSettings`, and Stage 4 Guard Dispositions

You are executing **Stage 7B** of the Unified Gold Material Design 3 (M3) & Information Architecture overhaul in the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

Always prepend Node v24.22.1 to `PATH` for every Node/npm command:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH"
```

Do NOT commit your edits. Leave all verified Stage 7B changes uncommitted in `/root/trading-bot/wt-m3-unification` so the reviewer can perform a line-by-line forensic audit before committing.

---

## Strict Frozen Boundaries (DO NOT TOUCH)

1. **DO NOT modify** any Market files (`src/views/MarketView.vue`, `src/components/OffersList.vue`, `src/components/OfferCard*`, `src/views/DashboardView.vue`, `src/components/ui/AppFilterChips.vue`, or any Market composable/helper).
2. **DO NOT modify** any of the other **84 Messenger files** (`src/views/MessengerView.vue`, `src/components/ChatView.vue`, `src/components/chat/*`, `src/styles/messenger-design-tokens.css`, `src/views/ShareReceiveView.vue`, etc.). Stage 9 handles those. In the 85-file Messenger runtime set, **ONLY `src/components/CreateChannelView.vue`** may change in Stage 7B so the 85-file `pathSetSha256` stays exact (`count: 85`). Do NOT add extra files into the Messenger runtime graph.
3. **DO NOT modify** `src/router/index.ts` (all 30 routes stay unchanged).
4. **Prohibited patterns in edited files**:
   - Zero Tailwind `@apply`.
   - Zero raw hex colors (`#...`) or hardcoded `rgba(...)` overlays in `<style>` blocks (use `--md-sys-*` / `--md-ext-*` tokens).
   - Zero `--ui-v2-` or `data-ui-system` markers in `CreateChannelView.vue`, `AdminMessagesView.vue`, or `TradingSettings.vue`.
   - Zero `HelpPopover` calls in `CreateChannelView.vue` (`HelpPopover.test.ts:84` asserts 0).
   - Zero `comfortable-target` in `AdminMessagesView.vue` (`HelpPopover.test.ts:86`).

---

## Deliverable 1 — Fix `P0-7` in `AdminView.vue` & Upgrade `CreateChannelView.vue` (+ Tests)

Read `src/views/AdminView.vue`, `src/views/AdminView.test.ts`, `src/components/CreateChannelView.vue`, and `src/components/CreateChannelView.test.ts` before editing.

1. **Fix `P0-7` in `src/views/AdminView.vue` (+ `AdminView.test.ts`)**:
   - Import `currentUserSummary` and `readCachedCurrentUserSummary` from `'../utils/currentUser'`.
   - Add `const currentUserId = computed(() => currentUserSummary.value?.id ?? readCachedCurrentUserSummary()?.id ?? undefined)`.
   - Pass `:currentUserId="currentUserId"` on `<CreateChannelView>` inside `AdminView.vue`.
   - Update `src/views/AdminView.test.ts` (`CreateChannelView` stub `props` + test) to verify `:currentUserId` is passed when cached user summary contains `id`.

2. **Fix `1.1:1` white-on-pale contrast & upgrade `src/components/CreateChannelView.vue` to unified Gold M3**:
   - Fix `.manager-avatar, .row-avatar`: remove the broken `color: #fff;` override; style with `background: var(--md-sys-color-primary-container); color: var(--md-sys-color-on-primary-container);`.
   - Replace ALL remaining hardcoded colors (`#cbd5e1`, `#f59e0b`, `#475569`, `#b91c1c`, `#fff`, `#fef3c7`, `#b45309`, `rgba(...)`) and any `vh` viewport units (use `dvh`) in `CreateChannelView.vue` with unified M3 tokens (`--md-sys-*`, `--md-ext-*`) guaranteeing >=4.5:1 Light + Dark contrast.
   - Ensure every interactive row, toggle, `.channel-member-action`, back button, and icon button has >=48px touch target height and visible `:focus-visible` outlines (`2px solid var(--md-sys-color-primary)`).
   - **Destructive Action Confirmations**: Add `<AppConfirmDialog tone="danger">` confirmation before destructive channel actions (`unfollowCurrentChannel` leave/delete channel, `removeMember`, and `demoteMember`), tracking pending action + busy + safe error message and supporting Escape/cancel recovery cleanly without triggering unconfirmed API calls!
   - Update `src/components/CreateChannelView.test.ts` for any tests that click destructive leave/delete/remove/demote buttons so they confirm through `.ui-confirm-dialog` and also verify cancel skips mutation.
   - **Critical Guard Preservations**:
     - Keep all 3 `<AppEmptyState>` tags in `CreateChannelView.vue` WITHOUT `role=` (`src/components/ui/AppPrimitives.test.ts:430-436` enforces `protectedEmptyStateConsumerSources` have `<AppEmptyState>` without `role=`).
     - Keep ZERO `HelpPopover` calls.
     - Keep all E2E & unit-test contracts intact: `.channel-admin-shell`, `'ساخت کانال جدید'`, `'کانال جدید'`, `'نقش شما'`, `'سازنده کانال'`, `'اعضا و دسترسی‌ها'`, `'خروج و حذف'`, `'باز کردن در پیام‌رسان'`, `'اعضای کانال'`, `.channel-member-action`, `.ui-search-field`, and `.channel-user-row` (`ChatUserListRow`).

---

## Deliverable 2 — Upgrade `src/components/AdminMessagesView.vue` (+ `AdminMessagesView.test.ts`)

Read `src/components/AdminMessagesView.vue` (entire file) and `src/components/AdminMessagesView.test.ts` before editing.

1. **Default Active Tab & Loading/Error Visibility**:
   - Change `activePanel` default from `null` to `'market'` (`ref<'market' | 'chat'>('market')`) so admins land immediately on the live Market Message workspace instead of an empty void below the mode switcher.
   - Surface a clean `<AppLoadingState>` while the initial dashboard load is pending (`isLoading && !hasLoadedDashboard`) AND surface `marketLoadError` if loading `/api/admin-messages/market/current` or `/history` fails (with retry), alongside the existing `broadcastLoadError`.
   - **Update `src/components/AdminMessagesView.test.ts`**: update the stale initial-state test that expected `broadcast-panel` AND `market-panel` to both be absent initially (`market-panel` is now active by default and `data-test="message-mode-market"` has `aria-selected="true"`), and add tests for default active market tab + confirm dialog on unpin.

2. **Confirmed Unpin Action**:
   - Before calling `DELETE /api/admin-messages/market/current` in `clearMarketPin`, open an `<AppConfirmDialog tone="danger">` asking `"برداشتن پیام پین‌شده از بازار؟"` with busy/error feedback and Escape/cancel protection!
   - Update `src/components/AdminMessagesView.test.ts` wherever `clear-market-pin` is clicked to confirm through `.ui-confirm-dialog`, and test canceling unpin skips the `DELETE` call.

3. **Visible Audience Checkboxes & Unified Gold M3 Polish**:
   - Ensure `.target-option` rows (`کاربران`, `مدیران`, `حسابداران`, `مشتریان`) render `AppCheckbox` prominently inside >=48px M3 tonal filter cards (`surface-container-low` → `secondary-container` + `on-secondary-container` when selected, clear focus ring).
   - Replace ALL remaining non-M3 or legacy hardcoded palette rules in `<style scoped>` with unified Gold M3 tokens (`--md-sys-*`, `--md-ext-*`), ensuring Light + Dark AA contrast, >=48px touch targets on buttons/tabs/history toggles/edit icon buttons, and `@media (prefers-reduced-motion: reduce)`.
   - Preserve ALL required guard markers and test hooks:
     - `message-mode-button--market`, `message-mode-button--chat`
     - `data-test="message-mode-market"`, `data-test="message-mode-chat"`, `role="tab"`, arrow/Home/End keyboard handling
     - `data-test="active-market-message"`, `data-test="market-history-list"`, `data-test="market-composer-card"`, `data-test="broadcast-panel"`
     - `publishMarketMessage`, `publishBroadcastMessage`, `history-item--compact`
     - Zero `--ui-v2-`, zero `data-ui-system`, zero `comfortable-target`.

---

## Deliverable 3 — Upgrade `src/components/TradingSettings.vue` (+ `TradingSettings.test.ts`)

Read `src/components/TradingSettings.vue` (entire file, especially L250–410 and `<style scoped>` L915–1228) and `src/components/TradingSettings.test.ts` before editing.

1. **Replace Native Calendar Override `confirm()` with `AppConfirmDialog`**:
   - Replace the final native browser `if (!confirm('آیا از حذف این استثنای تقویمی مطمئن هستید؟'))` in `deleteOverride` with an `<AppConfirmDialog tone="danger">` (tracking `pendingDeleteOverrideId`, busy state, error feedback, and Escape/cancel recovery) — matching the pattern already used for reset confirmation.
   - Update `src/components/TradingSettings.test.ts` (`'creates, edits, and deletes market calendar overrides'`) to confirm via `.ui-confirm-dialog` instead of asserting `window.confirm`, and ensure `window.confirm` is NOT called anywhere in `TradingSettings.vue`.

2. **Compact M3 Weekday Toggle Chips & Numeric Input Modes**:
   - Style `.weekday-grid` and `.weekday-chip` with `>=48px` min-block-size, clean RTL flex/grid wrapping, clear border + tonal active fill (`--md-sys-color-secondary-container` / `--md-sys-color-on-secondary-container`), and visible `<AppCheckbox :data-testid="\`weekday-${option.value}\`" class="weekday-checkbox">`.
   - Add `inputmode="numeric"` to numeric `<AppInput>` controls in `TradingSettings.vue`.
   - Polish visual separation between Core Settings (`دعوت‌نامه`, `لفظ معاملاتی`, `محدودیت منقضی کردن`, `امنیت و نشست‌ها`) and Market Schedule / Calendar Overrides (`برنامه بازار`, `استثناهای تقویمی بازار`) using unified Gold M3 tonal containers (`--md-sys-color-surface-container-low`, `--md-sys-color-surface-container`, `--md-sys-color-outline-variant`, `--md-sys-shape-corner-large`), Light + Dark AA contrast, >=48px action buttons, and reduced-motion rules.

3. **Critical Guard Preservations**:
   - **DO NOT** add `arrow-key-navigation` to `<JalaliDatePicker>` in `TradingSettings.vue` (`stage4-protected-surface-guard.mjs` checks that `TradingSettings` stays at `1/4` opt-in).
   - Keep zero `--ui-v2-` and zero `data-ui-system` markers.
   - Keep all existing IDs, classes, and `data-testid` hooks: `#trading-settings-invitation-header` (`aria-expanded="false"` initially), `#trading-settings-market-schedule-header`, `#trading-settings-market-calendar-header`, `.settings-section__header`, `.settings-input`, `.is-default`, `.settings-button.settings-button--primary.footer-control`, `.settings-button.settings-button--danger.footer-control`, `.settings-viewport-toast--success`, `.settings-load-retry`, `[data-testid="market-state-card"]`, `[data-testid="market-override-row"]`, `[data-testid="weekday-*"]`, `[data-testid="override-*"]`.

---

## Deliverable 4 — Register Reviewed Stage 7B M3 Dispositions in Protected-Surface Guards

Read `frontend/scripts/lib/stage4-protected-surface-guard.mjs`, `frontend/scripts/check-stage4-protected-surfaces.mjs`, and `frontend/scripts/stage4-protected-surface-guard.test.mjs` carefully around AdminMessages, TradingSettings, and Messenger dispositions.

Preserve ALL existing historical constants and baseline assertions untouched! Add exact reviewed Stage 7B M3 successor dispositions AFTER finalizing edits to `AdminMessagesView.vue`, `TradingSettings.vue`, and `CreateChannelView.vue` (compute exact SHA256s/byte counts with Node `crypto` — NEVER guess hashes!):

1. **`AdminMessagesView.vue` (`NATIVE_M3_ADMIN_MESSAGES_KIND = 'native-m3-admin-messages-v1'`)**:
   - Export `NATIVE_M3_ADMIN_MESSAGES_KIND`, `NATIVE_M3_ADMIN_MESSAGES_SHA256`, and `assertNativeM3AdminMessagesDisposition(source)`:
     - Verifies all `NATIVE_APP_ADMIN_MESSAGES_REQUIRED_MARKERS`, `<AppConfirmDialog`, `--md-sys-`, NO `--ui-v2-`/`data-ui-system`, NO `comfortable-target`, and exact SHA256.
   - Update `resolveAdminMessagesDisposition(source)` to check `stage4-baseline` → `NATIVE_APP_ADMIN_MESSAGES_VISUAL_KIND` → `NATIVE_M3_ADMIN_MESSAGES_KIND`, and update `check-stage4-protected-surfaces.mjs` to print a clear `PASS native-m3-admin-messages-v1 (...)` line.

2. **`TradingSettings.vue` (`NATIVE_M3_TRADING_SETTINGS_KIND = 'native-m3-trading-settings-v1'`)**:
   - Export `NATIVE_M3_TRADING_SETTINGS_KIND`, `NATIVE_M3_TRADING_SETTINGS_SHA256`, and `assertNativeM3TradingSettingsDisposition(source)`:
     - Verifies NO `STAGE6_TRADING_SETTINGS_REMOVED_RESET_CONFIRM` AND NO `STAGE6_TRADING_SETTINGS_PROTECTED_CALENDAR_CONFIRM` AND NO raw `confirm(`, YES `<AppConfirmDialog` + `requestResetConfirmation`, NO `arrow-key-navigation`, NO `--ui-v2-`/`data-ui-system`, preserves schedule/calendar headers (`trading-settings-market-schedule-header`, `trading-settings-market-calendar-header`), uses `--md-sys-`, and matches exact SHA256.
   - Update `resolveTradingSettingsDisposition(source)` to check `stage4-baseline` → `STAGE6_TRADING_SETTINGS_RESET_DIALOG_KIND` → `NATIVE_APP_TRADING_SETTINGS_VISUAL_KIND` → `NATIVE_M3_TRADING_SETTINGS_KIND`, and update `check-stage4-protected-surfaces.mjs`.

3. **`CreateChannelView.vue` inside the 85-file Messenger runtime (`NATIVE_M3_CREATE_CHANNEL_KIND = 'native-m3-create-channel-v1'`)**:
   - Notice in `resolveMessengerRuntimeDisposition(entries)`:
     - The OTHER 84 Messenger files must stay byte-locked until Stage 9! Export constants referencing the Stage 9-locked baseline or per-file check ensuring that every file in `entries` EXCEPT `frontend/src/components/CreateChannelView.vue` matches its exact pre-Stage-7B (`NATIVE_APP_MESSENGER_CONTEXT_MENU_GEOMETRY_EVIDENCE`) SHA256 (or verify exact 85-file `count: 85`, exact `pathSetSha256: 'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`, exact `CreateChannelView.vue` SHA256 + `--md-sys-` + `<AppConfirmDialog` + no `role=` on `<AppEmptyState>` + no `HelpPopover` + no `--ui-v2-`/`data-ui-system`, and exact 85-file combined `sha256` & `contentBytes`)!
     - Because checking exact combined `sha256` across all 85 files ALSO implicitly locks the other 84 files (if combined 85-file `sha256` is fixed AND `CreateChannelView.vue` SHA256 is fixed, not a single byte in the other 84 files can change without failing the guard!), assert BOTH the exact `CreateChannelView.vue` SHA256 AND the exact 85-file `NATIVE_M3_CREATE_CHANNEL_EVIDENCE` (`count: 85`, `contentBytes`, `pathSetSha256`, `sha256`)!
   - Update `resolveMessengerRuntimeDisposition(entries)` to try `assertNativeM3CreateChannelDisposition(entries)` after `native-app-messenger-visual-v1`, and update `check-stage4-protected-surfaces.mjs`.

4. **Update `frontend/scripts/stage4-protected-surface-guard.test.mjs`**:
   - Keep all historical assertions intact and update/extend the disposition tests so `npm run guard:ui` AND `vitest run` pass cleanly with negative-drift tests still proving arbitrary drift fails closed!

---

## Verification (Mandatory Before Finishing)

Run all 4 gates from `/root/trading-bot/wt-m3-unification/frontend` and verify every single one exits 0:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH" npm run guard:ui
PATH="/root/.local/share/node-m3/bin:$PATH" npm run test:unit:run
PATH="/root/.local/share/node-m3/bin:$PATH" npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage7b PATH="/root/.local/share/node-m3/bin:$PATH" npm run build
```

Reminder: **DO NOT commit**. Leave changes cleanly in the working tree for Gemini forensic review.
