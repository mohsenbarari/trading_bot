# Memory Manifest

Loading map for local project memory. Load only the files listed for the current task plus explicitly requested optional modules.

## MemoryCustodian Protocol
- protocol_version: 0.5
- initialized_with: memory-custodian 0.9.1
- last_migrated_with: memory-custodian 0.9.1

## Always load
- brief.md

## Load by task

### Planning / architecture / refactoring
Load:
- decisions.md
- constraints.md
- do-not-use.md
- rules/adversarial-engineering.md

### Implementation / execution / debugging
Load:
- decisions.md
- constraints.md
- do-not-use.md
- rules/adversarial-engineering.md
Load if present:
- preferences.md

### User-facing artifact / output
Load:
- do-not-use.md
Load if present:
- rules/output.md
- preferences.md

### Preferences
Load if present:
- preferences.md

### Change history / recap
Load:
- decisions.md
Load if present:
- changelog.md

### Memory maintenance
Load:
- inbox.md
- do-not-use.md
Load if present:
- changelog.md

## Optional module index
Discover optional memory without loading it. Entries here are not default loads.

### Enabled rules
- `rules/adversarial-engineering.md` — mandatory standalone zero-loss planning, pre-flight counterexample probing, schema-first checks, post-edit break-testing, and V3.2 technical invariants.

### Enabled profiles
- None enabled.

### Enabled areas
- `areas/security.md` — load for security audits, dependency vulnerability remediation,
  static/upload containment, runtime trust stores, or security release verification.
- `areas/security-release.md` — load for image vulnerability evidence assessment,
  frozen Market business-source selection, or security release provenance.
- `areas/security-runtime-guards.md` — load for security runtime probes,
  container/cgroup closure, fixture identity, or verification guard failures.
- `areas/security-proof-inputs.md` — load for scanner cost/finality, whole-ELF
  source joins, proof-data bounds, or installed-wheel provenance.
- `areas/security-io-custody.md` — also load for security helper/API adaptations,
  reader/writer/pipe guards, constructor prefixes, FD aliases, or close finality.
- `areas/security-operation-recovery.md` — also load for operation invocation,
  worker/caller deadlines, client timeout, or failed-attempt reconciliation.
- `areas/two-server-refactor.md` — load for the two-server master plan, Finland
  consolidation/runtime/data merge, human Writer handover, or its cutover gates.
- `areas/documentation-execution.md` — load for developer onboarding,
  documentation governance, plan packaging, or Cursor execution handoff.
- `areas/documentation-quality.md` — load for product-behavior documentation,
  documentation tests/evidence, traceability, or documentation quality gates.
- `areas/documentation.md` — load for documentation information architecture,
  source-of-truth ownership, repository document cleanup, or agent handoff design.
- `areas/deployment-cutover.md` — load for migration from legacy release paths,
  deployment-authority cutover, initial target activation, or legacy cleanup.
- `areas/deployment-validation.md` — load for two-site release matrices,
  deploy fault injection, acceptance thresholds, drills, or validation evidence.
- `areas/release-ci.md` — load for GitHub Actions, release creation/signing,
  Operations Dashboard controls, deploy telemetry, or CI/CD fallback work.
- `areas/deployment.md` — load for release classification, CI/evidence,
  immutable artifacts, activation/rollback, migration, backup, or deploy orchestration work.
- `areas/infrastructure.md` — load for Finland/Iran server inventory,
  provisioning, host identity, SSH access, failover topology, or cutover work.
- `areas/frontend-uiux.md` — load for Vue/PWA UI/UX refactoring, Design System V2, Figma/Sites evidence, or shared UI changes that can affect protected surfaces.
- `areas/coin-market-intelligence.md`: load for estimator, Market Store,
  coin-group parsing/trade linking, and public market ingestion work.
- `areas/coin-market-display.md` — also load for melted-reference selection,
  the estimator dashboard, displayed source prices, or input attribution.
- `areas/coin-market-persistence.md` — also load for permanent market archives,
  cross-server input transfer, or exact estimator-input replay.
- `areas/coin-market-two-site.md` — load for two-site Market roles, canonical Product
  events, reconnect parity, Shadow placement, or the Market acceptance matrix.
- `areas/coin-market-retention.md` — load for Market retention, cleanup, storage
  namespaces, capacity pressure, backpressure, or projection lifetime.
- `areas/offer-price-control.md` — load for estimator-range offer rejection,
  price-control tolerances, or offer-price guard rollout work.
- `areas/telegram-delivery.md` — load for Queue-v1, Telegram execution ownership, bot/API delivery boundaries, OTP delivery, or Telegram runtime cutover work.

## Optional rules
`rules/` files load only when listed above and the task clearly matches.

## Optional profiles
`profiles/` files load only when listed above and the workflow clearly matches.

## Area-specific memory
`areas/` files load only when listed above and the touched files or task scope match.

## Explicit only
- archive/

## Context budget
- brief.md: 500 tokens max
- decisions.md: 800 tokens max
- constraints.md: 400 tokens max
- do-not-use.md: 400 tokens max
- preferences.md: 300 tokens max, if present
- rules/*.md: 400 tokens max per file, if present
- profiles/*.md: 500 tokens max per file, if present
- areas/*.md: 600 tokens max per file, if present
- changelog.md: 800 tokens max, if present
- inbox.md: memory maintenance only
- archive/: explicit only
