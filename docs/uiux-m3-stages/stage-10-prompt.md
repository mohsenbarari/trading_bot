# Stage 10: Unified Gold M3 Market Visual Harmonization, Balanced Offer Card Density & Dynamic Graphics Craft

Execute Stage 10 in `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
Always prepend Node 24 to `PATH` before any Node/npm/npx command:
```bash
export PATH="/root/.local/share/node-m3/bin:$PATH"
```
Do **not** run `git commit` at the end; leave all changes cleanly in the working tree for deep forensic and visual Playwright audit.

---

## Non-Negotiable Frozen Trading & Contract Invariants
1. **Stay strictly inside `/root/trading-bot/wt-m3-unification`**: never touch `/root/trading-bot/trading_bot`, live `.env`, Docker containers, or systemd units.
2. **DO NOT edit** these files:
   - `frontend/src/components/ui/AppFilterChips.vue` (its SHA256 `66c9f96d8bab76b8ff6a2b055b77f2b4e4645512650fc8fbf12096e3881a9920` is pinned in `MarketAPlusCContract.test.ts:72`),
   - `frontend/src/router/uiRouteContract.ts` (`/market` stays `FULL` / `protected-legacy` / `v2Scope: OFF`),
   - `frontend/src/composables/useOffers.ts`, `frontend/src/composables/useMarketRuntime.ts`, `frontend/src/utils/offerDraftText.ts`, `frontend/src/utils/settlementType.ts`,
   - ANY Messenger file or `CreateChannelView.vue`,
   - `frontend/src/views/MarketAPlusCContract.test.ts` — **ALL 173 lines MUST pass 100% untouched!**
3. **Preserve 100% of Trading Semantics & Selectors**:
   - Keep silent first-page offer refresh, text-only composer + `'نشد'` parsing, server-authoritative zero-origin overtime meter (`isOvertimePhase(offer) ? 100 - remainingPercent : remainingPercent`), 2-tap local confirm + idempotency key, Settings-only overtime preference (NO overtime toggle on `/market`), responder inversion vs. uninverted preview, buy=green / sell=red & cash=amber / tomorrow=sky semantics, session-blocks-overtime priority, Today's trades horizontal row on Home, canonical Toman units, and ALL `data-test` attributes.
   - Do **not** add `font-family: 'Vazirmatn'` or `app-route--persian-typography` inside Market SFCs (Vazirmatn already cascades from `body`).
   - Do **not** introduce `offer-decision-panel`, `market-overtime-pref`, `buy-column`, `sell-column`, `split-dashboard`, `offer-deadline-perimeter`, `offer-trade-rail`, `data-test="offer-deadline-label"`, or `'⏳'`.
   - Preserve exact contract strings/fragments checked by `MarketAPlusCContract.test.ts` and `assertMarketHistoryUniformLiveSemantics`:
     - In `OffersList.vue`: keep `padding: 8px 9px 9px;` on `.offer-card-inner`, `min-height: 44px` on `.trade-btn`, NO `transition:` inside `.offer-deadline-meter__value { ... }`, `--market-focus-ring: var(--ds-primary-800)`, `transform: scaleX(var(--t-ratio, 1))`, `overtime-hourglass-turn`, `aria-label="وقت اضافه"`, all exact history CSS bounds (`--history-card-min-block-size: 8.75rem`, `min-block-size: calc(var(--history-card-min-block-size) - 2px)`, `0 -8px 18px -8px color-mix(in srgb, var(--ds-text-primary) 55%, transparent)`, `--history-card-min-block-size: 5.1875rem`, `grid-template-columns: minmax(6.5rem, 1fr) auto;`, `grid-template-columns: minmax(19rem, 0.92fr) minmax(0, 1.08fr);`, `overflow-wrap: anywhere;`), AND keep `'باقی‌مانده'` and `'قیمت هر عدد'` rendered in DOM text for `OffersList.test.ts`.
     - In `MarketView.vue`: keep `--market-rail-max: var(--ds-page-max-width)`, `--market-focus-ring: var(--ds-primary-800)`, and keep `@media (min-width: 1024px) { ... --market-rail-max: 60rem; ... }` as the **LAST** CSS block before `</style>` (never referencing `--ds-page-max-width` inside that last `@media` block).
     - Keep `check-ui-ux-guards.mjs` passing across `DashboardView.vue`, `MarketView.vue`, and `OffersList.vue`: NO `#15803d`, `#16a34a`, `#22c55e`, `#065f46`, `#047857`, `#b91c1c`, `#dc2626`, `#ef4444`, `#991b1b`, NO Tailwind `text/bg/border/from/via/to-(green|emerald|red|rose)-*` utility classes, and NO undefined `--ds-*` tokens!
     - Keep `OfferPreviewModal.vue` & `TradeLotSuggestionAlert.vue` retaining `outline: 2px solid var(--ds-primary-800)` and `if (!props.show || event.key !== 'Escape') return`.
     - Keep `<AppEmptyState>` in `MarketView.vue` free of explicit `role=` (preserving `AppPrimitives.test.ts` exact opt-in count `19`).

