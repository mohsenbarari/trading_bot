# Stage 8: Unified Gold M3 Auth, Onboarding, OTP, SetupPassword, InviteLanding, and SystemRecovery

You are executing **Stage 8** of the Unified Gold Material Design 3 (M3) & Information Architecture overhaul in the isolated git worktree `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.

Always prepend Node v24.22.1 to `PATH` for every Node/npm command:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH"
```

Do NOT commit your edits. Leave all verified Stage 8 changes uncommitted in `/root/trading-bot/wt-m3-unification` so the reviewer can perform a line-by-line forensic audit before committing.

---

## Strict Frozen Boundaries (DO NOT TOUCH)

1. **DO NOT modify** any Market files (`src/views/MarketView.vue`, `src/components/OffersList.vue`, `src/components/OfferCard*`, `src/views/DashboardView.vue`, `src/components/ui/AppFilterChips.vue`, or any Market composable/helper).
2. **DO NOT modify ANY of the 85 Messenger runtime files — INCLUDING `src/views/ShareReceiveView.vue`!**
   - `src/views/ShareReceiveView.vue` is inside the 85-file `MESSENGER_EXACT_RUNTIME_PATHS` guard (`stage4-protected-surface-guard.mjs`) and MUST stay byte-identical until Stage 9!
3. **DO NOT modify** Stage 7B protected files (`src/components/CreateChannelView.vue`, `src/components/AdminMessagesView.vue`, `src/components/TradingSettings.vue`) or `src/router/index.ts` (30 routes unchanged).
4. **DO NOT break `src/styles/designSystemV2.test.ts`**:
   - Read `src/styles/designSystemV2.test.ts` lines 125–285 BEFORE touching `src/components/auth/AuthFlowShell.vue` or `src/styles/design-system-v2.components.css`!
   - Every selector inside `src/styles/design-system-v2.components.css` MUST contain `[data-ui-system="v2"]` AND `[data-ui-system="v2-portal"]` (so DO NOT add `@keyframes` or bare rules inside `design-system-v2.components.css`! Put `@keyframes` in `src/styles/m3/motion.css` or scoped SFC `<style>`!).
   - Keep `":where([data-ui-system='v2'], [data-ui-system='v2-portal']) .ui-v2-auth-flow--viewport-fill"` declarations exact (`min-height: 100vh; min-height: 100dvh;`).
   - Keep `AuthFlowShell.vue`'s `.auth-shell` rule free of `width:` and `AppPage.vue` free of `max-width:`.
   - Keep zero `#...` hardcoded hex colors in `AuthFlowShell.vue` and `design-system-v2.components.css`, zero Tailwind `@apply`, and zero bare `.fade-enter-active` transitions.

---

## Deliverable 1 — Digit Normalization (`src/utils/digits.ts`) & Segmented 5-Cell `src/components/auth/AppOtpInput.vue`

1. **Create `src/utils/digits.ts` (+ `src/utils/digits.test.ts`)**:
   - Export `normalizeAsciiDigits(input: string): string` converting Persian (`۰-۹`) and Arabic-Indic (`٠-٩`) digits to ASCII `0-9` (and leaving other characters unchanged).
   - Export `extractAsciiDigits(input: string, maxLength?: number): string` normalizing digits first, stripping all non-digits (`\D`), and slicing to `maxLength` when provided.
   - Add unit tests in `src/utils/digits.test.ts` covering Persian digits, Arabic-Indic digits, mixed phone numbers/spaces, and maxLength slicing.

