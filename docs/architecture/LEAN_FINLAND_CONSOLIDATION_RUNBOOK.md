# Lean Finland Primary Consolidation & Iran Standby Runbook

Status: code & tooling verified on `feat/lean-finland-consolidation`; remote execution gated on explicit operator authorization.

## 1. Target Topology Summary

| Site | Host | Runtime Stack | Database & Redis | Writer Role (Normal) |
| --- | --- | --- | --- | --- |
| **Finland Primary** | `65.109.214.203` (`ubuntu-32gb-hel1-1`, 16 vCPU / 32 GB RAM) | `docker-compose.finland.yml` (`app` + `bot` + `migration` + `db` + `redis` + `tileserver`) + unchanged Market `web` & `bot` profiles via `deploy/market-data/compose.finland.yml` | Single shared PostgreSQL + single shared Redis (`CO_LOCATED_FINLAND_MODE=true`) | Active Writer (`WEB_WRITE_FENCED=false`, `TRADING_WRITE_FENCED=false`, even `trade_number_seq` parity `0`) |
| **Iran Standby** | Existing Iran host | `docker-compose.iran.yml` (`app` + `db` + `redis` + `tileserver`; zero Bot processes, `BOT_TOKEN=""`) | Local standby PostgreSQL refreshed from periodic AES-256-GCM snapshots | Warm Read-Ready Standby (`WEB_WRITE_FENCED=true`, `BACKGROUND_JOBS_ENABLED=false`, odd `trade_number_seq` parity `1`) |

Key invariants preserved:
- `app` runs `SERVER_MODE=iran` with `BOT_TOKEN=""` (WebApp rules & SMS.ir boundary intact).
- `bot` runs `SERVER_MODE=foreign` with `SMSIR_API_KEY=""` (Telegram execution & Queue-v1 boundary intact).
- `CO_LOCATED_FINLAND_MODE=true` makes both `iran` and `foreign` rows locally authoritative on the shared PostgreSQL, eliminates cross-Finland HTTP forwarding and `sync_worker`, and routes Telegram OTP directly through shared Redis.
- All host container ports bind strictly to `127.0.0.1`.
- `offer_public_id`, rolling `change_log` retention (`CHANGE_LOG_RETENTION_HOURS=168`), and disjoint `trade_number_seq` parity (`Finland=even`, `Iran=odd`) are preserved for post-cutover V2 outage delta sync.

---

## 2. Phase 3 — Provisioning `65.109.214.203`

Run read-only audit first, then idempotent hardening once authorized:

```bash
# 1. Read-only check
sudo bash scripts/provision_finland_primary.sh --check

# 2. Apply idempotent baseline (4 GiB swap, UFW 22/80/443, SSH key-only + no X11 + boot service, Docker, Nginx, /srv/trading-bot 0700 dirs)
sudo bash scripts/provision_finland_primary.sh --apply

# 3. Re-verify
sudo bash scripts/provision_finland_primary.sh --check
```

---

## 3. Phase 4 — Shadow Rehearsal on `65.109.214.203`

Shadow uses a **separate staging Telegram bot token** and staging domain/port — never the live production bot token while `65.109.216.187` is polling.

```bash
# 1. Restore read-only Web-Finland dump into target PostgreSQL, then run dry-run merge against Bot-Finland dump:
python3 scripts/merge_finland_databases.py \
  --web-db-url "$SHADOW_WEB_DUMP_DB_URL" \
  --bot-db-url "$SHADOW_BOT_DUMP_DB_URL" \
  --target-db-url "$SHADOW_TARGET_DB_URL" \
  --allow-active-offers \
  --dry-run

# 2. Execute real idempotent merge + uploads merge & SHA-256 verification:
python3 scripts/merge_finland_databases.py \
  --web-db-url "$SHADOW_WEB_DUMP_DB_URL" \
  --bot-db-url "$SHADOW_BOT_DUMP_DB_URL" \
  --target-db-url "$SHADOW_TARGET_DB_URL" \
  --web-uploads-dir /srv/trading-bot/staging/web_uploads \
  --bot-uploads-dir /srv/trading-bot/staging/bot_uploads \
  --target-uploads-dir /srv/trading-bot/uploads \
  --allow-active-offers

# 3. Start unified Finland stack:
docker compose -f docker-compose.finland.yml up -d

# 4. Start unchanged Market web + bot profiles side-by-side (loopback ports 9443 & 9444, static bridge IPs):
# Market env includes: MARKET_PRIVATE_BIND_IP=127.0.0.1, MARKET_BOT_PRIVATE_IP=172.29.240.12,
# MARKET_WEB_PRIVATE_IP=172.29.240.22, MARKET_WEB_SNAPSHOT_RECEIVER_PORT=9444
docker compose \
  -f deploy/market-data/compose.yml \
  -f deploy/market-data/compose.web.yml \
  -f deploy/market-data/compose.bot.yml \
  -f deploy/market-data/compose.finland.yml \
  --profile web --profile bot up -d
```

