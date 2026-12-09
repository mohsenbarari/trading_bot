# Frontend UI/UX

Load for Vue/PWA refactoring, Design System V2, Figma/Sites evidence, or shared UI work.

## Decisions

- 2026-12-09 | Native M3 Stage 1 on `feat/native-m3-unification`: one Gold Material Design 3 foundation (`src/styles/m3/{tokens,typography,motion,surfaces}.css`) replaces the four competing dialects. `--ds-*` names stay defined in `main.css` but now alias `--md-sys-*`/`--md-ext-*`; V2 semantic colour roles bridge to the same M3 roles; Tailwind v4 `@theme` is active and `tailwind.config.js` is deleted; `useTheme` persists `app_theme_mode` (`system|light|dark`) and `useThemeColor` owns `<meta theme-color>` plus Telegram chrome; `index.html` allows pinch zoom and paints the M3 boot loader. `guard:ui` now runs `check-design-system-m3-guards.mjs` instead of the V2/8B guards, which stay available as `guard:ui:v2`/`guard:ui:stage8b`.
- 2026-08-28 | Native App V2 on `candidate/webapp-native-app-v2` passed independent supervisor audit for all 29 non-Market routes: common native widths/spacing, concise copy, peer-visible phone/address, settled initial screenshots, fail-closed fixtures, keyboard/overlay contracts and multi-browser gates. Market and protected interiors stayed frozen. The track is complete and ready for controlled main integration; it is not by itself deployment authority.
- 2026-08-22 | Market is owner-frozen; feed, meter, overtime, calendar confirm, and delivery interiors stay unchanged without explicit owner scope.
- 2026-08-21 | Native standardization V1 receipts on `main` `428dd1a0` stay historical. Production/Sites stay untouched.
- 2026-08-20 | Native means installed PWA: 48px back, bottom primary CTA, shared destructive dialog, keyboard-safe forms, and grouped lists. Today trades stay a horizontal row.

## Constraints

- Messenger restyle may not change schema, WebSocket, upload, cache, `album_id + album_index`, permissions, legacy default, or rollback.
- Current-user authority is token-bound; owner-relation DELETE locks `expected_action`.
- New product CSS uses `--ds-*`. Product inputs use `--ds-control-*` or `App*`.
- M3 Stage 1+: `--ds-*`/`--ui-v2-*` names stay frozen but must alias `--md-sys-*`/`--md-ext-*`; never reintroduce a second palette. `main.css` keeps all four `src/styles/m3/*` imports directly after `@import "tailwindcss"`, and no bare `.fade-enter-active` may return under reduced motion.
- Acceptance: WCAG 2.2 AA, keyboard/Escape, reduced motion, 200% zoom, no overflow/unnamed/nested/obscured CTA. Do not declare owner-approved or production-ready.
