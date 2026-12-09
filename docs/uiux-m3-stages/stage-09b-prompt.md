# Stage 9B: Unified Gold M3 Messenger Composer, Menus, Message Sub-components, Location Pin Fix & ShareReceive Preview

Execute Stage 9B in `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
Always prepend Node 24 to `PATH` before any Node/npm/npx command:
```bash
export PATH="/root/.local/share/node-m3/bin:$PATH"
```
Do **not** create a git commit at the end; leave all changes cleanly in the working tree for forensic audit and final verification.

---

## Non-Negotiable Guardrails & Frozen Contracts
1. **Stay strictly inside `/root/trading-bot/wt-m3-unification`**: never touch `/root/trading-bot/trading_bot`, live `.env`, Docker containers, or systemd units.
2. **Messenger frozen invariants**:
   - Preserve `messenger_ui_version = 'legacy'` default & rollback.
   - Preserve 100% of REST/WS payload schemas, negative room keys (`-group_id`, `-1_000_000_000 - channel_id`), `album_id + album_index` logic, resumable upload batches, download queues, IndexedDB store schemas/keys, and role/room permissions.
   - **NEVER** introduce `--ui-v2-` or `data-ui-system` strings into any of the 85 Messenger runtime files.
   - **NEVER** edit `frontend/src/components/CreateChannelView.vue` (its SHA256 must stay locked at `NATIVE_M3_CREATE_CHANNEL_SHA256`), any of the 20 Market files, or `frontend/src/views/DashboardView.vue`.
   - Keep the exact 85-file Messenger runtime path set (`count: 85`, `pathSetSha256: 'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`).
   - Do **not** restyle the large modals reserved for Stage 9C (`AttachmentMenu.vue`, `ChatLightbox.vue`, `ChatGroupManagerModal.vue`, `ChatNewConversationModal.vue`, `GalleryPreviewModal.vue`, `ImageEditorModal.vue`, `AdminBroadcastModal.vue`). Only add the single `<slot name="preview" />` hook in `ChatForwardModal.vue` described below.
3. **Single Unified Gold Material Design 3 Palette**:
   - Use ONLY unified M3 / bridged Messenger CSS custom properties (`--messenger-*`, `--md-sys-*`, `--md-ext-*`), so both **Light** and **Dark** themes render with >=4.5:1 AA contrast.
   - Do **not** leave hardcoded palette hex literals or legacy `--ds-primary-*` / raw `rgba(...)` white/slate backgrounds on surfaces, controls, borders, or text.
   - Use `dvh` instead of bare `100vh` / `70vh` for viewport sizing, include `env(safe-area-inset-top/bottom, 0px)` where appropriate, enforce `>=48px` interactive touch targets where specified, and guard transitions/animations with `@media (prefers-reduced-motion: reduce)`.

---

## Target Files & Exact Requirements

### 1. `frontend/src/components/chat/ChatInputBar.vue`
- Replace all hardcoded hex colors (`37` occurrences) and legacy palette colors with unified Gold M3 tokens (`--messenger-*`, `--md-sys-*`, `--md-ext-*`), ensuring full Light + Dark AA contrast for input field, composer bar surface, reply/edit preview strip, mention autocomplete popover, upload/voice recording bar, and disabled/active states.
- Ensure primary interactive controls (send button, attach button, mic/voice button, emoji button, cancel reply/edit button, cancel voice recording button) meet `>=48px` (`var(--messenger-touch-target, 48px)`) hit targets without breaking any `ChatInputBar.test.ts` layout or selector expectations.
- Preserve safe-area bottom clearance (`env(safe-area-inset-bottom, 0px)`) and `@media (prefers-reduced-motion: reduce)` handling.
- Preserve 100% of composer draft, mention autocomplete, voice recording, reply/edit preview, file/media attach triggers, and existing `ChatInputBar.test.ts`.

### 2. `frontend/src/components/chat/ChatContextMenu.vue`
- Replace `100vh` fallback with `100dvh` (`max-height: calc(100dvh - 16px)`).
- Replace all hardcoded hex colors (`10` occurrences) with Gold M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-error`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-sys-color-outline-variant`, `--md-sys-elevation-level3`, etc.) and reduced-motion guards.
- Preserve exact menu clamping/positioning math and all `ChatContextMenu.test.ts` assertions.

### 3. `frontend/src/components/chat/ChatLocationModal.vue` + new `frontend/src/components/chat/ChatLocationModal.test.ts`
- **Fix pin drift bug**:
  - Remove the CSS-fixed `.center-pin` overlay rendered outside `<l-map>`.
  - Import `LMarker` and `LIcon` from `@vue-leaflet/vue-leaflet` alongside `LMap, LTileLayer`.
  - Render `<l-marker :lat-lng="[normalizedLocation.lat, normalizedLocation.lng]"><l-icon :icon-size="[36, 48]" :icon-anchor="[18, 48]" class-name="location-map-pin-icon">...</l-icon></l-marker>` containing the inline SVG map pin with `fill="var(--md-sys-color-error)"` (zero external PNG icon requests, zero pin drift on map pan/zoom).
