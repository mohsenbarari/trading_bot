# Stage 1: Unified Material Design 3 (Gold M3) Token Foundation, Dark Mode, Tailwind v4 Repair & M3 Guard Upgrade

Read and follow `AGENTS.md` and `docs/NATIVE_MATERIAL3_UIUX_MASTER_PLAN.md` before making edits.
Work strictly inside `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

## Strict Guardrails (DO NOT VIOLATE)
1. **Do NOT modify any file protected by Stage 3 or Stage 4 guards in this stage**:
   - Do NOT edit `frontend/src/App.vue`, `frontend/src/views/DashboardView.vue`, `frontend/src/views/MarketView.vue`, `frontend/src/components/OffersList.vue`, `frontend/src/components/OfferPreviewModal.vue`, `frontend/src/components/TradeLotSuggestionAlert.vue`, `frontend/src/components/CommodityInferenceSelectionModal.vue`, `frontend/src/components/ui/AppOffer*.vue`, `frontend/src/components/ui/AppSettlementBadge.vue`, `frontend/src/components/ui/AppTradeActionButton.vue`, `frontend/src/components/AdminMessagesView.vue`, `frontend/src/components/TradingSettings.vue`, `frontend/src/components/ChatView.vue`, or anything inside `frontend/src/components/chat/`.
   - Do NOT add bare `.fade-enter-active` or `.fade-leave-active` inside `@media (prefers-reduced-motion: reduce)` in `frontend/src/assets/main.css` (`check-stage4-protected-surfaces.mjs` enforces `assertNoBareFadeReducedMotion` on `main.css`).
   - Do NOT break any existing `--ds-*` token definitions in `frontend/src/assets/main.css` (`check-ui-ux-guards.mjs --tokens-only` requires every `var(--ds-*)` used across `src/` to exist in `main.css`).
2. Keep `frontend/src/router/uiRouteContract.ts` and `frontend/src/design-system-v2/scope-manifest.json` untouched in Stage 1 (route scoping changes come in Stage 3 when `App.vue` transitions and shell are updated).

## Deliverables

### 1. Create Material Design 3 Token & Foundation Stylesheets (`frontend/src/styles/m3/`)
Create four clean, well-organized CSS files:

1. **`frontend/src/styles/m3/tokens.css`**
   - Define `:root` (Light default) and `:root[data-theme='dark']` (plus `@media (prefers-color-scheme: dark) { :root:not([data-theme='light']) { ... } }` or `:root[data-theme-mode='system']` dark tokens) for a cohesive **Gold Material Design 3** palette:
     - **Light Color Roles**:
       - `--md-sys-color-primary: #8C5A00;`
       - `--md-sys-color-on-primary: #FFFFFF;` (verified 5.9:1 contrast!)
       - `--md-sys-color-primary-container: #FFDF9E;`
       - `--md-sys-color-on-primary-container: #2C1A00;`
       - `--md-sys-color-secondary: #5C5F52;` (or refined warm slate `#4F606E`)
       - `--md-sys-color-on-secondary: #FFFFFF;`
       - `--md-sys-color-secondary-container: #DCE3EB;`
       - `--md-sys-color-on-secondary-container: #15222D;`
       - `--md-sys-color-tertiary: #0F6D5A;`
       - `--md-sys-color-on-tertiary: #FFFFFF;`
       - `--md-sys-color-tertiary-container: #C2EFE2;`
       - `--md-sys-color-on-tertiary-container: #002019;`
       - `--md-sys-color-error: #B3261E;`
       - `--md-sys-color-on-error: #FFFFFF;`
       - `--md-sys-color-error-container: #F9DEDC;`
       - `--md-sys-color-on-error-container: #410E0B;`
       - `--md-sys-color-surface: #FCF9F4;`
       - `--md-sys-color-surface-dim: #DEDAD2;`
       - `--md-sys-color-surface-bright: #FCF9F4;`
       - `--md-sys-color-surface-container-lowest: #FFFFFF;`
       - `--md-sys-color-surface-container-low: #F6F3EC;`
       - `--md-sys-color-surface-container: #F0EDE5;`
       - `--md-sys-color-surface-container-high: #EAE6DE;`
       - `--md-sys-color-surface-container-highest: #E5E1D8;`
       - `--md-sys-color-on-surface: #1D1B16;`
       - `--md-sys-color-on-surface-variant: #4E4639;`
       - `--md-sys-color-outline: #7F7667;`
       - `--md-sys-color-outline-variant: #D1C5B4;`
       - `--md-sys-color-scrim: rgba(0, 0, 0, 0.36);`
       - `--md-sys-color-inverse-surface: #32302A;`
       - `--md-sys-color-inverse-on-surface: #F5F0E8;`
       - `--md-sys-color-inverse-primary: #F8BD48;`
       - `--md-sys-color-shadow: #000000;`
     - **Dark Color Roles** (`:root[data-theme='dark']` and system dark):
       - `--md-sys-color-primary: #F8BD48;`
       - `--md-sys-color-on-primary: #452B00;`
       - `--md-sys-color-primary-container: #633F00;`
       - `--md-sys-color-on-primary-container: #FFDF9E;`
       - `--md-sys-color-secondary: #B7C8D8;`
       - `--md-sys-color-on-secondary: #22323F;`
       - `--md-sys-color-secondary-container: #384856;`
       - `--md-sys-color-on-secondary-container: #D3E4F4;`
       - `--md-sys-color-tertiary: #7ED7BE;`
       - `--md-sys-color-on-tertiary: #00382C;`
       - `--md-sys-color-tertiary-container: #005141;`
       - `--md-sys-color-on-tertiary-container: #9AF3DA;`
       - `--md-sys-color-error: #F2B8B5;`
       - `--md-sys-color-on-error: #601410;`
       - `--md-sys-color-error-container: #8C1D18;`
       - `--md-sys-color-on-error-container: #F9DEDC;`
       - `--md-sys-color-surface: #15130E;`
       - `--md-sys-color-surface-dim: #15130E;`
       - `--md-sys-color-surface-bright: #3C3932;`
       - `--md-sys-color-surface-container-lowest: #0F0E0A;`
       - `--md-sys-color-surface-container-low: #1D1B16;`
       - `--md-sys-color-surface-container: #211F1A;`
       - `--md-sys-color-surface-container-high: #2C2A24;`
       - `--md-sys-color-surface-container-highest: #37342E;`
       - `--md-sys-color-on-surface: #E8E2D8;`
       - `--md-sys-color-on-surface-variant: #D1C5B4;`
       - `--md-sys-color-outline: #9A8F80;`
       - `--md-sys-color-outline-variant: #4E4639;`
       - `--md-sys-color-scrim: rgba(0, 0, 0, 0.56);`
       - `--md-sys-color-inverse-surface: #E8E2D8;`
       - `--md-sys-color-inverse-on-surface: #32302A;`
       - `--md-sys-color-inverse-primary: #8C5A00;`
       - `--md-sys-color-shadow: #000000;`
     - **Domain-Locked Semantic Tokens (`--md-ext-*`)** for Light & Dark:
       - `--md-ext-color-success`, `--md-ext-color-on-success`, `--md-ext-color-success-container`, `--md-ext-color-on-success-container`
       - `--md-ext-color-warning`, `--md-ext-color-on-warning`, `--md-ext-color-warning-container`, `--md-ext-color-on-warning-container`
       - `--md-ext-color-info`, `--md-ext-color-on-info`, `--md-ext-color-info-container`, `--md-ext-color-on-info-container`
       - `--md-ext-trade-buy-bg`, `--md-ext-trade-buy-text`, `--md-ext-trade-buy-solid`, `--md-ext-trade-buy-on-solid`, `--md-ext-trade-buy-shadow`
       - `--md-ext-trade-sell-bg`, `--md-ext-trade-sell-text`, `--md-ext-trade-sell-solid`, `--md-ext-trade-sell-on-solid`, `--md-ext-trade-sell-shadow`
       - `--md-ext-settlement-cash-bg`, `--md-ext-settlement-cash-text`, `--md-ext-settlement-tomorrow-bg`, `--md-ext-settlement-tomorrow-text`
       - `--md-ext-market-open-bg`, `--md-ext-market-open-text`, `--md-ext-market-open-border`, `--md-ext-market-closed-bg`, `--md-ext-market-closed-text`, `--md-ext-market-closed-border`
     - **M3 Shape Tokens**:
       - `--md-sys-shape-corner-none: 0px;`
       - `--md-sys-shape-corner-extra-small: 4px;`
       - `--md-sys-shape-corner-small: 8px;`
       - `--md-sys-shape-corner-medium: 12px;`
       - `--md-sys-shape-corner-large: 16px;`
       - `--md-sys-shape-corner-extra-large: 28px;`
       - `--md-sys-shape-corner-full: 9999px;`
     - **M3 Elevation Shadow Tokens**: `--md-sys-elevation-level0` through `--md-sys-elevation-level5` (subtle two-layer ambient + key shadows in light, deeper scrim shadows in dark).
     - **M3 State Layer Opacities**:
       - `--md-sys-state-hover-opacity: 0.08;`
       - `--md-sys-state-focus-opacity: 0.12;`
       - `--md-sys-state-pressed-opacity: 0.12;`
       - `--md-sys-state-dragged-opacity: 0.16;`
     - **Unified Z-Index Scale**:
       - `--md-sys-z-sticky: 20;`, `--md-sys-z-nav: 40;`, `--md-sys-z-fab: 45;`, `--md-sys-z-menu: 60;`, `--md-sys-z-sheet: 100;`, `--md-sys-z-dialog: 120;`, `--md-sys-z-overtime: 140;`, `--md-sys-z-security: 160;`, `--md-sys-z-snackbar: 180;`

