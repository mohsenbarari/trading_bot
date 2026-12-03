# Infrastructure

- 2026-12-03 | Active two-site production topology:
  1. **Finland Primary (`65.109.214.203`, 16 vCPU / 32 GB RAM / 301 GB NVMe)**: hosts unified `docker-compose.finland.yml` (`app`, `bot`, `db`, `redis`, `tileserver` with `CO_LOCATED_FINLAND_MODE=true`), 7-container `market-private-pipeline-primary`, `coin-rate-estimator-dashboard.service` (`:30486`), `shieldtrade`, `groups-bot`, and `golden_bot`. Repo checkout at `/srv/trading-bot/app` (bind-mounted at `~/trading-bot/trading_bot`). Old Finland servers `65.109.216.187` and `65.109.220.59` are retired.
  2. **Iran Standby (`95.38.164.29`, 4 vCPU / 12 GB RAM / 85 GB NVMe)**: hosts `docker-compose.iran.yml` (`app`, `db`, `redis`; `BOT_TOKEN=""`, `WEB_WRITE_FENCED=true`, `BACKGROUND_JOBS_ENABLED=false`) at `/srv/trading-bot/app`.
  3. **Air-Gapped Data Transport**: zero direct Finland↔Iran traffic; `trading-bot-iran-standby-pack.timer` on `214.203` pushes `AES-256-GCM` snapshots every 10m to Arvan S3 (`https://s3.ir-thr-at1.arvanstorage.ir`, bucket `production-sync-coin`, prefix `lean-standby-v1/`), and `trading-bot-iran-standby-pull.timer` on `95.38.164.29` restores atomically when fenced.

- 2026-11-01 | Native volume root `/srv/trading-bot/production-data` contains the
  staging-data bind; df/du differences are not deleted-open proof
  (0/6623FDs). Old relocation3.15GB holds protected Codex sessions.

- 2026-11-02 | Web `/tmp` already back at original4058132480B, used0.
  Actual bounded check retained tmpfsidentity/fsid/1777/flags/owner; no remount,
  file deletion, disk resize or billing. Prior temporary4GiB image-work limit
  is no longer active.

- 2026-10-30 | Cleanup freed~8.8GiB tools/backups/caches,206729216B APT indexes
 underlock and1753612288B four restore copies. Six originals,last8 tested App
 backups,active/rollback tools,exports,worktrees,IDE history and Market data
 remain protected. Refresh APT/capacity before use.

- 2026-10-25 | Security maintenance: Native engine/kernel/Brotli completed,
 15 containers; bind Brotli evidence to current boot/PID/unit. Web OP08 has
 Docker29.9.2/containerd2.4.2/runc1.5.2/kernel38,27 containers/16 running/six
 stores, QA10 parked/F79 preserved. PRIMARY restore/parity/cleanup/cold compare
 passed. Final ciphertext authenticated/fsynced/reread; kernel38/new boot/four
 backup metadata entries unchanged. No Final App provisioning/migration authority.

- 2026-10-25 | Native dashboard TLS verified independently from Web on existing
  coin.362514.ir/30486; backend is loopback30487. No Writer/DNS/auth-code change.

- 2026-09-03 | Provisioning/maintenance use version-controlled idempotent Ansible
 and verified inventory. No automatic Writer/DNS or server work before the
 explicitly approved refactor execution phase.

- 2026-09-02 | Full Matrix uses final Finland, existing Iran and Object Storage,
 no separate VM. Acceptance stacks/DB/Redis/control/DNS/storage-IAM stay isolated;
 real host faults run preproduction or in an approved maintenance window.
- 2026-09-02 | DNS mutation authority stays on Finland: one root-mounted least-privilege
  Arvan token can change only the registered product A record; Iran verifies only.
  Provider-panel fallback remains human, reconciled and fully verified/audited.
- 2026-09-01 | Arvan API is approved only for explicitly human-triggered DNS and
  required storage operations. Validate and least-privilege the existing local
  credentials, then move them from quarantine to a secure mount without exposure.
