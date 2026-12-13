"""Isolated V3.2 historical ML training, walk-forward OOF and holdout tooling.

Nothing in this package imports ``numpy``/``pandas``/``torch``/``lightgbm`` or
``pod_orchestrator`` inside ``pod_v32/*``; the training package itself may use
the research virtualenv stack.  Every live archive is opened read-only.
"""

from .bundle_io import LoadedHorizonBundle, LoadedStagingBundle, load_staging_bundle
from .dataset_builder import (
    FEATURE_BLOCKS,
    HORIZONS,
    AnchorRow,
    FoldSpec,
    OhlcvGrid,
    SplitPlan,
    TrainingDataset,
    build_chronological_splits,
    build_dataset,
    build_live_anchor_rows,
    candidate_anchor_epochs,
    compute_anchor_label,
    load_macro_archive,
    load_news_archive,
    load_ohlcv_grid,
)
from .offer_features_fast import (
    OfferFeatureTensors,
    build_offer_feature_tensors,
    extract_single_anchor_offer_features,
    load_offers_frame,
    submarket_for,
    verify_engine_parity,
)

__all__ = [
    "FEATURE_BLOCKS",
    "HORIZONS",
    "AnchorRow",
    "FoldSpec",
    "LoadedHorizonBundle",
    "LoadedStagingBundle",
    "OhlcvGrid",
    "SplitPlan",
    "TrainingDataset",
    "build_chronological_splits",
    "build_dataset",
    "build_live_anchor_rows",
    "candidate_anchor_epochs",
    "compute_anchor_label",
    "extract_single_anchor_offer_features",
    "load_macro_archive",
    "load_news_archive",
    "load_ohlcv_grid",
    "load_staging_bundle",
    "OfferFeatureTensors",
    "build_offer_feature_tensors",
    "load_offers_frame",
    "submarket_for",
    "verify_engine_parity",
]
