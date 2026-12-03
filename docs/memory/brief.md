# Project Brief

Purpose:
- Gold/Coin Trading Bot is a Persian-first trading system for invite-based users and administrators.
- It provides trading offers and execution, OTP-first authentication, sessions, notifications, chat/media, and operational controls through API, Telegram, and web surfaces.

Current direction:
- Preserve production safety while evolving the Telegram bot, FastAPI backend, Vue PWA, and cross-server sync/observability workflows.
- Evolve the Vue PWA toward a native iOS/Android feel; keep Market protected. Messenger frontend restyle is fully free on the native-standardization track; behavior, album rules, and legacy-default rollout stay frozen and reversible.
- Treat the repository's current code and approved roadmaps/runbooks as authoritative; verify behavior with focused tests and diffs before release work.

System shape:
- FastAPI backend (`main.py`), aiogram bot (`run_bot.py`), Vue 3 + TypeScript PWA (`frontend/`), PostgreSQL, Redis, Docker Compose, and Telegram/SMS integrations.
- Deployed on a consolidated two-site topology: **Finland Primary (`65.109.214.203`)** running co-located `app` + `bot` on shared PostgreSQL/Redis (`CO_LOCATED_FINLAND_MODE=true`), the 7-container Market Intelligence pipeline, and the estimator dashboard (`coin.362514.ir:30486`), plus **Iran Standby (`95.38.164.29`)** running fenced read-ready `app` (`WEB_WRITE_FENCED=true`) synced every 10 minutes via `AES-256-GCM` bundles through Arvan Object Storage (`production-sync-coin` / `lean-standby-v1/`) with zero direct Finland↔Iran traffic.
- Legacy runtime code remains in `api/`, `bot/`, and `models/`; `src/` is a gradual Clean Architecture migration, not a replacement already completed.
- Start orientation with `LOCAL_ASSISTANT_CONTEXT.md` and `docs/architecture/LEAN_FINLAND_CONSOLIDATION_RUNBOOK.md`; use `docs/PROJECT_DOCUMENTATION.md` for deeper scope.
