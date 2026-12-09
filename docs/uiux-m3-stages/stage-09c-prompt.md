# Stage 9C: Unified Gold M3 Messenger Modals, Media Pickers & Lightbox

Execute Stage 9C in `/root/trading-bot/wt-m3-unification` on branch `feat/native-m3-unification`.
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
   - Preserve 100% of REST/WS payload schemas, negative room keys (`-group_id`, `-1_000_000_000 - channel_id`), `album_id + album_index` rules, resumable upload batches, download queues, IndexedDB store schemas/keys, and role/room permissions.
   - **NEVER** introduce `--ui-v2-` or `data-ui-system` strings into any of the 85 Messenger runtime files.
   - **NEVER** edit `frontend/src/components/CreateChannelView.vue` (its SHA256 must stay locked at `NATIVE_M3_CREATE_CHANNEL_SHA256`), any of the 20 Market files, or `frontend/src/views/DashboardView.vue`.
   - Keep the exact 85-file Messenger runtime path set (`count: 85`, `pathSetSha256: 'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`).
3. **Single Unified Gold Material Design 3 Palette**:
   - Use ONLY unified M3 / bridged Messenger CSS custom properties (`--messenger-*`, `--md-sys-*`, `--md-ext-*`), so both **Light** and **Dark** themes render with >=4.5:1 AA contrast.
   - **Overlay Text Rule**: In cinematic dark media overlays (`ChatLightbox.vue`, `GalleryPreviewModal.vue`, `ImageEditorModal.vue`), ALWAYS use `var(--messenger-overlay-text)` (which resolves to always-white `rgb(255 255 255)` across both themes) over `var(--messenger-message-media-bg)` / `var(--messenger-overlay-strong)` — NEVER use `--md-sys-color-surface-container-lowest` (which becomes dark `#0f0e0a` in Dark Mode!).
   - Replace bare `100vh` / `vh` viewport heights with `dvh` (`100dvh`, `90dvh`, etc.), include `env(safe-area-inset-top/bottom, 0px)`, enforce `font-size: 16px` on mobile text inputs/textareas to avoid iOS zoom, ensure `>=48px` interactive targets on primary controls/rows, and guard transitions/animations under `@media (prefers-reduced-motion: reduce)`.

---

## Target Files & Exact Requirements

### 1. `frontend/src/components/chat/AttachmentMenu.vue` (`49` hexes, `1` `vh`)
- Replace all hardcoded UI hexes and raw white/slate `rgba(...)` backgrounds/borders with unified Gold M3 tokens (`--messenger-*`, `--md-sys-*`, `--md-ext-*`), ensuring crisp Light + Dark AA contrast for the attachment sheet surface, action tiles, gallery picker grid, selected-item badges/counters, camera/location sub-pickers, caption input (`font-size: 16px`), and send buttons.
- Replace bare `vh` viewport heights with `dvh`; preserve `env(safe-area-inset-top/bottom, 0px)`, `>=48px` primary controls/close/send buttons, and `@media (prefers-reduced-motion: reduce)`.
- Preserve Leaflet map markers and style custom marker containers via `:deep(...)` if applicable so no Leaflet default white square appears.
- Preserve 100% of upload/camera/location callbacks and keep every test in `AttachmentMenu.test.ts` passing.

### 2. `frontend/src/components/chat/ChatLightbox.vue` (`5` hexes, `2` `vh`)
- Replace remaining hardcoded hexes (`#fecaca`, `#0f172a`, stray blue `#59b4ff` / `#4ea8ff` / `#6bc7ff` / `#081019`) with Gold M3 tokens (`--md-sys-color-error-container`, `--md-sys-color-on-error-container`, `--md-sys-color-primary`, `--md-sys-color-on-primary`, `--messenger-overlay-strong`, `--messenger-overlay-text`, `--messenger-message-media-bg`).
- Keep the cinematic dark media viewer dark in both Light & Dark themes using `--messenger-message-media-bg` / `--messenger-overlay-strong` and `--messenger-overlay-text` (always white ink — never `--md-sys-color-surface-container-lowest`).
- Replace bare `vh` with `dvh`; ensure `env(safe-area-inset-top/bottom, 0px)`, `>=48px` nav/close/action buttons, Escape/focus handling, reduced-motion rules, and 100% of `ChatLightbox.test.ts` passing.

### 3. `frontend/src/components/chat/ChatForwardModal.vue` (`38` hexes, `2` `vh`)
- **Keep `<slot name="preview" />` immediately after `.forward-modal-header`** intact for `ShareReceiveView.vue`.
- Replace all `38` hardcoded hexes, legacy `--ds-primary-*`, and raw `rgba` white/slate backgrounds with Gold M3 tokens (`--md-sys-color-surface-container-low`, `--md-sys-color-surface-container`, `--md-sys-color-surface-container-high`, `--md-sys-color-primary`, `--md-sys-color-on-primary`, `--md-sys-color-primary-container`, `--md-sys-color-on-primary-container`, `--md-sys-color-on-surface`, `--md-sys-color-on-surface-variant`, `--md-sys-color-outline-variant`, `--md-sys-color-error`, `--md-sys-elevation-level3`, `--messenger-overlay-medium`).
- Replace bare `vh` with `dvh`; ensure `.forward-search-input` is `font-size: 16px`, buttons/rows are `>=48px`, safe-area padding & `@media (prefers-reduced-motion: reduce)` are included, and 100% of `ChatForwardModal.test.ts` + `ShareReceiveView.test.ts` pass.