2. **Create `src/components/auth/AppOtpInput.vue` (+ `src/components/auth/AppOtpInput.test.ts`)**:
   - Render a native 5-cell visual M3 segmented OTP display (5 tonal surface cells displaying entered digits, active cell focus highlight with `--md-sys-color-primary`, and error border when `invalid` is true) **backed by a single real `<input>`** overlaid across the cell grid (`type="text"`, `inputmode="numeric"`, `pattern="[0-9]*"`, `autocomplete="one-time-code"`, `maxlength="5"`, `dir="ltr"`):
     - **Why**: zero iOS Safari multi-box caret-jumping bugs, 100% native WebOTP / SMS Paste autofill across all 5 cells, AND 100% compatible with existing Vitest tests (`wrapper.get('input').setValue('12345')` and `otpInput.value?.focus()`).
     - Forward classes (`$attrs.class`), `id`, `aria-describedby`, `disabled`, `autofocus` onto the real `<input>` cleanly (`defineOptions({ inheritAttrs: false })`).
     - Normalize Persian (`۰-۹`) and Arabic-Indic (`٠-٩`) digits immediately via `extractAsciiDigits(rawValue, props.length)` inside `@input` and emit `update:modelValue`.
     - Expose `{ focus: (options?: FocusOptions) => inputEl.value?.focus(options) }` via `defineExpose`.
     - Ensure container & cells are >=48px tall (`min-block-size: 3.5rem`), `>=16px` font-size on `<input>` (prevents iOS auto-zoom), RTL-safe (`dir="ltr"` on digits row), Light + Dark M3 AA contrast (`--md-sys-*`), and `@media (prefers-reduced-motion: reduce)` safe.
   - Export `AppOtpInput` from `src/components/ui/index.ts` (alongside `AuthFlowShell`).
   - Add `src/components/auth/AppOtpInput.test.ts` testing: 5-cell rendering, Persian/Arabic digit input normalization (`۱۲۳۴۵` → `12345`, `١٢٣٤٥` → `12345`), non-digit stripping, `invalid` error state, `disabled`, and `focus()`.

---

## Deliverable 2 — Decompose & Upgrade `src/views/LoginView.vue` (+ `LoginView.test.ts`)

Read `src/views/LoginView.vue` and `src/views/LoginView.test.ts` completely before editing!

1. **Extract `src/components/auth/LoginRecoveryStep.vue`**:
   - Extract the 7 account-recovery / device-approval template branches (`waiting_approval`, `recovery_waiting`, `recovery_identity`, `recovery_submitted`, `recovery_approved`, `recovery_rejected`, `recovery_expired` plus the recovery UI buttons/previews while keeping hidden `<input type="file">` pickers cleanly wired via emits/refs) into `src/components/auth/LoginRecoveryStep.vue`.
   - Preserve ALL attributes, classes, and test hooks: `data-auth-status-step`, `tabindex="-1"`, `aria-live="polite"`, `.ui-v2-auth-login-spinner`, `.ui-v2-auth-login-countdown`, `.ui-v2-auth-login-picker-grid`, `.ui-v2-auth-login-upload`, exact button labels (`'به دستگاه قبلی دسترسی ندارم'`, `'بازگشت به مرحله کد تأیید'`, `'انصراف از درخواست بازیابی'`, `'گالری'`, `'دوربین'`, `'فایل'`, `'ارسال مدرک برای بررسی'`, `'ورود به سامانه'`, `'شروع دوباره'`), and focus management when entering any status step!

2. **Semantic `<form>` & `enterkeyhint` + Persian/Arabic Digit Normalization**:
   - Wrap the `mobile` step in `<form class="ui-v2-auth-login-step" @submit.prevent="requestOtp" ...>` and add `enterkeyhint="send"` on the mobile `<AppInput>`, and `<AppButton type="submit" ...>`.
   - Wrap the `otp` step in `<form class="ui-v2-auth-login-step" @submit.prevent="verifyOtp" ...>` using `<AppOtpInput>` (preserving `id`, `ref="otpInput"`, `class="ui-v2-auth-login-input--code"`, `aria-describedby`, `invalid`, `disabled`, `enterkeyhint="done"`), and `<AppButton type="submit" ...>`.
   - Normalize `form.mobile` and `form.code` with `normalizeAsciiDigits` / `extractAsciiDigits`:
     - In `requestOtp()` & `resendOtpSms()` & `maskedMobileForDisplay` & `verifyOtp()`, normalize Persian/Arabic digits (`۰-۹`/`٠-٩` → `0-9`, strip formatting spaces if helpful while validating `09\d{9}` / >=10 digits cleanly without breaking existing validation tests in `LoginView.test.ts`!). Check `LoginView.test.ts` before deciding whitespace stripping behavior on `form.mobile`.
     - Ensure pasting or typing `۱۲۳۴۵` in OTP works identically to `12345`.