---

## Target Files & Detailed High-Craft M3 Requirements

### 1. `frontend/src/App.vue`
- Update `.app-route-scroll--market-frozen` (line ~278): replace `background: linear-gradient(160deg, #fefce8 0%, #ffffff 40%, #fffbeb 100%);` with `background: var(--md-sys-color-surface);` so `/market` integrates seamlessly in both Light & Dark M3 themes.

### 2. `frontend/src/components/OffersList.vue` — OWNER'S #1 PRIORITY (Card Density + Dynamic M3 Graphics)
- **Balanced Card Height & Density (`~4.5–5` active offer cards cleanly visible on `390×844` mobile)**:
  - Keep `.offer-card-inner { padding: 8px 9px 9px; }`.
  - Refine `.offer-main` on mobile (`<1024px`) from a tall 3-row stack into a tight, breathable **2-column horizontal grid** (`grid-template-columns: minmax(0, 1fr) auto; align-items: center; column-gap: 0.6rem; row-gap: 0.16rem;`):
    - Start column: bold `.commodity` title (`font-size: 13.5px`, `font-weight: 800`, `color: var(--md-sys-color-on-surface)`, `line-height: 1.3`, `min-width: 0`).
    - End column: `.offer-metrics` (`display: flex; align-items: flex-end; justify-content: flex-end; gap: 0.55rem; flex-wrap: nowrap;`) placing `.offer-remaining` (`9.5px` `--md-sys-color-on-surface-variant` `"باقی‌مانده"` label stacked tightly above the crisp M3 tonal `.quantity-badge` pill with `font-variant-numeric: tabular-nums`) beside `.offer-price-block` (`9.5px` `--md-sys-color-on-surface-variant` `"قیمت هر عدد"` label stacked tightly above bold Gold `var(--md-sys-color-primary)` `13.5px` `tabular-nums` price + `"تومان"`).
    - Keep spacing crisp without cramping or dead whitespace (total active card height ~130–140px with `8px` `.offers-list` gap so **4.5–5 active offer cards** appear cleanly on `390×844`).