2. **`frontend/src/styles/m3/typography.css`**
   - Define `:root` M3 Vazirmatn Persian RTL typography scale tokens:
     - `--md-sys-typescale-font-family: Vazirmatn, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Tahoma, Arial, sans-serif;`
     - `--md-sys-typescale-display-small-size: 28px;`, `-line: 40px;`
     - `--md-sys-typescale-headline-large-size: 24px;`, `-line: 34px;`
     - `--md-sys-typescale-headline-medium-size: 21px;`, `-line: 30px;`
     - `--md-sys-typescale-headline-small-size: 18px;`, `-line: 28px;`
     - `--md-sys-typescale-title-large-size: 18px;`, `-line: 28px;`
     - `--md-sys-typescale-title-medium-size: 15px;`, `-line: 24px;`
     - `--md-sys-typescale-title-small-size: 13.5px;`, `-line: 22px;`
     - `--md-sys-typescale-body-large-size: 15px;`, `-line: 24px;`
     - `--md-sys-typescale-body-medium-size: 14px;`, `-line: 22px;`
     - `--md-sys-typescale-body-small-size: 12px;`, `-line: 20px;`
     - `--md-sys-typescale-label-large-size: 14px;`, `-line: 20px;`
     - `--md-sys-typescale-label-medium-size: 12px;`, `-line: 18px;`
     - `--md-sys-typescale-label-small-size: 11px;`, `-line: 16px;`
   - Set `body { font-family: var(--md-sys-typescale-font-family); font-synthesis: none; color: var(--md-sys-color-on-surface); background: var(--md-sys-color-surface); }`.
   - Enforce `font-size: max(16px, 1rem);` on `input, textarea, select` inside `:where(input, textarea, select)` (excluding `type="checkbox"` / `type="radio"` / `type="hidden"`) so iOS Safari never auto-zooms on focus!
   - Provide `.m3-num { font-variant-numeric: tabular-nums; }`.

