# Stage 2B: M3 Core Primitives, Control Upgrades & Dead-Code Purge

Read and follow `AGENTS.md` and `docs/NATIVE_MATERIAL3_UIUX_MASTER_PLAN.md` before editing.
Work strictly inside `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

## Forbidden Files (DO NOT MODIFY)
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
- `frontend/src/components/ui/AppFilterChips.vue` (SHA-256 locked by `MarketAPlusCContract.test.ts` until Stage 10!)
- `frontend/src/components/ui/AppEmptyState.vue`
- `frontend/src/components/AdminMessagesView.vue`
- `frontend/src/components/TradingSettings.vue`
- `frontend/src/components/ChatView.vue`
- `frontend/src/components/chat/**`
- `frontend/package-lock.json`
- Keep `AppPrimitives.test.ts` CSS regex assertions on `src/assets/main.css` (`--ds-page-padding: 16px`, `--ds-inset-group-radius: 12px`, `.ui-button`, `.ui-list-item`, `.app-route-scroll--market-frozen`, `.ui-disclosure__leading`, etc.) green!

## Deliverables

### 1. Create New Material Design 3 Primitives (`frontend/src/components/ui/` + `index.ts` + Unit Tests)
Export every new primitive from `frontend/src/components/ui/index.ts` (NOT from `AppDesignSystemCatalog.vue`):
1. **`AppTopBar.vue` + `AppTopBar.test.ts`**:
   - Sticky M3 Top App Bar (`min-height: 64px`, `padding-top: var(--ds-safe-area-top)`, transitions smoothly from `var(--md-sys-color-surface)` / `elevation-level0` at rest to `var(--md-sys-color-surface-container)` / `elevation-level2` when scrolled past an internal/observed sentinel via `IntersectionObserver` or `elevated?: boolean` prop).
   - Slots: `leading` (back/nav icon), default/title (`title: string`, optional `subtitle?: string`, `headingLevel?: 'h1' | 'h2'` defaulting to `'h1'`), `actions`.
2. **`AppSwitch.vue` + `AppSwitch.test.ts`**:
   - Accessible M3 Switch (`role="switch"`, `aria-checked`, `modelValue?: boolean`, `label?: string`, `description?: string`, `disabled?: boolean`), `48×48px` minimum interactive touch area, animated `52×32px` track + thumb (`16px` off → `24px` on with `Check` icon), Space/Enter key handling, `v-ripple` on touch wrapper.
3. **`AppSegmentedButton.vue` + `AppSegmentedButton.test.ts`**:
   - M3 Single-Select Segmented Button pill group (`modelValue: string`, `options: { key: string; label: string; disabled?: boolean }[]`, `label: string`), `min-height: 48px`, `border: 1px solid var(--md-sys-color-outline)`, active segment filled with `var(--md-sys-color-secondary-container)` + `var(--md-sys-color-on-secondary-container)` + leading checkmark, `v-ripple`, RTL ArrowRight/ArrowLeft keyboard navigation.
4. **`AppFab.vue` + `AppFab.test.ts`**:
   - M3 Floating Action Button (`variant?: 'primary' | 'surface' | 'secondary'`, `size?: 'sm' | 'md' | 'extended'`, `label: string`, `extendedLabel?: string`, `disabled?: boolean`), `56×56px` `md` (`16px` corner radius `var(--md-sys-shape-corner-large)`), `40px`/`48px` hit target `sm`, `var(--md-sys-elevation-level3)`, `v-ripple`, M3 state layer.
5. **`AppSkeleton.vue` + `AppSkeleton.test.ts`**:
   - M3 shimmer skeleton placeholder (`variant?: 'text' | 'rect' | 'circle' | 'card'`, `lines?: number`, `width?: string`, `height?: string`), `aria-hidden="true"`, smooth subtle shimmer on `surface-container-highest` that turns static under `@media (prefers-reduced-motion: reduce)`.

### 2. Upgrade Existing UI Primitives to Unified Material Design 3
Create **`frontend/src/styles/m3/components.css`** (imported in `frontend/src/assets/main.css` right after `overlays.css`, and registered in `M3_REQUIRED_MAIN_CSS_IMPORTS` inside `frontend/scripts/lib/design-system-m3-guard.mjs` + `design-system-m3-guard.test.mjs`) and update these primitives in `frontend/src/components/ui/` while keeping 100% backward compatibility with existing props, slots, classes, and `AppPrimitives.test.ts`:
- **`AppButton.vue`**:
  - Support `variant?: 'filled' | 'tonal' | 'outlined' | 'text' | 'elevated' | 'primary' | 'secondary' | 'ghost' | 'danger'` (aliasing `primary` → filled M3 styling, `secondary` → outlined, `ghost` → text, while keeping `.ui-button--${variant}` class names so existing tests pass!).
  - Attach `v-ripple`, M3 state layer (`color-mix`), `min-height: 48px`, pill shape (`var(--md-sys-shape-corner-full)` or `var(--md-sys-shape-corner-medium)` where compact), AA-safe contrast (`#8C5A00` / `#FFFFFF` light, `#F8BD48` / `#452B00` dark).
- **`AppIconButton.vue`**:
  - Attach `v-ripple`, `min-width/height: 48px`, circular M3 state layer (`hover 8%`, `pressed 12%`).
- **`AppInput.vue`, `AppTextarea.vue`, `AppSelect.vue`, `AppSearchField.vue`**:
  - M3 Outlined/Filled clean surface (`surface-container-lowest` / `surface-container-low`), visible `1px solid var(--md-sys-color-outline)` border (`2px solid var(--md-sys-color-primary)` focus), `min-height: 48px`, `font-size: max(16px, 1rem)`. Keep all `v-model`, slots, and attrs backward compatible!
- **`AppCheckbox.vue`**:
  - Read `AppCheckbox.vue` and `AppPrimitives.test.ts` carefully first (`v-model` boolean and array support + controlled `:checked` prop must keep working 100%!).
  - Render an accessible M3 `20×20px` visual box + SVG checkmark (`var(--md-sys-color-primary)` fill, `var(--md-sys-color-on-primary)` check) inside a `48×48px` clickable `<label>` wrapper (`.ui-checkbox` previously had zero CSS rules!).
- **`AppListItem.vue`**:
  - Attach `v-ripple` when `interactive`, `min-height: 48px`, M3 `state-layer` hover/press, clean `1px` `var(--md-sys-color-outline-variant)` hairline dividers inside `AppInsetGroup`.
- **`AppTabs.vue`**:
  - Attach `v-ripple` on each tab button, `min-height: 48px`, crisp M3 bottom active indicator bar (`3px` height, rounded top corners, `var(--md-sys-color-primary)`).
- **`AppPage.vue`**:
  - Support optional `size?: 'compact' | 'standard' | 'wide'` alongside existing `narrow?: boolean` (keeping `.ui-page--narrow` class for tests while aligning sensible widths: `compact: 560px`, `standard: 760px`, `wide: 1180px`, `default: 680px` — fixing the `480px < 760px` inversion!).
  - Do NOT break `designSystemV2.test.ts` line 150 (`appPageRule` must not declare `max-width` in `AppPage.vue`'s scoped style — put width rules inside `src/styles/m3/components.css` / `main.css`!).
- **`AppDisclosure.vue`, `AppToast.vue`, `AppStatusBadge.vue`, `AppDangerZone.vue`, `AppInsetGroup.vue`, `AppSectionCard.vue`**:
  - Upgrade surfaces, borders, badges, and interactive disclosure triggers (`v-ripple`) to unified M3 tokens (`surface-container-lowest`/`low`, `outline-variant`, semantic M3 containers).

### 3. Safe Dead-Code Purge (~5,300+ LOC)
First verify via repo-wide grep that none of these have active runtime consumers, then remove them cleanly along with stale test stubs:
1. Delete `frontend/src/components/OwnerCustomerManagerModal.vue` (`2,966L`) and `OwnerCustomerManagerModal.test.ts`.
2. Delete `frontend/src/components/OwnerAccountantManagerModal.vue` (`2,143L`) and `OwnerAccountantManagerModal.test.ts`.
3. Delete `frontend/src/components/CircleTimer.vue` (`131L`) and `CircleTimer.test.ts`.
4. Delete `frontend/src/components/profile/ProfilePageShell.vue` and `frontend/src/components/profile/ProfileDangerZone.vue` and remove their exports from `frontend/src/components/profile/index.ts` (update `ProfilePresentation.test.ts` if it imports them).
5. Clean stale references to `OwnerCustomerManagerModal` / `OwnerAccountantManagerModal`:
   - Remove entries `owner-customer-manager` and `owner-accountant-manager` from `frontend/e2e/helpers/nativeAppV2Overlays.ts` (so `overlayInventoryGaps()` stays zero!).
   - Clean stale stubs/assertions in `frontend/src/components/PublicProfile.test.ts` and `frontend/src/components/HelpPopover.test.ts` (update `HelpPopover.test.ts` to test `HelpPopover` directly instead of mounting dead `OwnerCustomerManagerModal`).
6. *(Leave `ProfileView.vue`, `PublicProfileView.vue`, `Workspace*`, and `components/chat/*` untouched for Stages 5, 6, and 9 so their guard tests stay clean.)*

## Verification (MUST PASS BEFORE FINISHING)
Run inside `/root/trading-bot/wt-m3-unification/frontend`:
1. `npm run guard:ui`
2. `npm run test:unit:run`
3. `npx vue-tsc --noEmit -p tsconfig.app.json`
4. `FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage2b npm run build`
5. Verify `git status -sb` touches NO forbidden Stage 3/4 files.
