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

## 4. Phase 5 — Iran Standby via Arvan Object Storage (Zero Direct Finland↔Iran Traffic)

> **Hard Network Isolation Rule:** Finland Primary (`65.109.214.203`) and Iran Standby (`95.38.164.29`) **MUST NEVER** establish direct SSH, HTTP, rsync, or database connections with each other. Every snapshot, database dump, upload bundle, and code release archive moves exclusively through the intermediate ArvanCloud S3-compatible Object Storage bucket (`https://s3.ir-thr-at1.arvanstorage.ir`, bucket `production-sync-coin`) wrapped in authenticated `AES-256-GCM` encryption.

### One-Time Key & S3 Credentials Setup (`0600` root-only on each host)
- `/srv/trading-bot/secrets/iran_standby.key` (`0600` 256-bit `AES-256-GCM` key)
- `/srv/trading-bot/secrets/arvan_s3.env` (`0600` `ARVAN_S3_ENDPOINT`, `ARVAN_S3_REGION`, `ARVAN_S3_BUCKET`, `ARVAN_S3_ACCESS_KEY`, `ARVAN_S3_SECRET_KEY`)

### Periodic Finland -> Arvan S3 Snapshot Staging (Every 10 Minutes on `65.109.214.203`)
`trading-bot-iran-standby-pack.timer` executes `/usr/local/sbin/pack_iran_standby_snapshot.sh`:
```bash
docker exec trading_bot_db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$TMP_DIR/database.dump"
python3 /srv/trading-bot/app/scripts/iran_standby_snapshot.py pack \
  --db-dump "$TMP_DIR/database.dump" \
  --uploads-dir "$TMP_DIR/uploads" \
  --key-file /srv/trading-bot/secrets/iran_standby.key \
  --output-dir /srv/trading-bot/backups/iran-standby-outbox \
  --keep-last 3
python3 /srv/trading-bot/app/scripts/iran_standby_snapshot.py push-s3 \
  --s3-env-file /srv/trading-bot/secrets/arvan_s3.env \
  --manifest /srv/trading-bot/backups/iran-standby-outbox/latest.manifest.json \
  --prefix lean-standby-v1 \
  --keep-last 3
```

### Release / Code Archive Staging via Arvan S3
```bash
# On Finland Primary:
git -C /srv/trading-bot/app archive --format=tar.gz -o /tmp/release.tar.gz HEAD
python3 /srv/trading-bot/app/scripts/iran_standby_snapshot.py push-release-s3 \
  --s3-env-file /srv/trading-bot/secrets/arvan_s3.env \
  --archive-file /tmp/release.tar.gz \
  --release-id "$(git -C /srv/trading-bot/app rev-parse --short=12 HEAD)" \
  --key-file /srv/trading-bot/secrets/iran_standby.key \
  --prefix lean-standby-v1
rm -f /tmp/release.tar.gz

# On Iran Standby (from operator console — zero Finland traffic):
python3 /srv/trading-bot/app/scripts/iran_standby_snapshot.py pull-release-s3 \
  --s3-env-file /srv/trading-bot/secrets/arvan_s3.env \
  --key-file /srv/trading-bot/secrets/iran_standby.key \
  --output-archive-file /tmp/release.tar.gz \
  --prefix lean-standby-v1
```

### Periodic Arvan S3 -> Iran Standby Pull & Restore (`95.38.164.29`)
`trading-bot-iran-standby-pull.timer` executes `scripts/sync_iran_standby_from_s3.sh` every 5–10 minutes:
- Verifies `WEB_WRITE_FENCED=true` in `/srv/trading-bot/app/.env` (**fail-closed**: immediately aborts if Iran is currently active as the emergency writer!).
- Downloads & verifies `lean-standby-v1/snapshots/latest.manifest.json` + `<snapshot_id>.bundle.enc` from Arvan S3 (`SHA-256` + `AES-256-GCM` AAD tag), restores into local `trading_bot_db`, aligns `trade_number_seq` to odd parity, and updates `/srv/trading-bot/uploads`.

### Emergency Outage Cutover (V1 Single-Writer)
1. **Fence Finland Primary** (if reachable):
   ```bash
   python3 /srv/trading-bot/app/scripts/switch_emergency_writer.py --env-file /srv/trading-bot/app/.env fence-finland
   docker compose -f /srv/trading-bot/app/docker-compose.finland.yml up -d app bot
   ```
2. **Ensure latest S3 snapshot is applied & activate Iran WebApp** (on Iran Standby):
   ```bash
   /srv/trading-bot/app/scripts/sync_iran_standby_from_s3.sh
   python3 /srv/trading-bot/app/scripts/switch_emergency_writer.py --env-file /srv/trading-bot/app/.env activate-iran
   docker compose -f /srv/trading-bot/app/docker-compose.iran.yml up -d app
   ```
3. Switch WebApp DNS A-record (`coin.gold-trade.ir`) in Arvan panel to Iran Standby (`95.38.164.29`).

