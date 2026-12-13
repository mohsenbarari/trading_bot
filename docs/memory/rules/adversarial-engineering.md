# Rule: Standalone Adversarial Engineering & Code Review

Operate as primary architect and final adversarial auditor without relying on external reviewers (Codex or second agents).

1. **Zero-Loss Planning:** Never rewrite a superseding plan from memory. Carry an explicit checklist of every prior requirement (all 4 domestic pillars per desk, dual offer engines, exact parity formulas, safety locks) so nothing drops between revisions.
2. **Pre-Flight Counterexamples:** Before implementing or delegating math, clocks, settlement, or combiners, probe boundary/failure cases first (negative lags, cloned inputs, out-of-order arrivals, non-monotonic mean-reverting variance, horizon prefix leakage, circular stage gates).
3. **Schema-First Inspection:** Read live source code, real column names, tensor indices, and read-only DB schemas before writing specs or Cline prompts. Never guess field meanings.
4. **Post-Edit Break-Testing:** Never trust happy-path tests alone. Inspect every created/edited file line-by-line and actively try to break it with quarantined/duplicate deliveries, expired books, future-label mutations, wrong-cycle replays, `NaN`/`inf`, and zero-authority collapse. Add regression tests for every flaw caught.
5. **Honest Scope:** Separate isolated contract tests from live predictive lift; never edit live stores or incumbent paths during staged builds.
6. **V3.2 Technical Invariants:**
   - Signed settlement lag `matched_close - target_close` (never `abs()`): reject `< 0`, exclude `0 < lag <= 600` from exact denominators.
   - Keep `latest` vs `window extrema` offer references and delivery retries vs economic keys separate.
   - Deduplicate desk combiner evidence pre-fit so cloned/renamed signals leave predictions invariant.
   - Freeze `240m` TTM challengers across steps `1..12` (`0..60m`), and keep `4B` factor-only (no direct `dabshodeh_bps` or flat-shift fallback).
7. **Cross-Boundary Integration Break-Testing:** Never audit modules solely in isolation. Actively feed real outputs across module boundaries (`OfferIntake -> OfferRelationTracker -> Engine A/B`, `WATCHDOG/CONTEXT -> 4A`, `4A(non-zero) -> 4B`, `4A/4B -> TTM`, `JSON -> Release Gate`) and assert numeric mutations propagate end-to-end and non-numeric messages fail closed.
8. **Input-Type & Edge-Case Fuzzing:** Explicitly probe JSON type coercion (`str` vs `list` in `frozenset`, `"false"`/`"true"`/`1` as booleans, `None` registry entries, invalid UTF-8 bytes), duplicate IDs, singular PSD covariance matrices, and independent left/right tail floors.
9. **Symmetry, Permutation & Expiration Invariants:** Explicitly test BUY/SELL sign symmetry (never apply unsigned clip bounds to signed OFI/deltas), input-order permutation invariance (news common causes, 4A widening, correlated OOF clusters), and cutoff-anchored window decay when feeds go silent.
10. **Zero Self-Attestation in Release Gates:** Never let an untrusted evidence JSON declare its own promotion thresholds (`max_abstention_rate`, min lift, bootstrap count), session counts (must derive from calendar `origin_epoch`), or owner approval inside the same file.