- Replace `100vh` / `70vh` with `100dvh` / `70dvh`.
- Replace all hardcoded hexes (`7` occurrences) and raw `rgba` colors with Gold M3 tokens (`--messenger-overlay-strong`, `--md-sys-color-surface-container-low`, `--md-sys-color-surface-container`, `--md-sys-color-outline-variant`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-elevation-level4`).
- Keep `useOverlayA11y`, `>=48px` header buttons, and reduced-motion rules.
- Create `frontend/src/components/chat/ChatLocationModal.test.ts` verifying:
  - `LMarker` binds `latLng` to `[lat, lng]` and updates when the `location` prop changes,
  - no `.center-pin` fixed overlay exists,
  - close button and Escape key emit `'close'`.

### 4. `frontend/src/components/chat/LocationViewerModal.vue`
- Replace `100vh` with `100dvh`; add `env(safe-area-inset-top, 0px)` header clearance so the header sits cleanly below notched mobile status bars.
- Replace all hardcoded hexes (`4` occurrences) and bare `white` with Gold M3 tokens (`--md-sys-color-surface`, `--md-sys-color-surface-container-low`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-outline-variant`, `--md-sys-color-error` on the pin SVG).
- Preserve 100% of `LocationViewerModal.test.ts` and `LMarker` / `LIcon` bindings.

### 5. `frontend/src/components/chat/ChatSearchBottomBar.vue`
- Replace all hardcoded hexes (`4` occurrences) with Gold M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-primary`, `--md-sys-color-outline-variant`), ensure prev/next/close buttons are `>=48px`, add `env(safe-area-inset-bottom, 0px)` clearance, and add reduced-motion handling.

### 6. `frontend/src/components/chat/EmojiStickerPicker.vue`
- Replace all hardcoded hexes (`9` occurrences) with Gold M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-surface-container-high`, `--md-sys-color-primary`, `--md-sys-color-on-primary`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-error`, `--md-sys-color-outline-variant`), ensuring Light + Dark AA contrast and `@media (prefers-reduced-motion: reduce)` guards.

### 7. `frontend/src/components/chat/MessengerLoadingScreen.vue`, `frontend/src/components/chat/ChatSkeleton.vue`, `frontend/src/components/chat/ConversationSkeleton.vue`
- Replace all hardcoded hexes and raw `rgba` shimmer colors with M3 tonal surface tokens (`--md-sys-color-surface`, `--md-sys-color-surface-container-high`, `--md-sys-color-surface-container-highest`, `--md-sys-color-outline-variant`) with `@media (prefers-reduced-motion: reduce)` disabling shimmer animations.
- Keep `ChatSkeletons.test.ts` 100% intact (exact class names `.skeleton-item`, `.skeleton-name`, `.skeleton-preview`, `.skel-msg`, `.skel-received`, `.skel-sent`, `.skel-text.short`, `.skel-bubble` and deterministic inline percentage widths).

### 8. `frontend/src/components/chat/ChatUserListRow.vue`
- Replace all hardcoded hexes (`16` occurrences) and legacy `--ds-primary-*` fallbacks with Gold M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-error`, `--md-ext-color-success`, `--md-sys-color-outline-variant`), ensure `>=48px` row/action touch targets, and keep `ChatUserListRow.test.ts` 100% intact.

### 9. `frontend/src/components/chat/ChatVirtualTimeline.vue`
- Replace hardcoded `rgba`/`#fff` on `.virtual-date-row button` and focus outline with the exact same Gold M3 date chip tokens as `ChatRoomContainer.vue` (`min-height: 32px`, `--md-sys-shape-corner-full`, `--md-sys-color-surface-container-highest`, `--md-sys-color-on-surface`, `--md-sys-color-outline-variant`, `--md-sys-elevation-level1`, `--md-sys-color-primary` focus outline).