### Post-Outage Failback to Finland Primary (Strictly via Arvan S3 `lean-failback-v1`)
1. Fence Iran (`switch_emergency_writer.py --env-file /srv/trading-bot/app/.env fence-iran` + `docker compose -f docker-compose.iran.yml up -d app`).
2. On Iran Standby, `pack` + `push-s3 --prefix lean-failback-v1` to Arvan S3.
3. On Finland Primary, `pull-s3 --prefix lean-failback-v1 --force` from Arvan S3, `pg_restore` into `trading_bot_db`, run `migration` (`trade_number_seq` automatically realigns to even parity above global `MAX(trade_number)`), unfence Finland (`unfence-finland`), and switch DNS back to `65.109.214.203`.

---

## 5. Phase 6 — Nightly Production Cutover (5–10 Min Window) & Rollback

1. Wait for nightly market close (`active_offer_count = 0` on both old Finland servers).
2. Fence writes on old `Web-Finland` (`65.109.220.59`) and stop `bot` polling + `sync_worker` on old `Bot-Finland` (`65.109.216.187`).
3. Take final `pg_dump` from both old Finland servers, restore `Web-Finland` into `65.109.214.203`, and run `scripts/merge_finland_databases.py` (enforces `0` active offers and 23-table business hash parity).
4. Sync final `uploads/` delta and start `docker-compose.finland.yml` + Market compose files with production `.env` on `65.109.214.203`.
5. Update DNS to `65.109.214.203` and verify WebApp + Bot healthchecks.
6. **Instant Rollback Window**: Power off `65.109.216.187` and `65.109.220.59` (do **not** delete for **3–5 days**) so rollback is a single power-on + DNS revert if needed.

---

## 6. Storefront Wildcard Domain (`*.talahub.net`) SSL & DNS Failover

Phase 6 Stage A adds the standalone customer storefront (broker subdomains) as an
additional public surface. All artifacts below are repository tooling; apply them
only through the normal authorized release path.

### Continuous Tenant Data Replication
- `broker_*` PostgreSQL tables and `uploads/broker_storefront/*` ride the existing
  Arvan Object Storage snapshot pipeline (`iran_standby_snapshot.py` pack/push-s3
  every 10 minutes, `sync_iran_standby_from_s3.sh` pull/restore). No extra
  Finland -> Iran connection is introduced.
- `storefront_dist/` is versioned with the release: `deploy.sh` builds it
  (`build_storefront_frontend`), fingerprints it into the release image
  signature, copies it into both images (`/app/storefront_dist/`), and rsyncs it
  to Iran.

### Wildcard Certificate Issuance (DNS-01 via ArvanCloud)
1. Create `/srv/trading-bot/secrets/arvan_dns.env` (`0600`, root-only) with
   `ARVAN_DNS_API_KEY`, `ARVAN_DNS_DOMAIN=talahub.net` and the default
   `ARVAN_DNS_API_BASE` (optionally pinned explicitly).
2. Issue/renew on each site with the repository hook wrappers:
   ```bash
   certbot certonly --non-interactive --agree-tos --manual \
     --preferred-challenges dns \
     --manual-auth-hook /srv/trading-bot/app/scripts/certbot_arvan_auth_hook.sh \
     --manual-cleanup-hook /srv/trading-bot/app/scripts/certbot_arvan_cleanup_hook.sh \
     -d talahub.net -d '*.talahub.net'
   ```
   The hooks create/delete `_acme-challenge` TXT records with `cloud: false`
   (DNS-Only) and track every `record_id` in `/run/certbot-arvan/state.json`
   (`0700` dir / `0600` file, flock-protected) so simultaneous apex + wildcard
   challenges never delete each other.

### Iran Standby Storefront Vhost
Render the Iran template (TLS terminated locally on 443):
```bash
python3 /srv/trading-bot/app/scripts/render_storefront_nginx.py --mode iran \
  --domain talahub.net \
  --root /srv/trading-bot/app/storefront_dist \
  --ssl-dir /etc/letsencrypt/live/talahub.net \
  --upstream trading_bot_api \
  --output /etc/nginx/sites-available/storefront-iran.conf
```
Finland Primary uses `--mode finland` with the same inputs; the rendered vhost
listens on `127.0.0.1:8443 ssl proxy_protocol` behind the public SNI mux. Print
the matching `stream` map with `--print-sni-snippet` (apex plus one-label
wildcard -> `127.0.0.1:8443`).

### DNS Failover During Outage Cutover
Keep both `@` and `*` A records DNS-Only (`cloud: false`) and flip them to the
active site during cutover:
```bash
python3 /srv/trading-bot/app/scripts/arvan_dns.py ensure-a \
  --ip <ACTIVE_SITE_IP> --names @,* --ttl 120
```
`ensure-a` is idempotent (reports `unchanged` when IP, TTL and `cloud: false`
already match), updates/deduplicates stale records in place, and supports
`--dry-run` to preview swaps. Run it from the site that becomes active; no live
DNS change happens until the operator executes it explicitly.