- **Dynamic Highest-Craft Gold M3 Graphics (Light + Dark AA)**:
  - Tonal elevated card surfaces: `.offer-card-wrap` uses `--md-sys-shape-corner-large` (`16px`) and `1px solid var(--md-sys-color-outline-variant)` (blending subtly with `--t-color` when timer is active); `.offer-card-inner` uses `var(--md-sys-color-surface-container-low)`, subtle top specular hairline, and crisp directional `3px` inline-start semantic accent (`border-inline-start: 3px solid var(--md-ext-trade-buy-solid)` on `.offer-card-inner.buy`, `border-inline-start: 3px solid var(--md-ext-trade-sell-solid)` on `.offer-card-inner.sell`).
  - Buy/Sell role badges: `.role-badge.buy` uses `--md-ext-trade-buy-bg` / `--md-ext-trade-buy-text`; `.role-badge.sell` uses `--md-ext-trade-sell-bg` / `--md-ext-trade-sell-text` + subtle tonal border.
  - **AA-Safe Tactile Trade Buttons** (keep `.trade-btn { min-height: 44px; }`!):
    - `.trade-btn.buy`: `background: linear-gradient(135deg, var(--md-ext-trade-buy-solid), color-mix(in srgb, var(--md-ext-trade-buy-solid) 86%, var(--md-sys-color-on-surface))); color: var(--md-ext-trade-buy-on-solid); box-shadow: 0 2px 6px var(--md-ext-trade-buy-shadow);`
    - `.trade-btn.sell`: `background: linear-gradient(135deg, var(--md-ext-trade-sell-solid), color-mix(in srgb, var(--md-ext-trade-sell-solid) 86%, var(--md-sys-color-on-surface))); color: var(--md-ext-trade-sell-on-solid); box-shadow: 0 2px 6px var(--md-ext-trade-sell-shadow);`
    - **FIX 2.14:1 contrast `.trade-btn.pending`**: `background: var(--md-sys-color-primary); color: var(--md-sys-color-on-primary); box-shadow: 0 0 0 2px var(--md-sys-color-primary-container), 0 4px 12px color-mix(in srgb, var(--md-sys-color-primary) 28%, transparent);` + smooth pulse animation (disabled in `prefers-reduced-motion`).
    - Tactile active press (`transform: scale(0.97)` under `@media (prefers-reduced-motion: no-preference)`), crisp `filter: brightness(1.04)` hover.
    - `.cancel-own-offer-btn`: `background: var(--md-sys-color-error-container); color: var(--md-sys-color-on-error-container); border-color: color-mix(in srgb, var(--md-sys-color-error) 35%, transparent);`
  - **Dynamic Deadline Meter & Overtime Hourglass**:
    - Track: `height: 6px; border-radius: 999px; background: var(--md-sys-color-surface-container-highest);`
    - Progress value (**.offer-deadline-meter__value** MUST NOT contain `transition:`!): `background: linear-gradient(90deg, color-mix(in srgb, var(--t-color) 74%, var(--md-sys-color-surface-bright)), var(--t-color)); box-shadow: 0 0 10px color-mix(in srgb, var(--t-color) 32%, transparent); transform: scaleX(var(--t-ratio, 1)); transform-origin: right center;`
    - `.offer-overtime-sticker`: tactile warning M3 capsule (`background: var(--md-ext-color-warning-container); color: var(--md-ext-color-on-warning-container); border: 1px solid color-mix(in srgb, var(--md-ext-color-warning) 55%, transparent);`) keeping `overtime-hourglass-turn` animation (disabled in `prefers-reduced-motion`).
    - **Smart rAF Loop**: Keep `requestAnimationFrame(tick)` running smoothly while at least one offer in `filteredOffers.value` has a timer (`hasTimer(offer)`) AND document is visible (`typeof document === 'undefined' || !document.hidden`). Pause automatically when no visible offer has an active timer or when `document.hidden === true`, and resume automatically via a `watch(hasAnyVisibleTimer, ...)` + `visibilitychange` listener (cleaned up in `onUnmounted`). Initialize `now.value = Date.now() / 1000` immediately on setup/mount so existing fake-timer Vitest tests continue working identically!
  - **History / Terminal Cards**: Replace hardcoded `#f8fafc` / `#475569` / `#cbd5e1` / raw white highlights with M3 tokens (`--md-sys-color-surface-container`, `--md-ext-color-success-container`, `--md-ext-color-on-success-container`, `--md-sys-color-outline-variant`, `--md-sys-color-on-surface-variant`) while preserving 100% of the literal CSS rules required by `MarketAPlusCContract.test.ts` and `assertMarketHistoryUniformLiveSemantics`!
  - Replace every remaining raw hex/rgba white/slate color in `OffersList.vue` (`--ds-*` aliases or `--md-sys-*`/`--md-ext-*` tokens) with M3 roles (zero hex literals anywhere in `OffersList.vue`).

