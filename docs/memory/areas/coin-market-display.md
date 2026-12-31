# Estimator display

- 2026-12-31 | Estimator Phase 4: fixed live 100× `MELTED_GOLD` scale bug (`online_calibration.sqlite3` `12,043 -> 0` rows `<5M`, `504.7 -> 241.1 MB`, live `MAIN_ONLINE CASH` restored), added tight 5m multi-offer trade outlier guard (`Dec 28 09:32:12Z: 240,650 -> 248,700` vs real `248,800`), eliminated `project_outbox` circular import, and fixed both pre-existing test failures (`release-5d1e45f8` / `release-15ab0145`, rollbacks `rollback-20261231-phase4`).
- 2026-12-31 | Estimator Phase 3: `_COIN_BASE_TOLERANCE` and `_tolerance()` causally recalibrated on TRAIN (`Dec 21–26`), verified on sealed OOS (`Dec 27–31`): `AvgW 147.3 -> 100.8 bps (-31.6%)`, `Cov 98.56%`, `MAE` unchanged (`9.74 bps`), `0` new guard false-rejects. `ONE_GRAM=0.0350` and `QUARTER_BAHAR` caution preserved; `market-role-estimator` rebuilt & deployed (`rollback-20261231-phase3`).
- 2026-12-31 | Estimator Phase 2: `coin-intelligence-production-snapshot-relay.service` now reads the Primary 9-feed `/srv/trading-bot/market-data/market-store/market-store.sqlite` strictly via `ReadOnlyPaths` (never `ReadWritePaths` on UID `10001` files) on a 10s cadence (`:02,:12,:22,:32,:42,:52`), unifying `trading_bot_app`, `trading_bot_bot`, Storefront, `ShieldTrade`, and the Estimator Dashboard while keeping the 21-item `DAY_AFTER_TOMORROW` contract and `coin-private-shadow-legacy-estimator-bridge.timer`.
- 2026-12-31 | Estimator Phase 1: live same-settlement closed `PRIVATE_GOLD_PAPER_MINUTE` bars (`PRIVATE_PAPER_TOMORROW`, `PRIVATE_PAPER_TODAY`) now carry authoritative non-fallback confidence (`HIGH`/`MEDIUM`) and close promptly/idempotently (`+1s`, `fact_revision=1`). Cross-settlement bridges, `*_AFTER_CLOSE_HOLD`, raw paper offers, and public paper remain strictly `LOW_PAPER_FALLBACK`.
- 2026-11-23 | Native dashboard falls back to `MAIN_ONLINE` for stale or `SAFE_NO_DATA` Primary snapshots. Incident ledger: Imam tomorrow 244.35m at 10:00:04Z, upper 245.8m. Read-only replay was within 0.10m; ~5.65d-old group anchor had 12% weight, structural model 88%. Audit outage bias and interval coverage separately by settlement/anchor age before changing fallback.
- Snapshot receiver imports the engine version and rejects unsupported models.
  Deploy the compatible reader first; v9 explicitly also accepts unchanged-wire
  v8 for producer rollback. Accept activation only after actual Web ACK/freshness.
  Then explicitly select the fully staged prediction epoch for the parser;
  receiving snapshots alone never changes its authority. Verify that selected
  epoch's fresh anchors and an actual unnamed cash offer through the pipeline.
- Recently resolved historical group facts need a bounded export share by their
  new availability time, using the existing source/availability index. Source
  event time stays historical; cyclic history discovery alone delays corrected
  review tags. Reconcile via the normal dirty-group queue. Conditional/late and
  genuinely ambiguous older facts must keep their actual exclusion reason.

- Engine v9: a fresh private normal-paper minute outranks unconfirmed physical
  offers; preserve fresh verified physical trades. Never use unsettled public
  physical quotes as cash authority. Query bounded causal windows, never mix a
  completed minute with its raw constituents, and reserve HIGH for fresh anchors.
- Keep the private normal-paper channel reference separate from the selected
  model underlying. The latter may be a public fallback or a physical offer;
  label its source/form for each settlement. Never present either as a private
  paper rate under a shared channel heading.
- Private references use the same immutable snapshot's
  `PRIVATE_GOLD_PAPER_NORMAL_TODAY/TOMORROW` weighted-minute traces. Missing or
  stale cash stays missing; never substitute tomorrow/public prices. These
  references are display-only; model selection uses the separate engine policy.
