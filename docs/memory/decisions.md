# Decisions

Entries are newest first.

- 2026-12-03 | Adopted 3-phase CLI workflow (`Gemini Plan -> Cline CLI cline-pass/deepseek-v4.1-flash-1017 via scripts/run_cline_task.py -> Gemini Review & Fix`). Scrubbed all `2,254,286` `PRIVATE_GOLD_OFFER` records + `1,447,529` encrypted descriptions into `market_data.private_gold_scrubbed_offers` (`core/market_intelligence/private_gold_scrubber.py`, `scripts/scrub_private_gold_history.py`, no `market_facts` rewrite): `14,848` auto-corrected (`93.6%` exact `±1M` Toman), `78,175` `TAGGED_DEFERRED_SETTLEMENT`, `74,494` `TAGGED_CONDITIONAL_OFFER`, `4,633` `QUARANTINED_OUTLIER`, yielding `2,096,984` clean ML spot rows; live causal ingress guard (`quality_state='REJECTED'` for unrecoverable outliers, `DEFERRED_SETTLEMENT_NOTE` for weekday/`پس‌فردا`) active before minute aggregation.

- 2026-12-03 | Enforced zero direct network traffic between Finland Primary (`65.109.214.203`) and Iran Standby (`95.38.164.29`): all `AES-256-GCM` database/upload snapshots and release archives transfer exclusively via Arvan S3 (`production-sync-coin`, prefix `lean-standby-v1/`) with fail-closed `WEB_WRITE_FENCED=true` restore guards.

- 2026-12-02 | Consolidated Market pipeline on `65.109.214.203` to 7 containers (direct Postgres outbox adapter + in-process snapshot/prediction-ledger sink, retiring 4 loopback mTLS relays), upgraded `coin_rate_engine` with consensus outlier filtering and Stoikov order-book microprice (`-22%` MAE), and compacted storage (`53 GiB` total).

- 2026-12-02 | Finland Primary (`65.109.214.203`) provisioned with 4GiB swap, Docker 29.10.1, Nginx 1.28.3, SSH key-only hardening, and UFW preserving existing VPN tunnels (`1194/udp`, `51820/udp`, `8443-8444/udp`). Because the project currently has zero active end-users (`active_offers=0`, last trade `2026-09-02`), owner dropped the passive Shadow wait in favor of direct migration + active smoke testing on `65.109.214.203`.

- 2026-12-02 | Owner stopped the 57-stage two-site autopilot and approved the lean 6-phase consolidation onto single Finland Primary (`65.109.214.203`: shared PostgreSQL/Redis for `app` + `bot` + unchanged Market profiles) plus Iran Standby (periodic encrypted snapshot sync, `WEB_WRITE_FENCED=true`). V1 emergency Iran cutover uses single-writer (`TRADING_WRITE_FENCED=true` on Finland); independent Bot + Iran-WebApp outage trading with conflict-free delta sync is deferred to post-cutover V2 while preserving `offer_public_id` and `change_log` hooks. Nightly market-close cutover keeps old Finland hosts off for 3–5d rollback before deletion.

- 2026-09-20 | Temporary emergency Iran standby is independent of the two-site refactor: stage the exact running production image/revision, frontend, encrypted runtime environment, database, uploads and runtime data via Object Storage only. Keep bot/sync worker and background jobs off, but leave web/API serving-ready; emergency cutover is only the human DNS A-record change. DNS and writer changes remain human-controlled.

- 2026-09-02 | `P1-01`: only `main` is long-lived; WA-IR is local and `.local` bounded. Registered, expiring Stage worktrees supersede its one-worktree rule.

- 2026-08-26 | Parity freezes one HMAC owner window, pinned lanes, and one clock. Compare final facts/aligned snapshots; separate value, metadata, and schema drift. Minute XAU is no event oracle.
- 2026-08-25 | Market Intelligence is Docker-native. One immutable image exposes isolated commands; persistent data/models/sessions/secrets stay mounted. Shadow-first cutover forbids dual Telegram-session owners.
- 2026-08-25 | Market Facts first use an authenticated isolated private-network lane; product sync initially stays unchanged. General sync follows only after parity/failure/rollback/observability gates.
- 2026-08-24 | Normal capture uses authoritative `source_id`, receipt availability, 30m channel reconciliation, and 6h graph+2h ancestors. The 2026-08-28 cutover alone supersedes timing; one-gram `NO_DATA` still requires proven absence and gap-free transport.
- 2026-08-23 | Split Queue is fail-closed: `primary` polls, one `executor` owns lanes/OTP, APIs produce. Preserve rows after no-op rehearsal; pools all/executor=15+10 and primary=12+8. Retain lease ACK, 1.05s cadence, freshness/retention/`sent` index.
- 2026-08-22 | Release signatures ignore bytecode, not source. Quiet markets may publish bound `SAFE_NO_DATA`, then replace atomically. Queue forward redeploy keeps one owner; cutover evidence is separate. Iran nginx uses `www-data` ACL.
- 2026-08-21 | Queue-v1/guarded inference authorized; six staging identities passed and shared fleet stays off. Web/Bot limits include overtime; tier-2 cannot publish. OTP quota replaces oldest session and flags 2/24h, 5/7d, 7/30d.
- 2026-08-19 | Authorized profiles show full mobile/address as plain contact rows; unrelated presence, relation, trade, and management data stay excluded.
- 2026-08-17 | Staging OTP is encrypted on foreign Redis; API is producer-only; bot ACK+DELETEs terminal commands. SMS without approved staging credentials stays blocked.
- 2026-08-15 | Staging sync resets exact resources on both hosts, validates all 23 shared tables/both origins, and mounts probes with `APP_ENV_FILE=/dev/null`.
- 2026-08-12 | Relationship labels require eligible confirmed trades. Iran offers get one bounded signed-sync attempt; only full ACK delivers. Alembic restores `f9b` before `f9c`; `fb1` repairs all-absent `fa0`. Inference normalizes canonical Toman once.
- 2026-08-11 | MemoryCustodian governs reviewed Markdown through a thin `AGENTS.md` bootstrap; local `.env*.local` files stay untracked.
- 2026-08-10 | Runtime `api/`, `bot/`, and `models/` remain authoritative while `src/` migrates incrementally. FastAPI, Telegram bot, and Vue PWA are first-class.
