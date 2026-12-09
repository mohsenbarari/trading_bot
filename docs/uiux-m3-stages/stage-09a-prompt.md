# Stage 9A: Unified Gold M3 Messenger Core, `:root` Token Bridge, `P0-1` XSS Fix, and Desktop 2-Pane Split View

You are executing **Stage 9A** of the Unified Gold Material Design 3 (M3) & Information Architecture overhaul in the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

Always prepend Node v24.22.1 to `PATH` for every Node/npm command:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH"
```

Do NOT commit your edits. Leave all verified Stage 9A changes uncommitted in `/root/trading-bot/wt-m3-unification` so the reviewer can perform a line-by-line forensic audit before committing.

---

## Strict Frozen Boundaries & Messenger Invariants (NON-NEGOTIABLE)

1. **DO NOT modify** any Market files (`src/views/MarketView.vue`, `src/components/OffersList.vue`, `src/components/OfferCard*`, `src/views/DashboardView.vue`, `src/components/ui/AppFilterChips.vue`), `src/router/index.ts` (30 routes), or Stage 7B protected files (`CreateChannelView.vue`, `AdminMessagesView.vue`, `TradingSettings.vue`).
2. **Preserve ALL Frozen Messenger Protocol & Rollback Contracts**:
   - Keep `messenger_ui_version = 'legacy'` default, `data-messenger-ui-version`, and `legacy-default` rollback gate untouched.
   - Keep ALL REST/WS schemas, endpoints, negative room keys (`-chatId`), `album_id + album_index` grouping/selection rules, resumable upload batches, media download queues, IndexedDB store schemas/keys, and role/permission checks 100% untouched.
3. **Preserve the EXACT 85-File Messenger Runtime Path Set**:
   - Do **NOT** delete unused files (`LocationViewerModal.vue`, `ChatSkeleton.vue`, `ConversationSkeleton.vue`) and do **NOT** create new `.vue`/`.ts`/`.css` files inside `src/components/chat/`, `src/views/`, or `src/services/chat/` so `count === 85` and `pathSetSha256 === 'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'` remain intact! (Adding new `.test.ts` files is allowed because test files are excluded from runtime path sets.)
4. **Prohibited Markers Inside Messenger**:
   - Keep ZERO `--ui-v2-` or `data-ui-system` markers anywhere inside Messenger files.
   - Keep all required guard markers untouched (`album_id`, `album_index`, `data-messenger-ui-version`, `legacy-default`, `aria-label="بازگشت"`, `aria-label="جستجو"`, `aria-label="گزینه‌های بیشتر"`, `aria-label="شروع گفتگوی جدید"`).

---

## Deliverable 1 — Bridge `src/styles/messenger-design-tokens.css` to `:root` Gold M3

Read `src/styles/messenger-design-tokens.css` and `src/styles/m3/tokens.css` before editing.

1. **Move `--messenger-*` variables to `:root`** (keeping `.messenger-page, .messenger-refactor-shell` for `font-family` and shell typography):
   - Moving tokens to `:root` ensures `<Teleport to="body">` Messenger modals/menus/lightbox inherit all Light & Dark tokens!
2. **Bridge ALL Messenger colors exclusively to `--md-sys-*` / `--md-ext-*`** (no hardcoded `#...` palette hexes; automatic Light + Dark theme support):
   - Define the previously missing variables:
     - `--messenger-text-secondary: var(--md-sys-color-on-surface-variant);`
     - `--messenger-panel-bg: var(--md-sys-color-surface-container-low);`
   - Fix the `2.15:1` white-on-amber sent-bubble contrast:
     - `--messenger-bubble-sent: var(--md-sys-color-primary);`
     - `--messenger-bubble-sent-text: var(--md-sys-color-on-primary);` (guarantees >=4.5:1 AA contrast in BOTH Light `#8c5a00`/`#ffffff` and Dark `#f2bf4e`/`#422a00`!)
     - `--messenger-bubble-received: var(--md-sys-color-surface-container-high);`
     - `--messenger-bubble-received-text: var(--md-sys-color-on-surface);`
   - Map all remaining palette roles (`--messenger-surface-page: var(--md-sys-color-surface)`, `--messenger-surface-panel: var(--md-sys-color-surface-container-low)`, `--messenger-surface-muted: var(--md-sys-color-surface-container)`, `--messenger-border-subtle: var(--md-sys-color-outline-variant)`, `--messenger-text-strong: var(--md-sys-color-on-surface)`, `--messenger-text-muted: var(--md-sys-color-on-surface-variant)`, `--messenger-accent: var(--md-sys-color-primary)`, `--messenger-accent-strong: var(--md-sys-color-primary)`, `--messenger-chat-link: var(--md-sys-color-primary)`, `--messenger-danger: var(--md-sys-color-error)`, `--messenger-warning: var(--md-ext-color-warning)`, `--messenger-success: var(--md-ext-color-success)`, `--messenger-overlay-*` using `color-mix(in srgb, var(--md-sys-color-scrim) ...)`).