### 3. Market UI Primitives (`frontend/src/components/ui/`)
- **`AppSettlementBadge.vue`**: bind `--cash` to `--md-ext-settlement-cash-bg` / `--md-ext-settlement-cash-text` / `color-mix(in srgb, var(--md-ext-color-warning) 42%, transparent)` and `--tomorrow` to `--md-ext-settlement-tomorrow-bg` / `--md-ext-settlement-tomorrow-text` / `color-mix(in srgb, var(--md-ext-color-info) 42%, transparent)` (AA-safe Light + Dark).
- **`AppOfferCustomerContext.vue`**: replace `#92400e`/`#1d4ed8`/raw `rgba` with `--md-ext-color-warning-container`/`--md-ext-color-on-warning-container` and `--md-ext-color-info-container`/`--md-ext-color-on-info-container`.
- **`AppOfferEmptyState.vue`**: unify onto `--md-sys-color-on-surface-variant`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-sys-shape-corner-large`.
- **`AppOfferLoadingSkeletonList.vue`**: realistic M3 Offer Card skeleton (`height: 134px`, `--md-sys-color-surface-container-low`, `--md-sys-color-outline-variant`, `--md-sys-shape-corner-large`, subtle M3 pulse disabled in `prefers-reduced-motion`, zero `rgba(255,255,255,0.5)`).
- **`AppOfferTradeErrorToast.vue`**: replace Tailwind `bg-gradient-to-r from-red-500 to-red-600 text-white` with scoped M3 error snackbar (`--md-sys-color-error-container`, `--md-sys-color-on-error-container`, `1px solid var(--md-sys-color-error)`, `--md-sys-elevation-level3`, `top: calc(1rem + env(safe-area-inset-top, 0px))` notch-safe).

### 4. `frontend/src/views/MarketView.vue`
- Unify ALL colors, surfaces, borders, text, shadows, and blur translucency onto Gold M3 tokens (`--md-sys-*` and `--md-ext-*`) — zero hardcoded hexes or raw white/slate `rgba` in Light OR Dark mode!
- Compact sleek `.market-header` (`padding: calc(0.65rem + var(--ds-safe-area-top, 0px)) 1rem 0.55rem; gap: 0.5rem;`) using `color-mix(in srgb, var(--md-sys-color-surface-container-low) 92%, transparent)` + `backdrop-filter: blur(16px)` + `1px solid var(--md-sys-color-outline-variant)` so maximum vertical height goes to the offer cards on `390×844` mobile!
- Dynamic pulsing live indicator dot on `.market-status-chip.is-open::before` (`background: var(--md-ext-market-open-text);` with gentle pulse ring, static under `@media (prefers-reduced-motion: reduce)`).
- **Filter Strip Overflow Fade Cue & Active Filter Reset Chip**:
  - Wrap `.market-filter-strip` (or apply CSS mask/fade edge cue on its container) so horizontal scroll affordance is visually clear when chips overflow.
  - Add computed `hasActiveMarketFilters = computed(() => filterType.value !== 'all' || settlementFilterType.value !== 'all' || commodityFilterType.value !== 'all')` and `resetMarketFilters()` resetting all three filters to `'all'`.
  - Render `<button v-if="hasActiveMarketFilters" type="button" class="market-reset-filters-btn" data-test="market-reset-filters" aria-label="پاک کردن فیلترهای فعال" @click="resetMarketFilters">پاک کردن فیلترها</button>` cleanly in the filter strip/bar with `min-height: 44px` and tonal M3 secondary/primary chip styling.
- **Composer Bar & Recent Offers Dropdown**:
  - `.market-action-bar`: translucent M3 `surface-container-low`, crisp `1px solid var(--md-sys-color-outline-variant)` top hairline, `--md-sys-elevation-level2`.
  - `.text-offer-input`: `font-size: 16px` (prevents iOS auto-zoom), `--md-sys-color-surface-container-high` pill input, `--md-sys-color-primary` focus ring.
  - `.send-btn`: vibrant Gold M3 `--md-sys-color-primary` / `--md-sys-color-on-primary` when enabled, clean disabled state via `--md-sys-color-surface-container-highest` / `--md-sys-color-on-surface-variant`.
  - `.recent-offers-dropdown`: `--md-sys-color-surface-container-high`, `--md-sys-color-outline-variant`, `--md-sys-elevation-level3`, `100dvh` safe height.
  - Remember: inside the **LAST** `@media (min-width: 1024px)` block right before `</style>`, keep `--market-rail-max: 60rem;` (NEVER reference `--ds-page-max-width` there!) and add `.market-action-bar { inset-inline-start: var(--m3-rail-width, 80px); }` so the composer bar never slides under the desktop RTL Navigation Rail.
  - Add `@media (prefers-reduced-motion: reduce)` rules covering `.market-status-chip`, `.recent-offers-toggle`, `.recent-offers-dropdown`, `.fade-*`, and `.recent-offer-item`.

### 5. Three Market Modals → Unified Gold M3 Responsive Bottom Sheets / Dialogs
- **`frontend/src/components/OfferPreviewModal.vue`**:
  - Import and wire `useOverlayA11y` (keeping Escape guarded by `!props.submitting`, clean focus management, and `role="dialog"` / `aria-modal="true"`).
  - Responsive M3 bottom sheet on `<640px` (`align-items: flex-end`, `border-radius: 28px 28px 0 0`, `max-height: 90dvh`, overflow-y scroll, `env(safe-area-inset-bottom)`) → centered `28px` M3 dialog on `>=640px`.
  - Replace ALL hardcoded hexes/rgba with Gold M3 tokens (`--messenger-overlay-medium`, `--md-sys-color-surface-container-low`, `--md-sys-color-surface-container`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-primary`, `--md-sys-color-on-primary`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-ext-color-info-container`/`--md-ext-color-on-info-container`, `--md-ext-color-warning-container`/`--md-ext-color-on-warning-container`, `--md-sys-color-error-container`/`--md-sys-color-on-error-container`).
  - **FIX 2.14:1 contrast `.offer-preview-confirm`**: use `var(--md-sys-color-primary)` background and `var(--md-sys-color-on-primary)` ink! Keep `outline: 2px solid var(--ds-primary-800)` and upgrade `.offer-preview-close` + action buttons to `min-width: 48px; min-height: 48px;` + add reduced-motion guards.
- **`frontend/src/components/CommodityInferenceSelectionModal.vue`**:
  - Import `useOverlayA11y` and wire Escape-to-cancel + focus restoration cleanly.
  - Responsive M3 bottom sheet on `<640px` → centered `28px` M3 dialog on `>=640px`, `max-height: 90dvh`, `env(safe-area-inset-bottom)`.
  - Eliminate ALL Tailwind blue (`#2563eb` / `#eff6ff`) and hardcoded hexes (`#fff`, `#0f172a`, `#475569`, `#f8fafc`, `#e2e8f0`) → unified Gold M3 (`--md-sys-color-primary`, `--md-sys-color-on-primary`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-sys-color-surface-container-low`, `--md-sys-color-surface-container`, `--md-sys-color-outline-variant`, `--md-sys-elevation-level3`).
  - Bump close button and action/option buttons to `min-width: 48px; min-height: 48px;`.