### 10. `frontend/src/components/chat/messages/ForwardedHeader.vue` & `frontend/src/components/chat/messages/ReplyPreview.vue`
- Replace all hardcoded hexes (`6` + `4` occurrences) with Gold M3 tokens.
- **CRITICAL AA contrast fix inside primary-Gold `.is-sent` bubbles**:
  - In `ForwardedHeader.vue`: `.forwarded-banner.is-sent`, `.forwarded-banner.is-sent .forward-icon`, and `.forwarded-banner.is-sent .forward-title` MUST use `var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary))` (do **not** use green `--messenger-chat-success` on the gold sent bubble, as it fails contrast!). On received bubbles, `.forwarded-banner` uses `--md-sys-color-on-surface-variant`, while `.forward-icon` and `.forward-title` use `--md-sys-color-primary`. Keep `opacity` high enough (`>= 0.88`) for crisp AA readability.
  - In `ReplyPreview.vue`:
    - Received `.reply-context`: `border-inline-start: 3px solid var(--md-sys-color-primary); background: color-mix(in srgb, var(--md-sys-color-primary) 10%, transparent);` and `.reply-author { color: var(--md-sys-color-primary); }`.
    - Sent `.reply-context.is-sent`: `border-inline-start: 3px solid var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); background: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 14%, transparent);` and `.reply-context.is-sent .reply-author { color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); }`.
- Preserve 100% of `ForwardedHeader.test.ts` and `ReplyPreview.test.ts`.

### 11. `frontend/src/components/chat/ChatForwardModal.vue` (minimal slot hook ONLY) + `frontend/src/views/ShareReceiveView.vue` (+ `ShareReceiveView.test.ts`)
- In `ChatForwardModal.vue`: insert `<slot name="preview" />` cleanly right after `.forward-modal-header` and before `.forward-modal-chips`. Do **not** alter other parts of `ChatForwardModal.vue` (full restyle is Stage 9C).
- In `ShareReceiveView.vue`:
  - Keep the entire share upload/send pipeline, error handling, `deleteSharedPayload`, and router redirects intact.
  - Add `editableCaption = ref('')`, initialized in `onMounted` from the initial merged `title`/`text`/`url` value (`mergedText`). Compute `outgoingText = computed(() => editableCaption.value.trim())` and send `outgoingText.value` in `handleTargetsPicked` (instead of `mergedText.value`) so unchanged submissions send identical text while edited captions send the user's edited caption.
  - Generate object URL thumbnails (`URL.createObjectURL(entry.blob)`) for image files (safely guarded with `typeof URL?.createObjectURL === 'function'`) and revoke all created object URLs in `onBeforeUnmount`.
  - Pass a `#preview` slot block inside `<ChatForwardModal>` rendering a crisp M3 Share Preview card:
    - Summary header (`محتوای آماده اشتراک‌گذاری` + count chip when files are present),
    - Horizontal compact strip of shared files (thumbnail `<img>` for images or document icon pill + file name + formatted size),
    - Optional editable caption `<textarea data-test="share-caption-input" aria-label="متن یا توضیح پیام" placeholder="توضیح دلخواه اضافه کنید..." v-model="editableCaption" rows="2" />`.
  - Unify `ShareReceiveView.vue` `<style scoped>` onto unified Gold M3 tokens (`--messenger-surface-page`, `--md-sys-color-surface-container`, `--md-sys-color-surface-container-low`, `--md-sys-color-surface-container-high`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-outline-variant`, `--md-sys-color-primary`, `--md-sys-color-error`, `--md-ext-color-warning`), zero hardcoded hexes.
- In `frontend/src/views/ShareReceiveView.test.ts`:
  - Update the `ChatForwardModal` stub template to include `<slot name="preview" />`.
  - Keep ALL existing tests passing without weakening any assertion, and add tests confirming:
    1. File preview metadata & initial text render in `#preview`,
    2. Editing `[data-test="share-caption-input"]` causes `sendMessageRaw` (via `fetch`) to send the updated caption text (and clearing it skips sending a trailing text message when files exist).

### 12. Guard & Memory Updates
- In `frontend/scripts/lib/stage4-protected-surface-guard.mjs`:
  - Recompute `NATIVE_M3_MESSENGER_EVIDENCE` (`contentBytes` and `sha256` across the exact 85 files; `count` MUST stay `85` and `pathSetSha256` MUST stay `'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`). Never mutate any historical constant above it!
  - In `assertNativeM3MessengerDisposition(entries)`, add a fail-closed check verifying `frontend/src/components/chat/ChatLocationModal.vue` uses `LMarker` and does not reintroduce `.center-pin`.
- In `frontend/scripts/stage4-protected-surface-guard.test.mjs`:
  - Add a unit test under `assertNativeM3MessengerDisposition` verifying it fails closed if `ChatLocationModal.vue` loses `LMarker` or reintroduces `.center-pin`.
- In `docs/memory/areas/frontend-uiux.md`:
  - Add one concise 1–2 line Stage 9B bullet at the top of `## Decisions`.

---

## Required Verification (Run Before Finishing)
Run every command inside `/root/trading-bot/wt-m3-unification/frontend` with Node 24 in `PATH`:
```bash
export PATH="/root/.local/share/node-m3/bin:$PATH"
npm run guard:ui
npm run test:unit:run
npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage9b npm run build
```
All four commands MUST exit with code `0` with zero errors or skipped tests. Remember: do **not** run `git commit`.