3. **Reduced motion**: ensure `@media (prefers-reduced-motion: reduce)` collapses transitions/animations on `.messenger-page *`, `.messenger-refactor-shell *`, AND teleported chat overlay classes!

---

## Deliverable 2 — Fix `P0-1` DOM XSS in `src/components/chat/ChatSearchGlobalList.vue` (+ Unit Test)

Read `src/components/chat/ChatSearchGlobalList.vue` completely before editing.

1. **Eliminate `v-html` XSS completely**:
   - Remove `v-html="highlightText(msg.content)"` and `highlightText()`.
   - Add a safe pure helper `getHighlightedParts(text: string | undefined): Array<{ text: string; highlight: boolean }>` using `searchQuery` case-insensitive regex escaping (splitting plain strings and matching substrings into data segments without EVER generating HTML strings!).
   - Render safely via Vue text interpolation:
     ```html
     <div class="conv-preview">
       <template v-for="(part, index) in getHighlightedParts(msg.content)" :key="index">
         <mark v-if="part.highlight" class="s-highlight">{{ part.text }}</mark>
         <template v-else>{{ part.text }}</template>
       </template>
     </div>
     ```
2. **M3 Styling & Spacing**:
   - Replace ALL hardcoded hex/rgba colors with `--messenger-*` / `--md-sys-*` tokens (`--md-sys-color-surface`, `--md-sys-color-surface-container-low`, `--md-sys-color-on-surface`, `--md-sys-color-primary-container` / `--md-sys-color-on-primary-container` for `.conv-avatar`, `--md-sys-color-error-container` / `--md-sys-color-on-error-container` for `.deleted-badge-list`, and AA-safe `<mark class="s-highlight">` using `background: var(--md-sys-color-primary-container); color: var(--md-sys-color-on-primary-container);`).
   - Add top padding/clearance so results never tuck under a sticky/fixed header (`padding-top: calc(var(--messenger-header-height, 56px) + env(safe-area-inset-top, 0px))` or check how `ChatSearchGlobalList` sits inside `ChatView`/`ConversationListContainer` and `ChatRoomContainer` — if `ChatHeader` is in normal flex flow vs fixed, inspect first! Notice `ChatView` lays out `ChatHeader` as a flex/sticky child: let's inspect `ChatHeader.vue` `position` CSS before adding large `padding-top`, just keep clean `padding-block: 0.5rem;` + `min-height: 48px;` touch target on `.conversation-item`!).
   - Add `@media (prefers-reduced-motion: reduce)` rule for `.conversation-item`.
3. **Create `src/components/chat/ChatSearchGlobalList.test.ts`**:
   - Assert XSS payload `<img src=x onerror=alert(1)> <script>window.__xss=1</script>سلام` renders as literal text with zero `<img>` or `<script>` DOM elements (`wrapper.find('img').exists() === false`, `wrapper.find('script').exists() === false`), while matching query `'سلام'` highlights inside `<mark class="s-highlight">`.

---

## Deliverable 3 — `ChatHeader.vue`, `ChatView.vue`, `ChatRoomContainer.vue`, `ChatEmptyState.vue`

Read `ChatHeader.vue`, `ChatRoomContainer.vue`, `ChatEmptyState.vue`, and `ChatView.vue` (lines 4030–4517 + header/split styles) completely before editing!

1. **`src/components/chat/ChatHeader.vue`**:
   - Remove all 3 unregistered `v-click-outside="closeMenuAndRestoreFocus"` directives (lines 141, 180, 227) and verify the existing `.menu-overlay` covers outside-click cleanly in all 3 dropdown menus (keeping Escape key focus restore intact!).
   - Fix iOS notch / status bar overlap: ensure `.chat-header` includes `padding-top: env(safe-area-inset-top, 0px);` and `min-height: calc(var(--messenger-header-height, 56px) + env(safe-area-inset-top, 0px));` (adjusting internal sizing cleanly so controls stay vertically centered!).
   - Replace hardcoded palette hexes/rgba in `<style scoped>` with `--messenger-*` / `--md-sys-*` / `--md-ext-*` tokens (Light + Dark AA contrast, >=48px touch targets on `.header-btn`, `.header-menu-item`, `.back-btn`, etc., preserving `aria-label="بازگشت"`, `aria-label="جستجو"`, `aria-label="گزینه‌های بیشتر"`).

2. **Desktop `>=1024px` 2-Pane Split View (`ChatView.vue`, `ConversationListContainer.vue`, `ChatRoomContainer.vue`, `ChatEmptyState.vue`)**:
   - **`ChatRoomContainer.vue`**:
     - Fix the `v-if / v-else` pairing bug around `<ChatEmptyState>` (lines 32–44)! Currently line 32 has `<ChatEmptyState v-if="!state.selectedUserId" />` as a standalone `v-if`, while line 43 `<div v-else class="chat-content">` pairs with line 34 `<ChatSearchGlobalList v-if="...">`! Wrap lines 34–630 inside `<template v-else>` so when `!state.selectedUserId`, ONLY `<ChatEmptyState />` renders (never an empty chat message container + `ChatInputBar`)!
     - Fix **hidden sticky date chips**: update `.sticky-date` `top` so sticky date badges clear both `ChatHeader` (plus `env(safe-area-inset-top, 0px)`) and optional `.pinned-message-banner` cleanly; style `.date-separator button` with unified M3 tonal tokens (`background: var(--md-sys-color-surface-container-highest); color: var(--md-sys-color-on-surface); border: 1px solid var(--md-sys-color-outline-variant);`) instead of washed-out `rgba(0,0,0,0.15)` white text!
     - Replace all hardcoded hexes (`#5f6d79`, `#f59e0b`, `#7f1d1d`, etc.) in `ChatRoomContainer.vue` `<style scoped>` with `--messenger-*` / `--md-sys-*` tokens.
   - **`ChatEmptyState.vue`**:
     - Upgrade `.no-selection-placeholder` and `<p>` from `#f5f5f5` / `#e0e0e0` / `#79828b` to unified Gold M3 tonal empty state (`--md-sys-color-surface`, `--md-sys-color-surface-container-low`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, subtle M3 Lucide icon `<MessageSquare>`/`<MessagesSquare>`).
   - **`ConversationListContainer.vue`**:
     - Add optional prop `desktopSplit?: boolean`. When `desktopSplit` is true, keep rendering `<ChatSearchGlobalList v-if="isSearchActive">` / `<ChatConversationList v-else>` EVEN when `selectedUserId` is selected, so the sidebar conversation list remains visible alongside the active conversation pane! When `desktopSplit` is false (default / `<1024px` mobile), keep the exact `!selectedUserId` behavior.
   - **`ChatView.vue`**:
     - Track reactive `isDesktopSplit` via `window.matchMedia('(min-width: 1024px)')` listener (cleaned up in `onUnmounted`; defaults safely to `false` if `window.matchMedia` is absent so existing single-pane Vitest suites stay 100% intact!).
     - Render `<div v-else class="chat-workspace" :class="{ 'chat-workspace--split': isDesktopSplit }">` containing `<ConversationListContainer v-if="!selectedUserId || isDesktopSplit" :desktopSplit="isDesktopSplit" ... />` and `<ChatRoomContainer v-if="selectedUserId || isDesktopSplit" ... />` (keeping `<ChatHeader>` and `<div v-if="selectedUserId && pinnedMessage">` cleanly aligned — let's make `.chat-workspace--split` a 2-column RTL CSS grid/flex layout (`grid-template-columns: minmax(320px, 360px) minmax(0, 1fr);`) with `.chat-workspace__sidebar` having `border-inline-end: 1px solid var(--md-sys-color-outline-variant);` and `.chat-workspace__main` owning the right-pane content!).
     - Replace ALL hardcoded hexes/rgba/blue/red (`#fff`, `#64748b`, `#e0f2fe`, `#075985`, `#b91c1c`, `#f59e0b`, `111827`) and `vh` units (`dvh`) in `ChatView.vue` `<style scoped>` with unified Gold M3 tokens (`--messenger-*`, `--md-sys-*`), and update `ChatView.test.ts` + add a test verifying desktop split (`matchMedia` -> `true`) mounts sidebar + `ChatEmptyState` simultaneously!

---

## Deliverable 4 — `ChatConversationList.vue`, `ChatMessageItem.vue`, `ChatAlbumLayout.vue`

Read each file carefully before editing!

1. **`src/components/chat/ChatConversationList.vue`**:
   - **Fix long-press pointer/scroll hazard**:
     - Remove duplicate `@pointerup.stop.prevent="emitConversationAction(action.key)"` on `.menu-action` (line 694) leaving `@click.stop.prevent` so menu actions never double-fire on mobile taps!
     - Attach `@scroll.passive="cancelLongPress"` on the scrollable list container so scrolling cancels long-press cleanly; cancel `longPressTimer` reliably in `onBeforeUnmount`; ensure `suppressClickConversationId` auto-clears via bounded timeout (`300ms`, cleared in `onBeforeUnmount`) if the OS suppressed click after long-press so a subsequent tap never gets swallowed!
   - Replace ALL hardcoded hexes/blue/green colors and stray styles with `--messenger-*` / `--md-sys-*` tokens (`fab-new-chat` uses M3 FAB `--md-sys-color-primary-container` / `--md-sys-color-on-primary-container` with `>=56px` M3 FAB size, preserving `aria-label="شروع گفتگوی جدید"`). Keep >=48px touch targets on rows, menu actions, and show-more button.

2. **`src/components/chat/ChatMessageItem.vue`**:
   - **Remove janky mount `animation: slideIn ...`** (line 1902) and `@keyframes slideIn` so opening or scrolling conversations never triggers bounce jitter!
   - Smooth swipe-to-reply transition using M3 emphasized decelerate (`var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate)`) disabled under `@media (prefers-reduced-motion: reduce)`.
   - Fix bubble colors & stray palette hexes: use `--messenger-bubble-sent` + `--messenger-bubble-sent-text` and `--messenger-bubble-received` + `--messenger-bubble-received-text`, upgrade management message banner, group sender names, reply quote bars, links, checkmarks, timestamps, and selection icons to unified `--messenger-*` / `--md-sys-*` / `--md-ext-*` tokens (zero `#fff`, `#f59e0b`, `#7c8793`, or emerald gradients).

3. **`src/components/chat/ChatAlbumLayout.vue`**:
   - **Fix broken cancel-download**: replace `.album-download-progress-overlay` click div (`pointer-events: none` at L555!) with an interactive `<button type="button" class="album-download-progress-overlay" aria-label="لغو دانلود" @click.stop="emit('cancel-download', cell.item.msg)">` with `pointer-events: auto; cursor: pointer;`, ensuring users can click/tap to cancel an in-flight album download while keeping inner `.album-download-progress-shell` centered and visually crisp!
   - Upgrade hardcoded focus/selection colors (`rgba(251,191,36,...)`, `#f59e0b`, `#ffffff`) to `--messenger-*` / `--md-sys-*` tokens.

---

## Deliverable 5 — Register Stage 9A Guard Disposition (`stage4-protected-surface-guard.mjs`)

1. Preserve ALL existing historical constants (`MESSENGER_RUNTIME_BASELINE`, `STAGE6_MESSENGER_URL_PRIVACY_*`, `STAGE8_*`, `NATIVE_APP_MESSENGER_*`, `NATIVE_M3_CREATE_CHANNEL_*`) untouched!
2. Compute exact `contentBytes` & `sha256` across the 85 Messenger runtime files after Stages 9A edits complete, and add `NATIVE_M3_MESSENGER_KIND = 'native-m3-messenger-v1'` + `NATIVE_M3_MESSENGER_EVIDENCE` (`count: 85`, `pathSetSha256: 'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`, exact `contentBytes` & `sha256`) and `assertNativeM3MessengerDisposition(entries)`:
   - Verifies all `NATIVE_APP_MESSENGER_VISUAL_REQUIRED_MARKERS`
   - Verifies zero `--ui-v2-` and zero `data-ui-system`
   - Verifies `ChatSearchGlobalList.vue` does NOT contain `v-html` (enforces `P0-1` XSS fix!)
   - Verifies `messenger-design-tokens.css` defines `:root` bridge & `--md-sys-`
   - Asserts exact 85-file combined evidence!
3. Wire into `resolveMessengerRuntimeDisposition`, `check-stage4-protected-surfaces.mjs`, and `stage4-protected-surface-guard.test.mjs`.

---

## Verification (Mandatory Before Finishing)

Run all 4 gates from `/root/trading-bot/wt-m3-unification/frontend` and confirm exit 0:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH" npm run guard:ui
PATH="/root/.local/share/node-m3/bin:$PATH" npm run test:unit:run
PATH="/root/.local/share/node-m3/bin:$PATH" npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage9a PATH="/root/.local/share/node-m3/bin:$PATH" npm run build
```

Reminder: Do NOT commit. Leave all Stage 9A changes uncommitted for Gemini forensic audit.
