# Stage 2A: M3 Pointer Ripple, Native Motion/Gesture Composables & Overlay Primitives

Read and follow `AGENTS.md` and `docs/NATIVE_MATERIAL3_UIUX_MASTER_PLAN.md` before editing.
Work strictly inside `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

## Forbidden Files (DO NOT MODIFY)
Do NOT touch any Stage 3/4 protected files or unrelated routes:
- `frontend/src/App.vue`
- `frontend/src/views/DashboardView.vue`
- `frontend/src/views/MarketView.vue`
- `frontend/src/components/OffersList.vue`
- `frontend/src/components/OfferPreviewModal.vue`
- `frontend/src/components/TradeLotSuggestionAlert.vue`
- `frontend/src/components/CommodityInferenceSelectionModal.vue`
- `frontend/src/components/ui/AppOffer*.vue`
- `frontend/src/components/ui/AppSettlementBadge.vue`
- `frontend/src/components/ui/AppTradeActionButton.vue`
- `frontend/src/components/ui/AppFilterChips.vue` (SHA-256 locked by `MarketAPlusCContract.test.ts` until Stage 10)
- `frontend/src/components/ui/AppEmptyState.vue`
- `frontend/src/components/AdminMessagesView.vue`
- `frontend/src/components/TradingSettings.vue`
- `frontend/src/components/ChatView.vue`
- `frontend/src/components/chat/**`
- Do NOT break `JalaliDatePicker.vue`'s `arrowKeyNavigation?: boolean` prop, default `arrowKeyNavigation: false`, or guard `if (!props.arrowKeyNavigation || !date || props.disabled) return` (`check-stage4-protected-surfaces.mjs` asserts these exact fragments!).

## Deliverables

### 1. Rewrite Pointer-Based M3 Ripple Directive (`frontend/src/directives/ripple.ts` + `ripple.test.ts`)
- Upgrade `vRipple` to use Pointer Events (`pointerdown`, `pointerup`, `pointercancel`, `pointerleave`), while gracefully ignoring non-primary mouse buttons (`e.button !== 0` when `pointerType === 'mouse'`) or disabled targets (`el.hasAttribute('disabled')`, `el.getAttribute('aria-disabled') === 'true'`, `el.classList.contains('is-disabled')`).
- Compute circular diameter covering the furthest corner from `(clientX, clientY)` (or element center when `clientX === 0 && clientY === 0`), expand smoothly on press, hold until pointer release (`pointerup`/`pointercancel`/`pointerleave`), then fade out and remove DOM node cleanly.
- If `window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches` is true, skip creating the animated circle DOM node (CSS state layer handles feedback).
- Store per-element handler/timer cleanup in a `WeakMap` and remove ALL listeners + clear timers in `unmounted(el)`!
- Update `ripple.test.ts` to test pointerdown/pointerup/pointercancel lifecycle, disabled skip, reduced-motion skip, custom color binding, and `unmounted` cleanup.
- Update `.ripple-container` and `.ripple-effect` styles in `frontend/src/styles/m3/surfaces.css` (and remove conflicting duplicate rules in `main.css` only if safe with `AppPrimitives.test.ts`) to use `currentColor` + `var(--md-sys-state-pressed-opacity, 0.12)` instead of hardcoded `rgba(0, 0, 0, 0.1)`.

### 2. Create Native UX Composables + Unit Tests (`frontend/src/composables/`)
1. **`useVisualViewportInset.ts` + `useVisualViewportInset.test.ts`**:
   - Tracks keyboard height (`keyboardInsetPx`: `Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop))`) via `window.visualViewport` (`resize` + `scroll`) with cleanup on `onBeforeUnmount`. Safe fallback (`0`) in jsdom/SSR.
2. **`useRouteTransition.ts` + `useRouteTransition.test.ts`**:
   - Exports `resolveRouteTransitionName(toMeta, fromMeta, options?: { reducedMotion?: boolean; historyDelta?: number })`:
     - Returns `'none'` when `prefers-reduced-motion: reduce`.
     - If both `to` and `from` are top-level tabs (`routeDepth === 1`) or same depth without parent/child relationship → `'m3-route-tab'`.
     - If `toDepth > fromDepth` → `'m3-route-push'`.
     - If `toDepth < fromDepth` or `historyDelta < 0` → `'m3-route-pop'`.
     - Export composable `useRouteTransition()` ready for Stage 3 wiring in `App.vue`.
3. **`useSafeBack.ts` + `useSafeBack.test.ts`**:
   - Exports `resolveBackNavigation(router, fallbackLocation)`: if `typeof window !== 'undefined' && window.history.state?.back` is a non-empty string (not pointing to the current path to prevent loops) → `router.back()`; otherwise `router.replace(fallbackLocation)`. Never `router.push()` to parent!
   - Exports `useSafeBack(fallbackLocation)` returning `{ goBack }`.
4. **`usePullToRefresh.ts` + `usePullToRefresh.test.ts`**:
   - Accepts `{ scrollElementRef, onRefresh, disabled?, thresholdPx? }` (default `thresholdPx = 64`, max visual pull `88px` with `0.45` rubber-band damping).
   - Starts tracking only when `scrollElement.scrollTop <= 0`, ignores multi-touch or horizontal swipes, exposes `pullDistance`, `isPulling`, `isRefreshing`, `pullProgress` (`0..1`), and calls `await onRefresh()` on release past threshold. Cleans up listeners in `onBeforeUnmount`.

### 3. Create Unified `frontend/src/styles/m3/overlays.css`
- Import `@import "../styles/m3/overlays.css";` in `frontend/src/assets/main.css` right after `surfaces.css` (and include it in `M3_REQUIRED_MAIN_CSS_IMPORTS` in `frontend/scripts/lib/design-system-m3-guard.mjs` + `design-system-m3-guard.test.mjs` so `npm run guard:ui` validates it!).
- Style `.ui-sheet-backdrop`, `.ui-bottom-sheet`, `.ui-bottom-sheet__handle`, `.ui-bottom-sheet__header`, `.ui-bottom-sheet__body`, `.ui-bottom-sheet__actions`, `.ui-dialog-backdrop`, `.ui-confirm-dialog`, `.ui-responsive-dialog`, `.ui-action-overflow__menu` with:
  - Translucent `var(--md-sys-color-scrim)` backdrop (NEVER opaque gray!),
  - `var(--md-sys-color-surface-container-high)` / `surface-container-lowest` container surfaces, `var(--md-sys-shape-corner-extra-large)` (`28px`) corners (top corners on mobile sheets, all corners on dialogs), `var(--md-sys-elevation-level3)`,
  - Unified z-index tokens (`var(--md-sys-z-sheet)`, `var(--md-sys-z-dialog)`, `var(--md-sys-z-menu)`),
  - `48px` minimum hit targets for close/action buttons and `4px` safe bottom padding with `env(safe-area-inset-bottom)`.

### 4. Upgrade Overlay Primitives & Tests
1. **`frontend/src/components/ui/AppBottomSheet.vue`**:
   - Preserve ALL existing props (`open`, `title`, `description`, `closeLabel`, `showClose`, `closeOnBackdrop`, `closeOnEscape`, `busy`, `initialFocus`, `trapProgrammaticFocus`, `describedByExtra`, `*Class`, `teleportTo`, `backdropStyle`, `backdropAttrs`), slots (`default`, `actions`), and emits (`close`).
   - Add optional props: `draggable?: boolean` (default `true`), `showHandle?: boolean` (default `true` when `closeOnBackdrop` is true).
   - Render M3 drag handle (`32px × 4px` pill in `.ui-bottom-sheet__handle-wrap` / `.ui-bottom-sheet__handle`) when `showHandle` & `closeOnBackdrop`.
   - Implement touch/pointer drag-to-dismiss on the handle/header (and on sheet body only when `bodyRef.scrollTop <= 0` and `deltaY > 0`): track `dragOffsetY`, disable CSS transition while dragging, dismiss (`emit('close')`) when `dragOffsetY > 96` or downward velocity `> 0.5 px/ms`, otherwise smoothly spring back to `0`.
   - Wrap backdrop in `<Transition name="m3-sheet-scrim">` and `<section>` in `<Transition name="m3-sheet">` (use `v-if="open"` carefully so `AppPrimitives.test.ts` focus & DOM checks pass synchronously after `nextTick()`!).
   - Automatically set `data-ui-system="v2-portal"` on `.ui-sheet-backdrop` (unless `backdropAttrs['data-ui-system']` is explicitly supplied) so all teleported sheets get V2 + M3 portal scope.
   - Integrate `useVisualViewportInset()` to apply `paddingBottom: keyboardInsetPx ? keyboardInsetPx + 'px' : undefined` when open, and manage `setThemeScrimCount(+1 / -1)` strictly balanced via `watch(() => props.open)` + `onBeforeUnmount` (never leak a positive count if unmounted while open!).
2. **`frontend/src/components/ui/AppConfirmDialog.vue`**:
   - Preserve all existing props/emits/ARIA.
   - Add `<Transition name="m3-sheet-scrim">` + `<Transition name="m3-dialog">`, `data-ui-system="v2-portal"` on `.ui-dialog-backdrop` (fixes `P0-8`), `@click.self="!busy && $emit('cancel')"` on backdrop, and balanced `setThemeScrimCount(+1 / -1)` lifecycle.
3. **`frontend/src/components/ui/AppResponsiveDialog.vue`**:
   - Add `<Transition name="m3-sheet-scrim">` + `<Transition name="m3-dialog">`, `data-ui-system="v2-portal"` on `.ui-responsive-dialog-backdrop`, and balanced `setThemeScrimCount(+1 / -1)` lifecycle.
4. **`frontend/src/components/ui/AppActionOverflow.vue`**:
   - Add `<Transition name="m3-menu">` around `.ui-action-overflow__menu`, smart viewport collision placement (flip upward if insufficient space below trigger, clamp horizontal alignment inside viewport in RTL), M3 `surface-container-high` + `elevation-level2` menu panel, and `48px` min-height menu items with `v-ripple`.
5. **`frontend/src/components/HelpPopover.vue`**:
   - Add `<Transition name="m3-menu">` on `.help-popover-note`, auto-adjust horizontal edge clamping within viewport, and style with `--md-sys-*` tokens (`surface-container-highest`, `on-surface`, `elevation-level2`, `48px` trigger).
6. **`frontend/src/components/JalaliDatePicker.vue`**:
   - Add `<Transition name="m3-menu">` on calendar popover, purge raw hardcoded hex colors (`#64748b`, `#172033`, `#8290a5`, `#79869a`, `#ffffff`) replacing with `--md-sys-*` / `--ds-*` tokens, and keep ALL existing props/behavior (`arrowKeyNavigation: false`, guard line, `JalaliDatePicker.test.ts`) 100% intact!

## Verification (MUST PASS BEFORE FINISHING)
Run inside `/root/trading-bot/wt-m3-unification/frontend`:
1. `npm run guard:ui` (must pass ALL checks including Stage 3 & Stage 4!).
2. `npm run test:unit:run` (all existing + new Stage 2A tests passing).
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage2a npm run build`
5. Verify `git status -sb` touches NO forbidden Stage 3/4 files.