3. **`frontend/src/styles/m3/motion.css`**
   - Define M3 easing & duration tokens on `:root`:
     - `--md-sys-motion-easing-emphasized: cubic-bezier(0.2, 0.0, 0.0, 1.0);`
     - `--md-sys-motion-easing-emphasized-decelerate: cubic-bezier(0.05, 0.7, 0.1, 1.0);`
     - `--md-sys-motion-easing-emphasized-accelerate: cubic-bezier(0.3, 0.0, 0.8, 0.15);`
     - `--md-sys-motion-easing-standard: cubic-bezier(0.2, 0.0, 0.0, 1.0);`
     - `--md-sys-motion-easing-standard-decelerate: cubic-bezier(0.0, 0.0, 0.0, 1.0);`
     - `--md-sys-motion-easing-standard-accelerate: cubic-bezier(0.3, 0.0, 1.0, 1.0);`
     - `--md-sys-motion-duration-short1: 50ms;`, `short2: 100ms`, `short3: 150ms`, `short4: 200ms`
     - `--md-sys-motion-duration-medium1: 250ms;`, `medium2: 300ms`, `medium3: 350ms`, `medium4: 400ms`
     - `--md-sys-motion-duration-long1: 450ms;`, `long2: 500ms`
   - Define reusable Vue `<Transition>` classes ready for Stages 2–3:
     - `.m3-route-tab-*` (M3 fade-through)
     - `.m3-route-push-*` & `.m3-route-pop-*` (RTL-aware directional slide + fade)
     - `.m3-sheet-*` (bottom sheet slide-up + scrim fade)
     - `.m3-dialog-*` (M3 dialog scale 0.94→1 + fade)
     - `.m3-menu-*` (menu scale + fade)
   - Strict `@media (prefers-reduced-motion: reduce)` block collapsing all `--md-sys-motion-duration-*` tokens to `1ms` and disabling `.m3-route-*`, `.m3-sheet-*`, `.m3-dialog-*`, `.m3-menu-*` animations/transitions (`transition: none; animation: none;`). (Do NOT reference bare `.fade-enter-active` or `.fade-leave-active`!)

