"""V4.1.0 Multi-Desk Market Intelligence package (isolated from live V3.5).

Frozen-core architecture:
- ``contracts``: version constants, paths, sanity bounds, and re-entrant brain lock
- ``clock_calendar``: single source of truth for Jalali/Tehran/NY/London hours & warmup
- ``db_store``: standardized 4-table desk DB schema + master DB + in-place settlement
- ``bubble_parity``: 4-mode deterministic parity & bubble engine
- ``data_feeds``: read-only Postgres archive cache & 1m OHLCV builder (incl. REVERSE & DAT)
- ``xau_external_feeds``: Twelve Data client and incremental Yahoo intermarket store
- ``offer_engine``: chronological Abshodeh/Herat offer engine, HeratTypoScrubber, 6D scorer
- ``desk_heads``: IC-gated CONVEX_NONNEG and additive STRUCTURAL_BLEND + AdaptiveConformalBand
- ``desk_news``: Desk 5 (NEWS_EVENTS) pods, hygiene filter, anti-desensitization, estimator bridge
- ``v4_live_runner`` / ``v4_trainer`` / ``anti_bug_locks`` / ``v4_quad_chart``
- ``_deferred/``: quarantined non-core modules (``chart_analog``, ``telegram_publisher``)
"""

from .contracts import (
    DESK_DB_FILENAMES,
    DESK_KEYS,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    PARITY_FACTOR,
    SCHEMA_VERSION,
    V4_DATA_DIR,
)

__all__ = [
    "DESK_DB_FILENAMES",
    "DESK_KEYS",
    "ENGINE_VERSION",
    "HORIZONS_MINUTES",
    "PARITY_FACTOR",
    "SCHEMA_VERSION",
    "V4_DATA_DIR",
]
