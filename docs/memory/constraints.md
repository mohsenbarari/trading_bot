# Constraints

- Secrets never enter memory/prompts/logs/artifacts/`/tmp`/Git; keep them root-only
  and never print/hash them.
- Runtime-config tests must set `APP_ENV_FILE=config/unit-test.env.example`; never load the live `.env`.
- Market Store uses canonical Toman magnitude guards; never restore Rial or reconvert normalized legacy values.
- Point-in-time estimates preserve event/availability/local-insert bounds and the
  historical cutoff; pin SQLite before timestamping and transfer before generation.
- Estimator research cannot write beside live models; staging flag and separate manual promotion are mandatory.
- Parity freezes time and aligns XAU; minute buckets do not prove loss. Field presence is schema, not financial, drift.
- Preserve user changes; use one integration worktree plus at most two
  expiring Stage worktrees with task/base/locks/owner and cleanup.
- Generated artifacts have bounded retention; keep active/rollback releases, open-incident evidence and the last restorable backup.
- Keep IDE state and non-example `.env*.local` untracked.
- External deploy/production/sync/destruction requires scoped verification and explicit authorization.
- Queue-v1 is authorized; production deploy is separate. Staging/production Telegram identities stay distinct; collisions block cutover.
- Telegram multi-publisher/B2B is fail-closed and needs explicit enablement.
- Offer `created_at` is the immutable lifetime anchor. Staging matrices record queue entry separately and use approved test lifetime, never schema rewrite.
- Noncanonical trade-delivery may keep `offer_id` null; enqueue/repair carries source notes/home context.
- Silent first-page offer refresh replaces the authoritative snapshot; merge only when additional pages are already loaded.
- Web offer-overtime preference belongs under Account/Settings; never render it in the Market feed.
- Finland consolidation is topology-only: preserve Web/Bot policy, contract,
  state, timing and side effects. Fixes need separate approval; unknown parity blocks.
- Desk fusion applies the venue market clock before any number, never zeroes
  variance across a Sunday reopen, and applies the pre-event shield prior exactly once.
- Planning/review must pass `rules/adversarial-engineering.md` (zero-loss carry-forward, pre-flight counterexamples, schema checks, break-testing).
- V3.2 invariants: signed `lag = matched_close - target_close`, separate `latest`/`extrema` refs, pre-fit clone dedup, locked steps `1..12` vs TTM, factor-only `4B`.
- V4.0.1 closed-bar & settlement invariants: look up completed bars only via `bar_close_epoch = bar_open_epoch + bar_width_sec <= T`; mark `NO_TARGET_BAR` only after DB `max_bar_close_epoch >= target_epoch + max_target_lag_sec`; settle Desk 3 bubble synchronously via 3-leg parity and keep all settled rows immutable (`ON CONFLICT ... WHERE outcome_status = 'PENDING'`).
- V4.0.1 parity & anti-pendulum invariants: distinguish `HALTED` from calendar `CLOSED`, allow real `100,000,000` Toman Abshodeh trades, use additive log-parity blending + round-trip drift centering + nested OOF encoding/stacking, verify benchmarks via the single production pipeline, and pair every fix with opposite-extreme tests (`FLAT <= 65%` and `0.15 <= up_share <= 0.85`).
- V4.0.4 structural locks: enforce source-watermark frontier closed-bar cutoffs (`DEFAULT_SOURCE_OHLCV_DB` lag+value parity), half-open `[since, now_ep)` bounded backfills, Herat/Abshodeh typo scrubber escape hatches with `DISTINCT`+`TOMORROW/PAPER_NORMAL`+`price_toman>0` Herat warmup anchors, single-layer warmup damping, per-side `>=0.50` raw-tail CQR floors, `positive_only=True` 5m analog resampling, normalized-only news regexes with pure `_NON_IRAN_GEO_RE` / per-candidate denial retraction / `FILTERED_NOISE` exclusion, NumPy 2.x `bool_` + positive-only SQL spend `SUM`, `ALREADY_WRITTEN_SKIP` gap/staleness checks, and the 52-component promotion + `TRUNCATE_FUTURE` real-data gate.
- V4.1.0 frozen-core invariants: quarantine deferred modules (`chart_analog`, `telegram_publisher`) in `v4_brain/_deferred/`, drop dead Dukascopy code, lock combiners to ONLY IC-gated `CONVEX_NONNEG` (tie-safe `scipy.stats.spearmanr`, `ic_gate=0.01`, active-pod logit floor `0.20/n_act`, zero-return exclusion) and additive `STRUCTURAL_BLEND`; enforce shared `HeratTypoScrubber` + re-entrant `v4_brain_lock` + URL-quoted `_ro_uri`; emit `CLOSED_TARGET` (overnight/weekend) and `INFO_ONLY` (Desk 5) excluded from Lock 5 stall/`NO_TARGET_BAR` denominators; evaluate `_legs_ready_at` on `bar_open = ep - 60`; never reuse damped `existing_hd` rows in live runner; scope live CQR to `origin_epoch > trained_epoch AND engine_version = ?` with pre-shock cross-horizon band non-inversion; report TwelveData `error_backoff` as `ok=False`; keep Gemini keys strictly in `x-goog-api-key` headers with error redaction and fail-closed `daily_budget_usd`; pass `tests/test_v4_lifecycle_72h.py` + `verify_v4_real_data_gate.py` + zero-memory audit (`0 CRITICAL, 0 HIGH`).
- V4.1.0 production cutover (2026-12-29): `v4-brain.{service,timer}` (every 15m, `--enable-ai --audit`) and `v4-brain-retrain.{service,timer}` (Fri 02:30 UTC) are the primary forecast units — leave `MARKET_POSTGRES_HOST` unset in systemd units so `resolve_postgres_host()` auto-discovers the Docker Postgres IP (`172.20.0.2`). Dashboard (`coin-rate-estimator-dashboard.service`) reads `V4.1.0` strictly via pure-stdlib `v4_brain/dashboard_adapter.py`. Old `v33-brain*` units, 3 orphaned drop-in dirs, and ~415 MB forecast DBs/models are retired/deleted with compact secret-free rollback tarball at `/srv/trading-bot/market-data/v33-brain-retired-backup-20261229.tar.gz` (`1.7M`); keep `core/market_intelligence/v33_brain/` Python modules and shared news/calendar/storefront files (`news_intel.sqlite3*`, `macro_calendar.sqlite3*`, `vip_telegram_latest.json`, `.news_ai.env`) untouched. Lock 4 (`check_direction_balance_lock`) requires `distinct_origins >= min_total_for_flat` / `min_nonflat_for_balance` (thresholds unchanged) so 4 correlated intraday cycles cannot falsely trigger pooled pod collapse.