4. **`frontend/src/styles/m3/surfaces.css`**
   - Define `.m3-surface-0`..`.m3-surface-5` tonal + elevation helper classes and `.m3-state-layer` pseudo-element/overlay state helper using `color-mix(in srgb, currentColor ...)` for `:hover`, `:focus-visible`, and `:active`.

### 2. Theme & Dynamic Theme-Color Composables (`frontend/src/composables/`)
1. **`frontend/src/composables/useTheme.ts`** + **`frontend/src/composables/useTheme.test.ts`**:
   - Export `type ThemePreference = 'system' | 'light' | 'dark'`, `type EffectiveTheme = 'light' | 'dark'`.
   - Persist preference under `localStorage` key `'app_theme_mode'` (default `'system'`).
   - Expose `themePreference`, `effectiveTheme`, `setThemePreference(mode)`, `initTheme()`, `cleanupTheme()` (for test isolation).
   - Apply `data-theme="light|dark"`, `data-theme-mode="system|light|dark"`, and `style.colorScheme = effectiveTheme` onto `document.documentElement`.
   - Safely detect `window.matchMedia?.('(prefers-color-scheme: dark)')` (guard missing `matchMedia` or legacy `addListener` fallback for jsdom/WebKit).
2. **`frontend/src/composables/useThemeColor.ts`** + **`frontend/src/composables/useThemeColor.test.ts`**:
   - Export `syncThemeColor(options?: { scrimActive?: boolean; surfaceColor?: string })`, `setThemeScrimCount(delta)` / `useThemeColor()`.
   - Updates `<meta name="theme-color">` (creating it if absent) to match active Light/Dark M3 `surface` (`#FCF9F4` / `#15130E`), or scrim-dimmed surface when an overlay is open, and calls `window.Telegram?.WebApp?.setHeaderColor?.(...)` & `setBackgroundColor?.(...)` safely if supported.

### 3. Wire `main.css`, `design-system-v2.tokens.css`, `index.html`, `main.ts`, `vite.config.ts` & Remove `tailwind.config.js`
1. **`frontend/src/assets/main.css`**:
   - Keep `@import "tailwindcss";` at line 1, immediately followed by:
     ```css
     @import "../styles/m3/tokens.css";
     @import "../styles/m3/typography.css";
     @import "../styles/m3/motion.css";
     @import "../styles/m3/surfaces.css";
     @import "../styles/m3/v2-bridge.css";
     ```
   - Replace the commented `/* @theme { ... } */` block with an active Tailwind v4 `@theme` mapping `--font-sans` to `Vazirmatn` and `--color-primary-*`, `--color-surface-*` to M3 variables.
   - Inside `@layer base { :root { ... } }`, keep **every** existing `--ds-*` variable name defined (so `check-ui-ux-guards.mjs --tokens-only` passes 100%), aliasing visual tokens to `--md-sys-*` / `--md-ext-*` tokens (e.g. `--ds-bg-page: var(--md-sys-color-surface)`, `--ds-bg-card: var(--md-sys-color-surface-container-lowest)`, `--ds-native-grouped-bg: var(--md-sys-color-surface)`, `--ds-on-primary: var(--md-sys-color-on-primary)`, `--ds-primary-700: var(--md-sys-color-primary)`, `--ds-text-primary: var(--md-sys-color-on-surface)`, `--ds-text-secondary: var(--md-sys-color-on-surface-variant)`, `--ds-border-medium: var(--md-sys-color-outline-variant)`). Keep `--ds-font-*` tokens in `:root` as well so nothing breaks before Stage 2+.
   - Add `--ds-safe-area-left: env(safe-area-inset-left, 0px);` and `--ds-safe-area-right: env(safe-area-inset-right, 0px);`.
   - Delete `frontend/tailwind.config.js` (now replaced cleanly by `@theme` in `main.css`).
2. **Create `frontend/src/styles/m3/v2-bridge.css` (and leave `frontend/src/styles/design-system-v2.tokens.css` untouched!)**:
   - Important: `designSystemV2.test.ts` and `AppDesignSystemCatalog.test.ts` assert the exact 65 canonical variable lines inside `design-system-v2.tokens.css`.
   - Therefore, leave `design-system-v2.tokens.css` untouched, and instead create `frontend/src/styles/m3/v2-bridge.css` targeting `[data-ui-system='v2'], [data-ui-system='v2-portal']` (which has specificity `(0,1,0)`, cleanly overriding `:where(...)` specificity `(0,0,0)` in `design-system-v2.tokens.css`!) to bridge `--ui-v2-color-*` semantic tokens onto `--md-sys-*` / `--md-ext-*` values for unified Light & Dark M3 styling!