### 4. `frontend/src/components/chat/ChatGroupManagerModal.vue` (`52` hexes, `2` `vh`)
- Replace all `52` hardcoded hexes and raw white/slate backgrounds with unified Gold M3 tokens (`--md-sys-*`, `--md-ext-*`, `--messenger-*`), ensuring Light + Dark AA contrast for sheet header, avatar/title editor, member rows, role/admin badges, invite/add-member search, danger actions (leave/delete group), and confirm states.
- Replace bare `vh` with `dvh`; ensure text inputs are `font-size: 16px`, primary buttons/rows `>=48px`, safe-area padding & reduced motion are included, and 100% of `ChatGroupManagerModal.test.ts` pass.

### 5. `frontend/src/components/chat/ChatNewConversationModal.vue` (`14` hexes)
- Replace all `14` hardcoded hexes with Gold M3 tokens (`--md-sys-*`, `--messenger-*`), ensure `dvh`, `font-size: 16px` search input, `>=48px` rows/buttons, safe-area padding & reduced motion, and 100% of `ChatNewConversationModal.test.ts` pass.

### 6. `frontend/src/components/chat/GalleryPreviewModal.vue` (`10` hexes)
- Replace all `10` hardcoded hexes with Gold M3 tokens (cinematic dark media backdrop via `--messenger-message-media-bg` / `--messenger-overlay-strong` + always-white `--messenger-overlay-text`; Gold M3 `--md-sys-color-primary` / `--md-sys-color-on-primary` for active selection & send CTA).
- Ensure `dvh`, `font-size: 16px` caption input (if present), `>=48px` primary controls, safe-area padding & reduced motion, and 100% of `GalleryPreviewModal.test.ts` pass.

### 7. `frontend/src/components/chat/ImageEditorModal.vue` (`24` hexes)
- **CRITICAL CANVAS 2D / FABRIC.JS GUARD**:
  - Do **NOT** touch the JavaScript Canvas 2D / Fabric.js hex constants inside `<script setup>` (e.g., `PALETTE`, `brushColor`, `textColor`, canvas `backgroundColor: '#000'`, `cornerColor: '#f59e0b'`, `cornerStrokeColor: '#ffffff'`, `borderColor: '#f59e0b'`), because Canvas / Fabric.js cannot parse CSS `var(...)` strings!
- Replace ONLY the `<style scoped>` modal chrome hardcoded hexes (including `#f59e0b` and stray blue `#2a7fd4`) with unified Gold M3 tokens (`--messenger-message-media-bg`, `--messenger-overlay-strong`, `--messenger-overlay-text`, `--md-sys-color-primary`, `--md-sys-color-on-primary`, `--md-sys-color-outline-variant`).
- Ensure `dvh`, `>=48px` tool/action buttons, safe-area padding & reduced motion, and 100% of `ImageEditorModal.test.ts` pass.

### 8. `frontend/src/components/AdminBroadcastModal.vue` (`4` hexes)
- Replace legacy `--ds-danger-*` / `--ds-success-*` hex fallbacks with Gold M3 tokens (`--md-sys-color-error-container` / `--md-sys-color-on-error-container`, `--md-ext-color-success-container` / `--md-ext-color-on-success-container`).
- Style `.target-grid` and `.target-option` with `--md-sys-color-surface-container-low`, `--md-sys-color-outline-variant`, `--md-sys-color-on-surface`, and clearly visible M3 checkboxes (`width: 20px; height: 20px; accent-color: var(--md-sys-color-primary);`).

### 9. Guard & Memory Updates
- In `frontend/scripts/lib/stage4-protected-surface-guard.mjs`:
  - Recompute `NATIVE_M3_MESSENGER_EVIDENCE` (`contentBytes` and `sha256` across the exact 85 files; `count` MUST stay `85` and `pathSetSha256` MUST stay `'f6af1f961e45d785ba9c752ee670643571086c6a946843807fe6f581d11aea58'`). Never mutate any historical constant above it!
- In `docs/memory/areas/frontend-uiux.md`:
  - Add one concise 1–2 line Stage 9C bullet at the top of `## Decisions`.

---

## Required Verification (Run Before Finishing)
Run every command inside `/root/trading-bot/wt-m3-unification/frontend` with Node 24 in `PATH`:
```bash
export PATH="/root/.local/share/node-m3/bin:$PATH"
npm run guard:ui
npm run test:unit:run
npx vue-tsc --noEmit -p tsconfig.app.json
FRONTEND_BUILD_OUT_DIR=/root/trading-bot/wt-m3-unification/tmp/dist-stage9c npm run build
```
All four commands MUST exit with code `0` with zero errors or skipped tests. Remember: do **not** run `git commit`.