### Shadow Sign-Off Checklist
1. `merge_finland_databases.py` reports `shared_tables_verified = 23` and `0` missing `chat_files`.
2. WebApp login requests Telegram OTP -> delivered by `bot` via shared Redis (`0` HTTP peer calls, `BOT_TOKEN` empty inside `app`).
3. Offer created in `bot` appears immediately in WebApp; trade executed in WebApp triggers notification in `bot` without `sync_worker`.
4. Market `web` (`127.0.0.1:9443`) and `bot` (`127.0.0.1:9444`) profiles run simultaneously without port or container collisions.
5. `scripts/switch_emergency_writer.py fence-finland` returns HTTP `503` (`WRITE_FENCED`) on WebApp write endpoints and blocks Bot trading commands cleanly; `unfence-finland` restores normal writes.

---

## 4. Phase 5 — Iran Standby Encrypted Snapshot Staging & V1 Emergency Switch

### One-Time Key Setup (`0600` root-only)
```bash
python3 scripts/iran_standby_snapshot.py keygen --key-file /srv/trading-bot/secrets/standby.key
```

### Periodic Finland -> Iran Snapshot Staging (Every 5–10 Minutes)
```bash
# On Finland Primary:
docker exec trading_bot_db pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB" > /srv/trading-bot/backups/latest.dump
python3 scripts/iran_standby_snapshot.py pack \
  --db-dump /srv/trading-bot/backups/latest.dump \
  --uploads-dir /srv/trading-bot/uploads \
  --key-file /srv/trading-bot/secrets/standby.key \
  --output-dir /srv/trading-bot/standby-outbox \
  --keep-last 3
```
Transfer `/srv/trading-bot/standby-outbox/latest.manifest.json` and the referenced `.bundle.enc` to Iran Standby (or Object Storage) and restore into the fenced Iran standby DB (`WEB_WRITE_FENCED=true`).

### Emergency Outage Cutover (V1 Single-Writer)
1. **Fence Finland Primary** (if reachable):
   ```bash
   python3 scripts/switch_emergency_writer.py --env-file /srv/trading-bot/app/.env fence-finland
   docker compose -f docker-compose.finland.yml up -d app bot
   ```
2. **Unpack latest verified snapshot & activate Iran WebApp**:
   ```bash
   python3 scripts/iran_standby_snapshot.py unpack \
     --bundle /srv/trading-bot/standby-inbox/<snapshot_id>.bundle.enc \
     --manifest /srv/trading-bot/standby-inbox/latest.manifest.json \
     --key-file /srv/trading-bot/secrets/standby.key \
     --output-dir /srv/trading-bot/standby-restore
   # Restore database.dump into Iran PostgreSQL, then unfence Iran WebApp:
   python3 scripts/switch_emergency_writer.py --env-file /srv/trading-bot/app/.env activate-iran
   docker compose -f docker-compose.iran.yml up -d app
   ```
3. Switch WebApp DNS A-record to Iran Standby.

### Post-Outage Failback to Finland Primary
1. Fence Iran (`switch_emergency_writer.py fence-iran` + `docker compose -f docker-compose.iran.yml up -d app`).
2. Pack encrypted snapshot on Iran, unpack & `pg_restore` onto Finland Primary (`migration` automatically realigns `trade_number_seq` above global `MAX(trade_number)`).
3. Unfence Finland (`switch_emergency_writer.py unfence-finland` + `docker compose -f docker-compose.finland.yml up -d app bot`) and switch DNS back to `65.109.214.203`.

---

## 5. Phase 6 — Nightly Production Cutover (5–10 Min Window) & Rollback

1. Wait for nightly market close (`active_offer_count = 0` on both old Finland servers).
2. Fence writes on old `Web-Finland` (`65.109.220.59`) and stop `bot` polling + `sync_worker` on old `Bot-Finland` (`65.109.216.187`).
3. Take final `pg_dump` from both old Finland servers, restore `Web-Finland` into `65.109.214.203`, and run `scripts/merge_finland_databases.py` (enforces `0` active offers and 23-table business hash parity).
4. Sync final `uploads/` delta and start `docker-compose.finland.yml` + Market compose files with production `.env` on `65.109.214.203`.
5. Update DNS to `65.109.214.203` and verify WebApp + Bot healthchecks.
6. **Instant Rollback Window**: Power off `65.109.216.187` and `65.109.220.59` (do **not** delete for **3–5 days**) so rollback is a single power-on + DNS revert if needed.