3. **`frontend/index.html`**:
   - Update `<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover, interactive-widget=resizes-content">` (removes `maximum-scale=1.0, user-scalable=no`).
   - Update `<meta name="theme-color" content="#FCF9F4">` and add `<meta name="color-scheme" content="light dark">`.
   - Add early theme detection inside `<head>` right after `<meta name="referrer" content="no-referrer">` **without** using `(function () {` (use `try { ... } catch (_) {}` directly inside `<script>`) so `bootRecoveryHtml.test.ts`'s regex `/<script>\s*(\(function \(\) \{[\s\S]*?\}\)\(\))\s*<\/script>/u` continues to match the exact boot-recovery script!
   - Update `#boot-loader` inline `<style>` to use M3 warm surface (`#FCF9F4` light, `#15130E` when `html[data-theme='dark']`), card (`#FFFFFF` / `#211F1A`), spinner (`#8C5A00` / `#F8BD48`), and recovery CTA (`#8C5A00` + `#FFFFFF` / `#F8BD48` + `#452B00`). Preserve ALL boot-recovery DOM IDs, attributes, and `window.__startAppRecovery`.
4. **`frontend/src/main.ts`**:
   - Import and invoke `initTheme()` before `app.mount('#app')` and `syncThemeColor()` after Telegram init, removing the hardcoded `document.body.style.backgroundColor = '#f9fafb'` and `color = '#111827'` overrides.
5. **`frontend/vite.config.ts`**:
   - Update `manifest.theme_color` and `manifest.background_color` to `'#FCF9F4'`.

### 4. Unified Material Design 3 Guard & Package Script Upgrade (Decision D2)
1. Create **`frontend/scripts/check-design-system-m3-guards.mjs`** and **`frontend/scripts/design-system-m3-guard.test.mjs`**:
   - Verify `src/styles/m3/{tokens,typography,motion,surfaces}.css` exist and define all required `--md-sys-color-*`, `--md-sys-typescale-*`, `--md-sys-motion-*`, `--md-sys-shape-*`, `--md-sys-z-*` tokens in both Light (`:root`) and Dark (`[data-theme='dark']` and prefers-color-scheme dark).
   - Verify `src/styles/m3/motion.css` enforces `@media (prefers-reduced-motion: reduce)`.
   - Verify `index.html` allows user zoom (forbids `user-scalable=no` and `maximum-scale=1`), defines `color-scheme`, and preserves boot recovery (`#boot-loader`, `no-referrer` before scripts).
   - Verify `src/router/uiRouteContract.ts` and `src/router/index.ts` keep all 30 routes registered and valid.
   - Verify `src/assets/main.css` imports all 5 `src/styles/m3/*.css` files (`tokens.css`, `typography.css`, `motion.css`, `surfaces.css`, `v2-bridge.css`) and keeps `--ds-*` compatibility tokens defined.
2. Update **`frontend/package.json`** `guard:ui` script to:
   `node scripts/check-ui-ux-guards.mjs && node scripts/check-design-system-m3-guards.mjs && node scripts/check-stage3-protected-regions.mjs && node scripts/check-stage4-protected-surfaces.mjs`
   and update `guard:ui:v2` (or add `guard:ui:m3`) cleanly.
3. Note on `vitest run`: `vitest` executes `frontend/scripts/*.test.mjs` too! Because `design-system-v2.tokens.css` stays untouched in Stage 1 (`v2-bridge.css` handles the M3 override cleanly), `designSystemV2.test.ts`, `AppDesignSystemCatalog.test.ts`, and `design-system-v2-guard.test.mjs` should continue passing as-is. If `frontend/scripts/stage8b-typography-guard.test.mjs` fails due to Stage 1 M3 `@theme` or `index.html` upgrades (which intentionally supersede Stage 8B per Decision D2), update `stage8b-typography-guard.test.mjs` cleanly so `npm run test:unit:run` passes 100%, while `design-system-m3-guard.test.mjs` enforces the live Material Design 3 guard contract!

## Verification (MUST PASS BEFORE FINISHING)
Run inside `/root/trading-bot/wt-m3-unification/frontend` (note: do NOT run `npm run build` without `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage1`):
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage1 npm run build`
4. Verify `git status -sb` touches ONLY Stage 1 files (no Market/Messenger/Dashboard/AdminMessages/TradingSettings/App.vue edits).