- **`frontend/src/components/TradeLotSuggestionAlert.vue`**:
  - Responsive M3 bottom sheet on `<640px` → centered `28px` M3 dialog on `>=640px`, `max-height: 90dvh`, `env(safe-area-inset-bottom)`.
  - Keep exact `if (!props.show || event.key !== 'Escape') return` handler and `outline: 2px solid var(--ds-primary-800)`.
  - Replace ALL hardcoded hexes (`#ffffff`, `#1f2937`, `#f3f4f6`, `#374151`, `#475569`, `#94a3b8`, `#d97706`, `#f59e0b`) with Gold M3 tokens; bind `.trade-suggestion-topbar.buy/sell` to `--md-ext-trade-buy-solid`/`--md-ext-trade-buy-on-solid` and `--md-ext-trade-sell-solid`/`--md-ext-trade-sell-on-solid`; **FIX `.trade-suggestion-lot-btn.pending`** to `background: var(--md-sys-color-primary); color: var(--md-sys-color-on-primary);` (**AA Light + Dark**).

### 6. Home Market Hero (`frontend/src/views/DashboardView.vue`)
- Upgrade ONLY the CSS inside `/* ═══ Hero Button ═══ */` (preserving all 6 Stage 3 section anchors!) to rich Gold M3 elevated tonal cards in BOTH Light & Dark themes:
  - `.hero-btn`: `background: var(--md-sys-color-surface-container-low); border-radius: var(--md-sys-shape-corner-large); border: 1px solid var(--md-sys-color-outline-variant); box-shadow: var(--md-sys-elevation-level1);` (hover → `var(--md-sys-elevation-level2)`).
  - `.hero-btn--open`: `border-color: var(--md-ext-market-open-border); background: linear-gradient(135deg, var(--md-ext-market-open-bg), var(--md-sys-color-surface-container-low));` (zero hardcoded `rgba(255,255,255,0.96)`!).
  - `.hero-btn--closed`: `border-color: var(--md-ext-market-closed-border); background: linear-gradient(135deg, var(--md-ext-market-closed-bg), var(--md-sys-color-surface-container-low));`
  - `.hero-icon-box`: `background: var(--md-sys-color-surface-container-high); color: var(--md-sys-color-on-surface);`
  - `.hero-cta-tail`: `background: var(--md-sys-color-primary-container); color: var(--md-sys-color-on-primary-container);`
  - Guard `.hero-btn` transitions/transforms under `@media (prefers-reduced-motion: reduce)`.

