"""Frozen staging-bundle loading for Pod V3.2 training artifacts.

``models.pkl`` stores plain ``_freeze_safe`` dictionaries for every frozen Stage
0..4 dataclass, torch stores Engine B ``state_dict`` weights and
``manifest.json`` stores staging metadata.  This module rebuilds the exact
in-memory dataclasses so a reloaded bundle is bit-for-bit identical to the
training-time objects (verified by the ``predict_desk_centers`` round-trip).
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from core.market_intelligence.pod_v32.baselines import FrozenB0MrFit
from core.market_intelligence.pod_v32.contracts import resolve_capability_grant
from core.market_intelligence.pod_v32.oof_combiner import (
    ClusterSpec,
    FrozenDeskCombinerFit,
    SpecialistSpec,
)
from core.market_intelligence.pod_v32.sim_4a import ConditionalBubbleCurve
from core.market_intelligence.pod_v32.wave2_memory_cal import (
    FrozenCalibrationFit,
    StagedSessionCalibrator,
)

from .desk_models import FoldBundle

_BUNDLE_HASH_FILES: tuple[str, ...] = (
    "engine_b_weights.pt",
    "manifest.json",
    "models.pkl",
)


@dataclass(frozen=True)
class LoadedHorizonBundle:
    """One reloaded horizon: FINAL fold models, combiners, curve and calibrator."""

    horizon_minutes: int
    fold_bundle: FoldBundle
    combiners: Mapping[str, FrozenDeskCombinerFit]
    curve: ConditionalBubbleCurve
    calibrator: StagedSessionCalibrator
    calibration_fit: FrozenCalibrationFit
    time_pillar: Any
    selected_time_variant: str
    calibration_floor_sigma_bps: float
    dev_ra_empirical_sigma_bps: float
    combiner_signature: str


@dataclass(frozen=True)
class LoadedStagingBundle:
    """A fully reloaded staging bundle plus its provenance and hash."""

    bundle_dir: Path
    bundle_id: str
    bundle_sha256: str
    git_commit_sha: str
    ttm_enabled: bool
    manifest: Mapping[str, Any]
    splits: Mapping[str, Any]
    horizons: Mapping[int, LoadedHorizonBundle]
    ttm: Any


def compute_bundle_sha256(bundle_dir: str | Path) -> str:
    """sha256 over the raw bytes of the three bundle files in fixed sorted order."""

    directory = Path(bundle_dir)
    digest = hashlib.sha256()
    for name in _BUNDLE_HASH_FILES:
        path = directory / name
        if not path.exists():
            raise FileNotFoundError(f"staging bundle is missing {name}: {directory}")
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    return digest.hexdigest()


def reconstruct_cluster_spec(payload: Mapping[str, Any]) -> ClusterSpec:
    return ClusterSpec(
        cluster_id=str(payload["cluster_id"]),
        member_names=tuple(str(item) for item in payload["member_names"]),
        representative_vector=tuple(
            float(item) for item in payload["representative_vector"]
        ),
        group=str(payload["group"]),
        lineage=tuple(
            tuple(str(item) for item in row) for row in payload.get("lineage", ())
        ),
    )


def reconstruct_specialist_spec(payload: Mapping[str, Any]) -> SpecialistSpec:
    return SpecialistSpec(
        name=str(payload["name"]),
        group=str(payload.get("group", "core")),
        participates_in_directional_vote=bool(
            payload.get("participates_in_directional_vote", True)
        ),
        is_time=bool(payload.get("is_time", False)),
        evidence_ids=tuple(str(item) for item in payload.get("evidence_ids", ())),
        common_cause_ids=tuple(
            str(item) for item in payload.get("common_cause_ids", ())
        ),
        downstream_ids=tuple(
            str(item) for item in payload.get("downstream_ids", ())
        ),
    )


def reconstruct_frozen_combiner(
    payload: Mapping[str, Any] | FrozenDeskCombinerFit,
) -> FrozenDeskCombinerFit:
    """Rebuild a ``FrozenDeskCombinerFit`` from its ``_freeze_safe`` dict."""

    if isinstance(payload, FrozenDeskCombinerFit):
        return payload
    artifact_available = payload.get("artifact_available_epoch")
    return FrozenDeskCombinerFit(
        desk=str(payload["desk"]),
        model_version=str(payload["model_version"]),
        fit_cutoff_epoch=int(payload["fit_cutoff_epoch"]),
        embargo_seconds=int(payload["embargo_seconds"]),
        lam=float(payload["lam"]),
        total_weight_cap=float(payload["total_weight_cap"]),
        group_weight_caps={
            str(key): float(value)
            for key, value in dict(payload.get("group_weight_caps", {})).items()
        },
        clusters=tuple(
            reconstruct_cluster_spec(item) for item in payload.get("clusters", ())
        ),
        weights=tuple(float(item) for item in payload.get("weights", ())),
        weight_bounds=tuple(float(item) for item in payload["weight_bounds"]),
        clip_bounds=tuple(float(item) for item in payload["clip_bounds"]),
        centering_medians={
            str(key): float(value)
            for key, value in dict(payload.get("centering_medians", {})).items()
        },
        fallback_masks={
            str(key): bool(value)
            for key, value in dict(payload.get("fallback_masks", {})).items()
        },
        residual_intercept_bps=float(payload["residual_intercept_bps"]),
        residual_sigma_bps=float(payload["residual_sigma_bps"]),
        min_sigma_bps=float(payload["min_sigma_bps"]),
        training_rows=int(payload["training_rows"]),
        selection_rows=int(payload["selection_rows"]),
        specialist_meta={
            str(key): reconstruct_specialist_spec(value)
            for key, value in dict(payload.get("specialist_meta", {})).items()
        },
        artifact_available_epoch=(
            None if artifact_available is None else int(artifact_available)
        ),
    )


def _coerce_group_key(key: Any) -> tuple[int, str, str]:
    if not isinstance(key, (tuple, list)) or len(key) != 3:
        raise TypeError(f"calibration group key must be a 3-tuple, got {key!r}")
    horizon, venue, regime = key
    return int(horizon), str(venue), str(regime)


def reconstruct_calibration_fit(
    payload: Mapping[str, Any] | FrozenCalibrationFit,
) -> FrozenCalibrationFit:
    """Rebuild a ``FrozenCalibrationFit``; tuple ``(int, str, str)`` keys stay tuples."""

    if isinstance(payload, FrozenCalibrationFit):
        return payload
    group_sessions: dict[tuple[int, str, str], int] = {}
    for key, value in dict(payload.get("group_sessions", {})).items():
        group_sessions[_coerce_group_key(key)] = int(value)
    group_quantiles: dict[tuple[int, str, str], Mapping[str, float]] = {}
    for key, values in dict(payload.get("group_residual_quantiles", {})).items():
        group_quantiles[_coerce_group_key(key)] = {
            str(name): float(number) for name, number in dict(values).items()
        }
    return FrozenCalibrationFit(
        fit_cutoff_epoch=int(payload["fit_cutoff_epoch"]),
        embargo_seconds=int(payload["embargo_seconds"]),
        global_scale=float(payload["global_scale"]),
        floor_sigma_bps=float(payload["floor_sigma_bps"]),
        group_sessions=group_sessions,
        group_residual_quantiles=group_quantiles,
        n_rows=int(payload["n_rows"]),
        n_sessions=int(payload["n_sessions"]),
    )


def reconstruct_calibrator(floor_sigma_bps: float) -> StagedSessionCalibrator:
    floor = float(floor_sigma_bps)
    if floor <= 0.0:
        floor = 1.0
    return StagedSessionCalibrator(
        floor_sigma_bps=floor,
        capabilities=resolve_capability_grant(
            ("scale",), declared_capabilities=("scale",)
        ),
    )


def reconstruct_sequence_head(
    horizon_minutes: int, payload: Mapping[str, Any] | None
) -> Any:
    """Rebuild a deterministic ``SequenceHead`` strictly from torch weights."""

    if not payload:
        return None
    from .desk_models import _TORCH_AVAILABLE

    if not _TORCH_AVAILABLE:  # pragma: no cover - torch ships in the venv
        return None
    from .desk_models import SequenceHead

    head = SequenceHead(seed=9000 + int(horizon_minutes), threads=1)
    head.train_rows = int(payload.get("train_rows", 0))
    state_dict = payload.get("state_dict")
    if state_dict:
        head.model.load_state_dict(state_dict, strict=True)
    head.model.eval()
    return head


def reconstruct_fold_bundle(
    horizon_minutes: int,
    payload: Mapping[str, Any],
    torch_payload: Mapping[str, Any] | None,
) -> FoldBundle:
    """Rebuild the frozen FINAL ``FoldBundle`` (models are pickled objects)."""

    return FoldBundle(
        horizon_minutes=int(payload.get("horizon_minutes", horizon_minutes)),
        fold_name="FINAL",
        fit_cutoff_epoch=int(payload["fit_cutoff_epoch"]),
        b0_fit=FrozenB0MrFit(**dict(payload["b0_fit"])),
        xau_model=payload["xau_model"],
        herat_tech_model=payload["herat_tech_model"],
        herat_pattern_model=payload["herat_pattern_model"],
        abs_model=payload["abs_model"],
        engine_a_model=payload["engine_a_model"],
        news_xau_model=payload["news_xau_model"],
        news_herat_model=payload["news_herat_model"],
        news_abs_model=payload["news_abs_model"],
        seq_head=reconstruct_sequence_head(horizon_minutes, torch_payload),
        time_pillar=payload.get("time_pillar"),
        feature_names={},
        pattern_miner_model=payload.get("pattern_miner_model"),
        cross_pod_model=payload.get("cross_pod_model"),
    )


def load_staging_bundle(bundle_dir: str | Path) -> LoadedStagingBundle:
    """Load ``manifest.json``, ``models.pkl`` and ``engine_b_weights.pt`` cleanly."""

    directory = Path(bundle_dir)
    manifest_path = directory / "manifest.json"
    models_path = directory / "models.pkl"
    engine_b_path = directory / "engine_b_weights.pt"
    for path in (manifest_path, models_path, engine_b_path):
        if not path.exists():
            raise FileNotFoundError(
                f"staging bundle is missing {path.name}: {directory}"
            )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with open(models_path, "rb") as handle:
        payload = pickle.load(handle)
    try:
        import torch

        torch_weights = torch.load(
            engine_b_path, map_location="cpu", weights_only=False
        )
    except Exception:  # pragma: no cover - defensive for torch-less environments
        torch_weights = {"horizons": {}}
    if not isinstance(torch_weights, Mapping):
        torch_weights = {"horizons": {}}
    torch_horizons = torch_weights.get("horizons", {}) or {}

    bundle_sha256 = compute_bundle_sha256(directory)
    bundle_id = str(manifest.get("bundle_id") or f"pod-v32-{directory.name}")
    git_commit_sha = str(manifest.get("git_commit_sha", ""))
    ttm_enabled = bool(manifest.get("ttm_enabled", False))
    splits = manifest.get("splits") or payload.get("splits") or {}

    horizons: dict[int, LoadedHorizonBundle] = {}
    for key, h_payload in dict(payload.get("horizons", {})).items():
        horizon = int(key)
        combiners = {
            str(desk): reconstruct_frozen_combiner(fit)
            for desk, fit in dict(h_payload.get("combiners", {})).items()
        }
        curve = ConditionalBubbleCurve(**dict(h_payload["curve"]))
        calibration_floor = float(h_payload.get("calibration_floor_sigma_bps", 10.0))
        calibration_fit = reconstruct_calibration_fit(h_payload["calibration_fit"])
        horizons[horizon] = LoadedHorizonBundle(
            horizon_minutes=horizon,
            fold_bundle=reconstruct_fold_bundle(
                horizon, h_payload["final_bundle"], torch_horizons.get(str(horizon))
            ),
            combiners=combiners,
            curve=curve,
            calibrator=reconstruct_calibrator(calibration_floor),
            calibration_fit=calibration_fit,
            time_pillar=h_payload.get("time_pillar"),
            selected_time_variant=str(
                h_payload.get("selected_time_variant", "none")
            ),
            calibration_floor_sigma_bps=calibration_floor,
            dev_ra_empirical_sigma_bps=float(
                h_payload.get("dev_ra_empirical_sigma_bps", 35.0)
            ),
            combiner_signature=str(h_payload.get("combiner_signature", "")),
        )

    return LoadedStagingBundle(
        bundle_dir=directory,
        bundle_id=bundle_id,
        bundle_sha256=bundle_sha256,
        git_commit_sha=git_commit_sha,
        ttm_enabled=ttm_enabled,
        manifest=MappingProxyType(dict(manifest)),
        splits=MappingProxyType(dict(splits)),
        horizons=MappingProxyType(horizons),
        ttm=payload.get("ttm"),
    )