3. **Fix Reload-on-OTP Mobile Display Persistence**:
   - Currently `persistOtpAttempt()` saves `{ requestId, method, expiresAt, smsFallbackAt }` to `sessionStorage[OTP_ATTEMPT_SESSION_KEY]`, so refreshing the page while on the `otp` step drops `maskedMobileForDisplay` back to `'تلاش فعال ورود'`.
   - Persist `maskedMobile: maskedMobileForDisplay.value` inside `OTP_ATTEMPT_SESSION_KEY` (already masked as `0912****789`, never raw PII or secrets!).
   - On `restoreOtpAttempt()`, restore `restoredMaskedMobile.value = typeof saved.maskedMobile === 'string' ? saved.maskedMobile : ''`, clear `restoredMaskedMobile` in `clearOtpAttempt()` and `goBackToMobile()`, and compute `maskedMobileForDisplay` from live `form.mobile` when valid or fallback to `restoredMaskedMobile.value`.
   - Add a test in `LoginView.test.ts` verifying reload/restore on OTP displays the masked mobile cleanly!

4. **Verify All Existing `LoginView.test.ts` & `e2e/auth.spec.ts` Contracts Stay Green**:
   - Keep `persistOtpAttempt` exposed or accessible for `LoginView.test.ts:829` (`vm.persistOtpAttempt()`).

---

## Deliverable 3 — Upgrade `src/views/WebRegister.vue` (+ `WebRegister.test.ts`)

Read `src/views/WebRegister.vue` and `src/views/WebRegister.test.ts` completely before editing!

1. **Semantic `<form>` & `enterkeyhint`**:
   - Use `<form class="ui-v2-auth-register-step" @submit.prevent="...">` (calling `requestOtp` on step 1, `verifyOtp` on step 2, `submitRegistration` on step 3, while keeping step 4 as `<section>`).

2. **Step 2 OTP Improvements (`AppOtpInput`, WebOTP, Resend Countdown, Digit Normalization)**:
   - Use `<AppOtpInput>` on Step 2 (preserving `id`, `ref="otpInput"`, `class="ui-v2-auth-register-code"`, `aria-describedby`, `enterkeyhint="done"`).
   - Normalize `otpCode` using `extractAsciiDigits(otpCode.value, 5)` so Persian/Arabic digits pass `otpCodeValid` and `verifyOtp`.
   - Wire WebOTP (`navigator.credentials.get({ otp: { transport: ['sms'] }, signal })`) when entering `step === 2` with proper `AbortController` cleanup when leaving `step === 2` and in `onBeforeUnmount` (never logging OTP codes or credential errors!).
   - Add a resend countdown timer (`resendCountdown`, started after `requestOtp` enters `step === 2` using server `expires_in` / `expires_at` / 30s fallback, cleaned up in `onBeforeUnmount`) with a countdown status indicator and an accessible `"ارسال مجدد کد"` button when `resendCountdown === 0` (triggering `requestOtp`). Verify no existing test in `WebRegister.test.ts` breaks!

3. **Step 3 Address `.trim()` Validation**:
   - Use `address.value.trim().length < 10` for the disabled guard and validation before submitting `complete-registration`, while keeping user-visible feedback clean.
   - Add tests in `WebRegister.test.ts` covering Persian/Arabic OTP normalization, whitespace-only address guard (`'          '.length === 10`), and Step 2 resend countdown/button.

---

## Deliverable 4 — Fix & M3-Polish `SetupPassword.vue`, `InviteLanding.vue`, `SystemRecoveryView.vue`, `AuthFlowShell.vue`, and `design-system-v2.components.css`

Read `SetupPassword.test.ts`, `InviteLanding.test.ts`, `SystemRecoveryView.test.ts`, `AuthFlowShell.test.ts`, and `designSystemV2.test.ts` before editing!

1. **`src/views/SetupPassword.vue`**:
   - Keep inline validation in `submitPassword()` intact (so submitting with empty or mismatched confirm shows the error alert and focuses `confirmPasswordInput`), AND update the submit button's disabled condition cleanly (`!form.confirmPassword || Boolean(confirmError)` when `!setupSucceeded && isPasswordValid`, wait: check `SetupPassword.test.ts` carefully first — if no test clicks the disabled submit button with empty `confirmPassword`, disable cleanly when `!form.confirmPassword`, otherwise check if tests use `form.trigger('submit.prevent')` which fires regardless!).
   - Add `inputmode` / `enterkeyhint="next"` on password input and `enterkeyhint="done"` on confirm password input.

2. **`src/views/InviteLanding.vue`**:
   - On terminal error state (`error && !retryAvailable`), add `<AppButton variant="secondary" block @click="goToLogin">بازگشت به ورود</AppButton>` inside `<AppErrorState #actions>` (and when `retryAvailable` is true, keep `"تلاش مجدد"` as primary block button + `"بازگشت به ورود"` secondary below so the user always has an exit!). Verify all tests in `InviteLanding.test.ts` pass!