### 7. Reviewed Stage 3 & Stage 4 Guards + Unit Tests + Memory
- **Stage 3 guard**:
  - Keep `DASHBOARD_MARKET_REGION_SHA256` immutable in `frontend/scripts/lib/stage3-protected-region-guard.mjs`.
  - Add `NATIVE_M3_DASHBOARD_MARKET_REGION_KIND = 'native-m3-dashboard-market-v1'`, `NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256` (computed from the updated 6 sections), and `resolveDashboardMarketRegionDisposition(source)` admitting either the historical SHA256 or the reviewed Stage 10 M3 SHA256 (failing closed on `rgba(255, 255, 255` in `hero-css`). Wire `check-stage3-protected-regions.mjs`, `check-stage4-protected-surfaces.mjs`, and `stage3-protected-region-guard.test.mjs` cleanly while retaining all baseline tests.
- **Stage 4 Market guard**:
  - Keep EVERY historical Market constant immutable (`MARKET_RUNTIME_BASELINE` through `MARKET_SECURITY_TYPE_ONLY_EVIDENCE`) in `frontend/scripts/lib/stage4-protected-surface-guard.mjs`.
  - Add `NATIVE_M3_MARKET_KIND = 'native-m3-market-v1'`, `NATIVE_M3_MARKET_EVIDENCE` (exact 20 files, `pathSetSha256: '6035c31eab716d0061c81427da214fbe9765571ba0d370e218b11edab27678f2'`), and `assertNativeM3MarketDisposition(entries)` calling `assertMarketHistoryUniformLiveSemantics(entries)` + asserting zero `#2563eb` in `CommodityInferenceSelectionModal.vue` and zero raw white `rgba(255, 255, 255, 0.95)` in `MarketView.vue` + exact 20-file evidence!
  - Wire `resolveMarketRuntimeDisposition(entries)`, `check-stage4-protected-surfaces.mjs`, and `stage4-protected-surface-guard.test.mjs` (do not delete or alter historical Market tests!).
- **Unit tests**:
  - In `MarketView.test.ts`: add a test verifying `[data-test="market-reset-filters"]` appears when any filter differs from `'all'` and resets `filterType`, `settlementFilterType`, and `commodityFilterType` back to `'all'`.
  - Add/extend a test (in `MarketView.test.ts` or new `CommodityInferenceSelectionModal.test.ts`) verifying `CommodityInferenceSelectionModal` closes on `Escape`.
- **Memory**:
  - Add one concise 1–2 line Stage 10 bullet at the top of `docs/memory/areas/frontend-uiux.md`.

---

## Required Verification (Run Before Finishing)
Run every command inside `/root/trading-bot/wt-m3-unification/frontend` with Node 24 in `PATH`:
```bash
export PATH="/root/.local/share/node-m3/bin:$PATH"
npm run guard:ui
npm run test:unit:run
npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage10 npm run build
```
All four commands MUST exit with code `0` with zero errors or skipped tests. Remember: do **not** run `git commit`.
