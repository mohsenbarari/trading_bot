"""Atomic bundle serialization & stateful online 15s trajectory predictor.

Combines ``HawkesPropagatorKalmanModel`` + ``OnlineGRUTrajectoryModel`` via
``OOFPhysicsNeuralBlend`` into a single zero-V4-dependency production bundle
with ``trained_epoch`` parity checks and ``.prev`` rollback backups.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any, Final

import numpy as np
import torch

from .basis import HORIZON_STEPS
from .models.blend import OOFPhysicsNeuralBlend
from .models.hawkes_propagator import HawkesOnlineState, HawkesPropagatorKalmanModel
from .models.online_gru import OnlineGRUTrajectoryModel
from .models.residual_hgb import ResidualHGBTrajectoryModel
from .offer_stream import FEATURE_NAMES

BUNDLE_SCHEMA_VERSION: Final[str] = "abshodeh_trajectory_bundle_v2"
_LEGACY_SCHEMA_VERSIONS: Final[frozenset[str]] = frozenset({"abshodeh_trajectory_bundle_v1"})
DEFAULT_BUNDLE_DIR: Final[Path] = Path(
    "/srv/trading-bot/market-data/abshodeh-trajectory/models"
)
DEFAULT_BUNDLE_PATH: Final[Path] = DEFAULT_BUNDLE_DIR / "bundle_latest.pt"
DEFAULT_BUNDLE_META_PATH: Final[Path] = DEFAULT_BUNDLE_DIR / "bundle_meta.json"


@dataclass
class TrajectoryBundle:
    """Self-contained production bundle for live 15-second Abshodeh trajectories."""

    hawkes: HawkesPropagatorKalmanModel
    gru: OnlineGRUTrajectoryModel
    blend: OOFPhysicsNeuralBlend
    meta: dict[str, Any]
    residual_hgb: ResidualHGBTrajectoryModel | None = None


def _backup_if_exists(path: Path) -> None:
    if path.exists():
        bak = path.with_name(f"{path.name}.prev")
        shutil.copy2(path, bak)


def save_trajectory_bundle(
    bundle: TrajectoryBundle,
    bundle_path: Path | str = DEFAULT_BUNDLE_PATH,
    meta_path: Path | str = DEFAULT_BUNDLE_META_PATH,
) -> None:
    """Atomically write ``.pt`` weights and ``meta.json`` with ``trained_epoch`` parity."""
    b_path = Path(bundle_path)
    m_path = Path(meta_path)
    b_path.parent.mkdir(parents=True, exist_ok=True)
    m_path.parent.mkdir(parents=True, exist_ok=True)

    meta = dict(bundle.meta)
    trained_ep = int(meta.get("trained_epoch") or time.time())
    meta["trained_epoch"] = trained_ep
    meta["schema_version"] = BUNDLE_SCHEMA_VERSION
    meta["feature_count"] = len(FEATURE_NAMES)

    payload = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "meta": meta,
        "hawkes": bundle.hawkes.export_state_dict(),
        "gru": bundle.gru.export_state_dict(),
        "blend": bundle.blend.export_state_dict(),
        "residual_hgb": bundle.residual_hgb.export_state_dict() if bundle.residual_hgb is not None else None,
    }

    _backup_if_exists(b_path)
    _backup_if_exists(m_path)

    tmp_pt = b_path.with_name(f".{b_path.name}.{os.getpid()}.tmp")
    torch.save(payload, str(tmp_pt))
    os.replace(tmp_pt, b_path)

    tmp_meta = m_path.with_name(f".{m_path.name}.{os.getpid()}.tmp")
    tmp_meta.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_meta, m_path)


def load_trajectory_bundle(
    bundle_path: Path | str = DEFAULT_BUNDLE_PATH,
    meta_path: Path | str | None = None,
) -> TrajectoryBundle:
    """Load and verify schema, feature ordering, and optional ``meta.json`` epoch parity."""
    b_path = Path(bundle_path)
    payload = torch.load(str(b_path), map_location="cpu", weights_only=False)
    schema = str(payload.get("schema_version") or "")
    if schema != BUNDLE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported bundle schema_version: {schema!r}")
    feat_names = tuple(str(x) for x in payload.get("feature_names", ()))
    if feat_names != FEATURE_NAMES:
        raise ValueError(
            f"Bundle feature_names mismatch (got {len(feat_names)}, expected {len(FEATURE_NAMES)})"
        )
    meta = dict(payload.get("meta") or {})
    if "trained_epoch" not in meta:
        raise ValueError("Bundle metadata missing trained_epoch")
    pt_trained_ep = int(meta["trained_epoch"])

    if meta_path is not None:
        m_path = Path(meta_path)
        if m_path.exists():
            meta_json = json.loads(m_path.read_text(encoding="utf-8"))
            json_ep = int(meta_json.get("trained_epoch", -1))
            if json_ep != pt_trained_ep:
                raise ValueError(
                    f"Bundle trained_epoch mismatch: pt={pt_trained_ep} vs meta.json={json_ep}"
                )

    hawkes = HawkesPropagatorKalmanModel.from_state_dict(payload["hawkes"])
    gru = OnlineGRUTrajectoryModel.from_state_dict(payload["gru"])
    blend = OOFPhysicsNeuralBlend.from_state_dict(payload["blend"])
    res_raw = payload.get("residual_hgb")
    res_hgb = ResidualHGBTrajectoryModel.from_state_dict(res_raw) if res_raw is not None else None
    return TrajectoryBundle(hawkes=hawkes, gru=gru, blend=blend, meta=meta, residual_hgb=res_hgb)


class OnlineTrajectoryPredictor:
    """Stateful always-in-RAM predictor executing Hawkes + GRU + Blend in < 1 ms."""

    def __init__(self, bundle: TrajectoryBundle) -> None:
        self.bundle = bundle
        self.hawkes_state: HawkesOnlineState | None = None
        self.gru_h: torch.Tensor | None = None
        self.last_tick_ts: float = -1.0

    def reset_session(self) -> None:
        self.hawkes_state = None
        self.gru_h = None

    def step(self, x_step: np.ndarray, ts: float) -> dict[str, Any]:
        """Advance recurrent/Kalman states by one 15-second tick and emit 60-step curve."""
        ts_f = float(ts)
        if self.last_tick_ts >= 0.0 and (ts_f - self.last_tick_ts) > 1_800.0:
            self.reset_session()
        self.last_tick_ts = ts_f

        x_arr = np.asarray(x_step, dtype=np.float32)
        t0 = time.perf_counter()
        h10, h50, h90, self.hawkes_state = self.bundle.hawkes.step_online(
            x_arr, self.hawkes_state
        )
        if self.bundle.residual_hgb is not None:
            r50 = self.bundle.residual_hgb.step_online_residual(x_arr)
            h10 = h10 + r50
            h50 = h50 + r50
            h90 = h90 + r50
        g10, g50, g90, self.gru_h = self.bundle.gru.step_online(
            x_arr, self.gru_h
        )
        p10, p50, p90 = self.bundle.blend.combine_step(
            [(h10, h50, h90), (g10, g50, g90)],
            calibrate=True,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        p50 = np.nan_to_num(p50, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
        p10 = np.minimum(p50, np.nan_to_num(p10, nan=0.0, posinf=0.0, neginf=0.0)).astype(np.float32)
        p90 = np.maximum(p50, np.nan_to_num(p90, nan=0.0, posinf=0.0, neginf=0.0)).astype(np.float32)
        if p50.shape != (HORIZON_STEPS,):
            raise ValueError(f"Expected ({HORIZON_STEPS},) trajectory, got {p50.shape}")

        p50_5m = float(p50[19])
        p50_15m = float(p50[59])
        strong_thr = float(self.bundle.meta.get("p80_abs_5m_bps", 3.5))
        mod_thr = float(self.bundle.meta.get("p60_abs_5m_bps", 1.8))

        if p50_5m >= strong_thr and p50_15m > 0.0:
            tier = "STRONG_UP"
        elif p50_5m <= -strong_thr and p50_15m < 0.0:
            tier = "STRONG_DOWN"
        elif p50_5m >= mod_thr and p50_15m >= 0.0:
            tier = "MODERATE_UP"
        elif p50_5m <= -mod_thr and p50_15m <= 0.0:
            tier = "MODERATE_DOWN"
        else:
            tier = "NEUTRAL"

        top_drivers = self.bundle.hawkes.explain_step_drivers(x_arr, top_k=5)
        return {
            "p10": p10,
            "p50": p50,
            "p90": p90,
            "hawkes_p50": np.nan_to_num(h50, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32),
            "gru_p50": np.nan_to_num(g50, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32),
            "signal_tier": tier,
            "top_drivers": top_drivers,
            "step_latency_ms": round(float(latency_ms), 3),
        }