3. **`src/views/SystemRecoveryView.vue`**:
   - Pass `fill-viewport` onto `<AuthFlowShell>`.

4. **`src/components/auth/AuthFlowShell.vue` & `src/styles/design-system-v2.components.css` (+ `src/styles/m3/motion.css`)**:
   - In `AuthFlowShell.vue`:
     - Replace `background: var(--ds-native-grouped-bg, #f2f2f7);` with `background: var(--md-sys-color-surface);` and keep zero `#...` hex colors and no `width:` inside `.auth-shell` (`designSystemV2.test.ts:144`).
     - Ensure typography, spacing, and brand header (`color: var(--md-sys-color-on-surface-variant)`) adapt seamlessly to Light + Dark M3 themes.
   - In `src/styles/design-system-v2.components.css` (remember EVERY selector MUST keep `:where([data-ui-system='v2'], [data-ui-system='v2-portal'])`!):
     - Fix **RTL/LTR eye-toggle collision** on `.ui-v2-auth-password-field .ui-input`:
       Notice password input has `dir="ltr"`, whereas `.ui-v2-auth-password-field` sits in RTL flow with `.ui-v2-auth-password-toggle` positioned at `inset-inline-start` (= physical right). Update padding to reserve space cleanly on the toggle side AND keep text clear (`padding-inline-start: calc(var(--ui-v2-size-target-min) + var(--ui-v2-spacing-8)); padding-inline-end: var(--ui-v2-spacing-16);` — Wait! Because the `<AppInput>` itself has `dir="ltr"`, in CSS Logical Properties `padding-inline-start` on a `dir="ltr"` element is the **LEFT** side, NOT the RTL parent's `inset-inline-start` (which is the **RIGHT** side)!! **THAT** was the CSS bug causing text to overlap the eye icon on `dir="ltr"` inputs inside an RTL parent! Fix it accurately: keep `.ui-v2-auth-password-toggle` aligned cleanly (or put `padding-right` when `html[dir="rtl"]` / `padding-inline-end` on `[dir="ltr"]` matching whichever physical side `.ui-v2-auth-password-toggle` occupies: if `.ui-v2-auth-password-toggle` is in RTL parent with `inset-inline-start`, that is physical right, so `.ui-v2-auth-password-field .ui-input[dir='ltr']` needs `padding-right: calc(var(--ui-v2-size-target-min) + var(--ui-v2-spacing-8)); padding-left: var(--ui-v2-spacing-16);` — OR even better: position `.ui-v2-auth-password-toggle` using `[dir='rtl']` or `right`/`left` cleanly so physical alignment matches both RTL parent and LTR input 100%!). Verify carefully!
     - Ensure Auth `<input>` / `<textarea>` rules enforce `font-size: max(1rem, var(--ds-font-base, 16px));` (>=16px prevents iOS Safari zoom).
     - Implement **real M3 motion** for `.ui-v2-auth-login-spinner` (using `@keyframes m3-spin` defined in `src/styles/m3/motion.css`, NEVER inside `design-system-v2.components.css`!) AND transitions for `.ui-v2-auth-state-*` and `.ui-v2-auth-fade-*` (with full `@media (prefers-reduced-motion: reduce)` disable in `motion.css` / scoped SFCs!).
     - Ensure Auth error/timer/countdown/meta/invite-route/progress surfaces resolve cleanly via `--ui-v2-*` → `--md-sys-*` tokens in BOTH Light and Dark themes (`designSystemV2.test.ts` stays 100% green).

---

## Verification (Mandatory Before Finishing)

Run all 4 gates from `/root/trading-bot/wt-m3-unification/frontend` and confirm exit 0 on every one:
```bash
PATH="/root/.local/share/node-m3/bin:$PATH" npm run guard:ui
PATH="/root/.local/share/node-m3/bin:$PATH" npm run test:unit:run
PATH="/root/.local/share/node-m3/bin:$PATH" npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage8 PATH="/root/.local/share/node-m3/bin:$PATH" npm run build
```

Verify `git status --short` shows NO edits to `ShareReceiveView.vue`, any of the other 84 Messenger files, Market files, Stage 7B files, or `router/index.ts`. Do NOT commit.
