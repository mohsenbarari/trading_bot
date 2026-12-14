"""Regularized per-desk specialists + PyTorch Engine B + time pillar.

Every model is fit on causally eligible training rows only.  LightGBM is used
when enough rows exist, with a deterministic ridge fallback so tiny synthetic
folds in tests still refit deterministically.  ``OfferSeqNet`` verifies the
reserved-zero channels on every batch, normalizes tokens with inner-train only
statistics and pools with a mask/opposing additive attention head.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from core.market_intelligence.pod_v32.baselines import (
    BubbleBaselineMeanReversion,
    BubbleMrRecord,
    FrozenB0MrFit,
)
from core.market_intelligence.pod_v32.offer_engines import ENGINE_A_COLUMNS
from core.market_intelligence.pod_v32.oof_combiner import (
    DeskOOFCombiner,
    FrozenDeskCombinerFit,
    SpecialistSpec,
    SpecialistTrainingRow,
)

from .dataset_builder import FEATURE_BLOCKS, AnchorRow

ENGINE_B_RESERVED_ZERO = (2, 4, 5)
ENGINE_B_CHANNELS = 26
ENGINE_B_SEQUENCE = 128
MASK_NAMES = (
    "valid_token",
    "has_opposing",
    "has_previous_same",
    "valid_elapsed_window",
)

LGBM_PARAMS: Mapping[str, Any] = {
    "objective": "huber",
    "n_estimators": 250,
    "learning_rate": 0.025,
    "num_leaves": 7,
    "max_depth": 3,
    "min_child_samples": 80,
    "colsample_bytree": 0.55,
    "subsample": 0.75,
    "subsample_freq": 1,
    "reg_alpha": 5.0,
    "reg_lambda": 30.0,
    "verbose": -1,
    "force_row_wise": True,
}


# ---------------------------------------------------------------------------
# Baseline B0_mr (causal, >= 24h embargo)
# ---------------------------------------------------------------------------
def fit_b0_mr(
    rows: Sequence[AnchorRow], *, fit_cutoff_epoch: int, embargo_seconds: int = 86400
) -> FrozenB0MrFit:
    records = [
        BubbleMrRecord(
            target_close_epoch=row.target_close_epoch,
            label_available_epoch=row.label_available_epoch,
            realized_delta_bps=row.delta_b_bps,
            origin_bubble_bps=row.origin_bubble_bps,
            tehran_session_id=row.tehran_session_id,
        )
        for row in rows
    ]
    baseline = BubbleBaselineMeanReversion()
    return baseline.fit(
        records,
        fit_cutoff_epoch=int(fit_cutoff_epoch),
        embargo_seconds=int(embargo_seconds),
    )


def b0_mr_p50(fit: FrozenB0MrFit, origin_bubble_bps: float) -> float:
    value = -fit.k * (float(origin_bubble_bps) - fit.eq_center_bps)
    return float(np.clip(value, -45.0, 45.0))


# ---------------------------------------------------------------------------
# Deterministic ridge fallback + LightGBM specialist
# ---------------------------------------------------------------------------
def _ridge_fit(X: np.ndarray, y: np.ndarray, lam: float = 10.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    mean = np.mean(X, axis=0)
    std = np.std(X, axis=0)
    std = np.where(std < 1e-9, 1.0, std)
    Z = np.hstack([(X - mean) / std, np.ones((len(X), 1))])
    gram = Z.T @ Z + lam * np.eye(Z.shape[1])
    weights = np.linalg.solve(gram, Z.T @ y)
    return mean, std, weights, float(np.mean(y))


class SpecialistRegressor:
    """One regularized specialist with a deterministic small-data fallback."""

    def __init__(
        self,
        name: str,
        *,
        min_rows: int = 120,
        params: Mapping[str, Any] | None = None,
        workers: int = 1,
    ) -> None:
        self.name = name
        self.min_rows = int(min_rows)
        self.params = dict(LGBM_PARAMS)
        if params:
            self.params.update(params)
        self.workers = int(workers)
        self._model: Any = None
        self._ridge: tuple[np.ndarray, np.ndarray, np.ndarray, float] | None = None
        self.train_rows = 0
        self.backend = "unfitted"

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        X_es: np.ndarray | None = None,
        y_es: np.ndarray | None = None,
    ) -> "SpecialistRegressor":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        if len(X) == 0:
            self.backend = "constant"
            self.train_rows = 0
            return self
        self.train_rows = len(X)
        if len(X) >= self.min_rows:
            try:
                import lightgbm as lgb

                params = dict(self.params)
                params["n_jobs"] = self.workers
                model = lgb.LGBMRegressor(**params)
                callbacks = []
                eval_set = None
                if X_es is not None and len(X_es) >= 5:
                    eval_set = [(np.asarray(X_es), np.asarray(y_es))]
                    callbacks = [lgb.early_stopping(40, verbose=False)]
                model.fit(X, y, eval_set=eval_set, callbacks=callbacks)
                self._model = model
                self._ridge = None
                self.backend = "lightgbm"
                return self
            except Exception:  # pragma: no cover - defensive fallback
                self._model = None
        self._ridge = _ridge_fit(X, y)
        self.backend = "ridge"
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if len(X) == 0:
            return np.zeros(0, dtype=np.float64)
        if self._model is not None:
            return np.asarray(self._model.predict(X), dtype=np.float64)
        if self._ridge is None:
            return np.zeros(len(X), dtype=np.float64)
        mean, std, weights, _ = self._ridge
        Z = np.hstack([(X - mean) / std, np.ones((len(X), 1))])
        return Z @ weights


# ---------------------------------------------------------------------------
# PyTorch Engine B sequence model
# ---------------------------------------------------------------------------
try:  # torch is optional for pure data plumbing, required for the sequence head
    import torch
    from torch import nn

    _TORCH_AVAILABLE = True
except Exception:  # pragma: no cover
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    _TORCH_AVAILABLE = False


if _TORCH_AVAILABLE:

    class _CausalBlock(nn.Module):
        def __init__(self, channels: int, hidden: int, kernel: int, dilation: int) -> None:
            super().__init__()
            self.pad = int(dilation * (kernel - 1))
            self.conv = nn.Conv1d(
                channels,
                hidden,
                kernel_size=kernel,
                dilation=dilation,
                padding=0,
            )

        def forward(self, inputs: "torch.Tensor") -> "torch.Tensor":
            if self.pad > 0:
                inputs = torch.nn.functional.pad(inputs, (self.pad, 0))
            return self.conv(inputs)


    class OfferSeqNet(nn.Module):
        """Multi-scale dilated causal conv + masked attention pooling."""

        def __init__(self, hidden: int = 48, dropout: float = 0.25) -> None:
            super().__init__()
            self.hidden = hidden
            self.blocks = nn.ModuleList(
                [
                    _CausalBlock(ENGINE_B_CHANNELS, hidden, 3, 1),
                    _CausalBlock(ENGINE_B_CHANNELS, hidden, 7, 2),
                    _CausalBlock(ENGINE_B_CHANNELS, hidden, 15, 4),
                ]
            )
            self.proj = nn.Linear(3 * hidden, hidden)
            self.norm = nn.LayerNorm(hidden)
            self.dropout = nn.Dropout(dropout)
            self.attention = nn.Linear(hidden, 1)
            self.head = nn.Linear(hidden + 6, 1)
            self.register_buffer("feature_mean", torch.zeros(ENGINE_B_CHANNELS))
            self.register_buffer("feature_std", torch.ones(ENGINE_B_CHANNELS))
            self.register_buffer("skipped_mean", torch.zeros(6))
            self.register_buffer("skipped_std", torch.ones(6))

        def fit_normalization(
            self, seq: "torch.Tensor", valid: "torch.Tensor", skipped: "torch.Tensor"
        ) -> None:
            mask = valid > 0.5
            if bool(mask.any()):
                tokens = seq[mask]
                mean = tokens.mean(dim=0)
                std = tokens.std(dim=0, unbiased=False).clamp_min(1e-6)
            else:
                mean = torch.zeros(ENGINE_B_CHANNELS, device=seq.device)
                std = torch.ones(ENGINE_B_CHANNELS, device=seq.device)
            self.feature_mean.copy_(mean)
            self.feature_std.copy_(std)
            if len(skipped) > 0:
                self.skipped_mean.copy_(skipped.mean(dim=0))
                self.skipped_std.copy_(skipped.std(dim=0, unbiased=False).clamp_min(1e-6))

        def forward(
            self,
            seq: "torch.Tensor",
            masks: "torch.Tensor",
            skipped: "torch.Tensor",
        ) -> "torch.Tensor":
            if not bool(torch.all(seq[:, :, list(ENGINE_B_RESERVED_ZERO)] == 0)):
                raise AssertionError("reserved Engine B channels must be 0.0")
            valid = masks[:, :, 0]
            opposing = masks[:, :, 1]
            normalized = (seq - self.feature_mean) / self.feature_std
            normalized = normalized * valid.unsqueeze(-1)
            normalized = normalized.clone()
            normalized[:, :, list(ENGINE_B_RESERVED_ZERO)] = 0.0
            channels = normalized.transpose(1, 2)
            hidden = torch.cat([block(channels) for block in self.blocks], dim=1)
            hidden = hidden.transpose(1, 2)
            hidden = self.proj(hidden)
            hidden = self.dropout(torch.nn.functional.gelu(self.norm(hidden)))
            scores = self.attention(hidden).squeeze(-1)
            weights = valid * (0.5 + 0.5 * opposing)
            scores = scores.masked_fill(weights <= 0.0, -1e9)
            attention = torch.softmax(scores, dim=1) * weights
            denom = attention.sum(dim=1, keepdim=True).clamp_min(1e-9)
            pooled = torch.sum(hidden * (attention / denom).unsqueeze(-1), dim=1)
            skipped_normalized = (skipped - self.skipped_mean) / self.skipped_std
            return self.head(torch.cat([pooled, skipped_normalized], dim=1)).squeeze(-1)


    class SequenceHead:
        """Training wrapper (Huber 25, AdamW, early stop on inner-ES MAE)."""

        def __init__(
            self,
            *,
            seed: int,
            hidden: int = 48,
            dropout: float = 0.25,
            epochs: int = 25,
            batch_size: int = 64,
            threads: int = 1,
        ) -> None:
            torch.manual_seed(int(seed))
            if threads > 0:
                torch.set_num_threads(int(threads))
            self.seed = int(seed)
            self.model = OfferSeqNet(hidden=hidden, dropout=dropout)
            self.epochs = int(epochs)
            self.batch_size = max(1, int(batch_size))
            self.train_rows = 0

        def fit(
            self,
            seq_tr: np.ndarray,
            masks_tr: np.ndarray,
            skipped_tr: np.ndarray,
            y_tr: np.ndarray,
            seq_es: np.ndarray,
            masks_es: np.ndarray,
            skipped_es: np.ndarray,
            y_es: np.ndarray,
        ) -> "SequenceHead":
            if len(seq_tr) == 0:
                return self
            self.train_rows = int(len(seq_tr))
            device = torch.device("cpu")
            model = self.model.to(device)
            tensor_seq = torch.tensor(seq_tr, dtype=torch.float32)
            tensor_masks = torch.tensor(masks_tr, dtype=torch.float32)
            tensor_skip = torch.tensor(skipped_tr, dtype=torch.float32)
            tensor_y = torch.tensor(np.clip(y_tr, -300.0, 300.0), dtype=torch.float32)
            model.fit_normalization(tensor_seq, tensor_masks[:, :, 0], tensor_skip)
            have_es = len(seq_es) > 0
            if have_es:
                es_seq = torch.tensor(seq_es, dtype=torch.float32)
                es_masks = torch.tensor(masks_es, dtype=torch.float32)
                es_skip = torch.tensor(skipped_es, dtype=torch.float32)
                es_y = torch.tensor(y_es, dtype=torch.float32)
            optimizer = torch.optim.AdamW(
                model.parameters(), lr=1.5e-3, weight_decay=2e-2
            )
            loss_fn = torch.nn.HuberLoss(delta=25.0)
            best = float("inf")
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
            patience = 0
            n_rows = int(len(tensor_seq))
            for epoch_idx in range(self.epochs):
                model.train()
                gen = torch.Generator().manual_seed(self.seed + epoch_idx)
                perm = torch.randperm(n_rows, generator=gen)
                for start in range(0, n_rows, self.batch_size):
                    idx = perm[start : start + self.batch_size]
                    optimizer.zero_grad()
                    output = model(tensor_seq[idx], tensor_masks[idx], tensor_skip[idx])
                    loss = loss_fn(output, tensor_y[idx])
                    loss.backward()
                    torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
                    optimizer.step()
                if have_es:
                    model.eval()
                    with torch.no_grad():
                        prediction = model(es_seq, es_masks, es_skip)
                        mae = float(torch.mean(torch.abs(prediction - es_y)))
                    if mae < best - 1e-6:
                        best = mae
                        best_state = {
                            k: v.detach().clone() for k, v in model.state_dict().items()
                        }
                        patience = 0
                    else:
                        patience += 1
                        if patience >= 5:
                            break
            model.load_state_dict(best_state)
            return self

        def predict(
            self, seq: np.ndarray, masks: np.ndarray, skipped: np.ndarray
        ) -> np.ndarray:
            if self.train_rows == 0 or len(seq) == 0:
                return np.zeros(len(seq), dtype=np.float64)
            self.model.eval()
            with torch.no_grad():
                output = self.model(
                    torch.tensor(seq, dtype=torch.float32),
                    torch.tensor(masks, dtype=torch.float32),
                    torch.tensor(skipped, dtype=torch.float32),
                )
            return output.detach().numpy().astype(np.float64)


# ---------------------------------------------------------------------------
# Isolated time pillar (hierarchical empirical-Bayes shrink)
# ---------------------------------------------------------------------------
TIME_VARIANTS: tuple[str, ...] = ("none", "center_only", "scale_only", "both")


def time_pillar_key(row: AnchorRow) -> tuple[str, str, str]:
    hour = row.features["time_context"][0]
    bucket = f"{int(hour) // 4:02d}"
    xau_state = "xau_open" if row.is_xau_open_origin else "xau_closed"
    return (bucket, xau_state, row.bubble_regime_bin)


class TimePillarModel:
    """Conditional center/scale with hierarchical shrinkage, never directional."""

    def __init__(self, *, shrink_k: float = 80.0, min_scale: float = 1.0) -> None:
        self.shrink_k = float(shrink_k)
        self.min_scale = float(min_scale)
        self.center: dict[tuple[str, str, str], float] = {}
        self.scale: dict[tuple[str, str, str], float] = {}
        self.global_center = 0.0
        self.global_scale = float(min_scale)
        self.train_rows = 0

    def fit(self, records: Sequence[tuple[tuple[str, str, str], float]]) -> "TimePillarModel":
        if not records:
            return self
        self.train_rows = len(records)
        global_values = np.asarray([value for _, value in records], dtype=np.float64)
        self.global_center = float(np.mean(global_values))
        self.global_scale = max(
            float(np.sqrt(np.mean((global_values - self.global_center) ** 2))),
            self.min_scale,
        )
        grouped: dict[tuple[str, str, str], list[float]] = {}
        for key, value in records:
            grouped.setdefault(key, []).append(float(value))
        k = self.shrink_k
        for key, values in grouped.items():
            array = np.asarray(values, dtype=np.float64)
            n = len(array)
            centered_mean = float(np.mean(array)) - self.global_center
            center = (n * centered_mean) / (n + k)
            variance = float(np.mean((array - self.global_center) ** 2))
            scale = math.sqrt((n * variance + k * self.global_scale**2) / (n + k))
            self.center[key] = center
            self.scale[key] = max(scale, self.min_scale)
        return self

    def apply(
        self,
        key: tuple[str, str, str],
        p50_bps: float,
        sigma_bps: float,
        variant: str = "none",
    ) -> tuple[float, float]:
        if variant not in TIME_VARIANTS:
            raise ValueError(f"unknown time variant {variant!r}")
        center, scale = p50_bps, sigma_bps
        if variant in ("center_only", "both"):
            center = p50_bps + self.center.get(key, 0.0)
        if variant in ("scale_only", "both"):
            ratio = self.scale.get(key, self.min_scale) / max(self.global_scale, 1e-9)
            scale = sigma_bps * max(1.0, ratio)
        return float(center), float(scale)


# ---------------------------------------------------------------------------
# Per-fold specialist bundle
# ---------------------------------------------------------------------------
@dataclass
class FoldBundle:
    horizon_minutes: int
    fold_name: str
    fit_cutoff_epoch: int
    b0_fit: FrozenB0MrFit
    xau_model: SpecialistRegressor
    herat_tech_model: SpecialistRegressor
    herat_pattern_model: SpecialistRegressor
    abs_model: SpecialistRegressor
    engine_a_model: SpecialistRegressor
    news_xau_model: SpecialistRegressor
    news_herat_model: SpecialistRegressor
    news_abs_model: SpecialistRegressor
    seq_head: Any = None
    time_pillar: TimePillarModel | None = None
    feature_names: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    pattern_miner_model: Any = None
    cross_pod_model: Any = None


_CROSS_ENGINE_A_COLS: tuple[str, ...] = (
    "ofi_count_60s",
    "ofi_qty_60s",
    "ofi_qty_300s",
    "ofi_qty_900s",
    "buy_price_chase_32",
    "sell_undercut_pressure_32",
    "buy_absorption_32",
    "sell_absorption_32",
    "virtual_spread_bps_last",
    "inverted_time_share_300s",
    "share_nonround_10k_300s",
    "rare_ending_freq_300s",
    "cond_share_300s",
    "spread_phys_tmr_vs_spot_bps",
    "spread_pn_tdy_vs_spot_bps",
    "crossed_net_imb_300s",
    "locked_net_imb_300s",
    "approach_net_imb_300s",
    "net_spread_compression_bps_300s",
)

_CROSS_MARKET_SPECS: tuple[tuple[str, str], ...] = (
    ("xau_tech", "xau_r5_bps"),
    ("xau_tech", "xau_r15_bps"),
    ("xau_tech", "xau_r60_bps"),
    ("xau_tech", "xau_is_open"),
    ("xau_tech", "xau_london_ny_overlap"),
    ("herat_tech", "herat_r5_bps"),
    ("herat_tech", "herat_r15_bps"),
    ("herat_tech", "herat_r60_bps"),
    ("herat_tech", "herat_post_gap_bps"),
    ("herat_tech", "herat_minutes_since_open"),
    ("herat_patterns", "herat_trades_imb_15m"),
    ("herat_patterns", "herat_carry_tmr_cash_excess_bps"),
    ("herat_patterns", "usdt_herat_catchup_15m_bps"),
    ("herat_patterns", "usdt_herat_basis_bps"),
    ("abs_tech", "abs_r15_bps"),
    ("abs_tech", "abs_r60_bps"),
    ("abs_tech", "abs_bubble_z_288"),
    ("abs_tech", "abs_bubble_vel_15m"),
    ("abs_tech", "abs_bubble_vel_60m"),
    ("abs_tech", "abs_rollup_imb_15m"),
    ("time_context", "tehran_hour"),
    ("time_context", "jalali_weekday"),
    ("time_context", "bubble_regime_low"),
    ("time_context", "bubble_regime_high"),
)

_CROSS_INTERACTION_NAMES: tuple[str, ...] = (
    "herat_r15_x_ofi300",
    "xau_r15_x_ofi300",
    "parity_push_x_net_abs",
    "bubble_x_sell_undercut",
    "bubble_x_inverted_share",
    "chase_imb_x_abs_bubble",
    "bub_vel15_x_approach",
    "usdt_catchup_x_crossed",
)

CROSS_POD_FEATURE_NAMES: tuple[str, ...] = (
    _CROSS_ENGINE_A_COLS
    + ("origin_bubble_bps",)
    + tuple(col for _, col in _CROSS_MARKET_SPECS)
    + _CROSS_INTERACTION_NAMES
)

_ENGINE_A_INDEX_MAP: dict[str, int] = {
    name: index for index, name in enumerate(ENGINE_A_COLUMNS)
}
_BLOCK_INDEX_MAP: dict[str, dict[str, int]] = {
    block: {col: idx for idx, col in enumerate(cols)}
    for block, cols in FEATURE_BLOCKS.items()
}


def _has_primary_offers(offer: Any, idx: np.ndarray) -> np.ndarray:
    """Return True where at least one primary Engine B offer token is active."""

    if len(idx) == 0:
        return np.zeros(0, dtype=bool)
    return np.asarray(offer.masks[idx, :, 0].sum(axis=1) > 0.0, dtype=bool)


def _cross_pod_feature_matrix(
    rows: Sequence[AnchorRow], offer: Any, offer_index: np.ndarray
) -> tuple[np.ndarray, tuple[str, ...]]:
    """Build causal cross-pod feature matrix joining Engine A + market/time + products."""

    if not rows:
        return (
            np.zeros((0, len(CROSS_POD_FEATURE_NAMES)), dtype=np.float64),
            CROSS_POD_FEATURE_NAMES,
        )
    ea_mat = offer.engine_a[offer_index].astype(np.float64)
    ea_indices = [_ENGINE_A_INDEX_MAP[col] for col in _CROSS_ENGINE_A_COLS]
    ea_part = ea_mat[:, ea_indices]

    origin_bub = np.asarray(
        [float(row.origin_bubble_bps) for row in rows], dtype=np.float64
    ).reshape(-1, 1)

    market_cols: list[np.ndarray] = []
    market_by_name: dict[str, np.ndarray] = {"origin_bubble_bps": origin_bub[:, 0]}
    block_arrays: dict[str, np.ndarray] = {}
    for block, col in _CROSS_MARKET_SPECS:
        if block not in block_arrays:
            block_arrays[block] = _block_matrix(rows, block)
        arr = block_arrays[block][:, _BLOCK_INDEX_MAP[block][col]]
        market_cols.append(arr.reshape(-1, 1))
        market_by_name[col] = arr
    market_part = np.hstack([origin_bub, *market_cols])

    ea_by_name = {
        col: ea_mat[:, _ENGINE_A_INDEX_MAP[col]] for col in _CROSS_ENGINE_A_COLS
    }
    interactions = np.column_stack(
        [
            market_by_name["herat_r15_bps"] * ea_by_name["ofi_qty_300s"],
            market_by_name["xau_r15_bps"] * ea_by_name["ofi_qty_300s"],
            (market_by_name["xau_r15_bps"] + market_by_name["herat_r15_bps"])
            * (ea_by_name["buy_absorption_32"] - ea_by_name["sell_absorption_32"]),
            market_by_name["origin_bubble_bps"]
            * ea_by_name["sell_undercut_pressure_32"],
            market_by_name["origin_bubble_bps"]
            * ea_by_name["inverted_time_share_300s"],
            (
                ea_by_name["buy_price_chase_32"]
                - ea_by_name["sell_undercut_pressure_32"]
            )
            * np.abs(market_by_name["origin_bubble_bps"]),
            market_by_name["abs_bubble_vel_15m"] * ea_by_name["approach_net_imb_300s"],
            market_by_name["usdt_herat_catchup_15m_bps"]
            * ea_by_name["crossed_net_imb_300s"],
        ]
    )
    combined = np.hstack([ea_part, market_part, interactions])
    combined = np.nan_to_num(combined, nan=0.0, posinf=0.0, neginf=0.0)
    return combined.astype(np.float64), CROSS_POD_FEATURE_NAMES


_MINER_OFFER_COLS: tuple[str, ...] = tuple(_CROSS_ENGINE_A_COLS)
_MINER_OFFER_COLS_SET: frozenset[str] = frozenset(_MINER_OFFER_COLS)
_MINER_CONTEXT_COLS: tuple[str, ...] = (
    "origin_bubble_bps",
    "abs_bubble_z_288",
    "herat_r15_bps",
    "xau_r15_bps",
    "xau_is_open",
    "tehran_hour",
    "bubble_regime_low",
    "bubble_regime_high",
)
_MINER_BINARY_COLS: frozenset[str] = frozenset(
    {"xau_is_open", "bubble_regime_low", "bubble_regime_high"}
)


def _eval_miner_conditions(
    X: np.ndarray, conditions: tuple[tuple[int, str, float], ...]
) -> np.ndarray:
    hit = np.ones(len(X), dtype=bool)
    for col_idx, op, threshold in conditions:
        if op == ">=":
            hit &= X[:, int(col_idx)] >= float(threshold)
        elif op == "<=":
            hit &= X[:, int(col_idx)] <= float(threshold)
        else:
            hit &= X[:, int(col_idx)] < float(threshold)
    return hit


class CausalPatternMiner:
    """In-fold causal pattern miner over offer + cross-pod market regimes."""

    def __init__(
        self,
        *,
        min_support: int = 25,
        min_sessions: int = 8,
        max_support_frac: float = 0.45,
        fdr_alpha: float = 0.10,
        max_rules: int = 12,
        jaccard_cap: float = 0.65,
        shrink_k: float = 15.0,
        clip_bps: float = 20.0,
    ) -> None:
        self.min_support = int(min_support)
        self.min_sessions = int(min_sessions)
        self.max_support_frac = float(max_support_frac)
        self.fdr_alpha = float(fdr_alpha)
        self.max_rules = int(max_rules)
        self.jaccard_cap = float(jaccard_cap)
        self.shrink_k = float(shrink_k)
        self.clip_bps = float(clip_bps)
        self.rules: tuple[tuple[Any, ...], ...] = ()
        self.newly_mined_count = 0
        self.tested_count = 0
        self.train_rows = 0

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: Sequence[str],
        active_mask: np.ndarray | None = None,
        *,
        session_ids: Sequence[str] | None = None,
        X_es: np.ndarray | None = None,
        y_es: np.ndarray | None = None,
    ) -> "CausalPatternMiner":
        X_arr = np.asarray(X, dtype=np.float64)
        y_arr = np.asarray(y, dtype=np.float64)
        sess_list: list[str] | None = (
            [str(s) for s in session_ids] if session_ids is not None else None
        )
        if active_mask is not None:
            mask = np.asarray(active_mask, dtype=bool)
            X_arr = X_arr[mask]
            y_arr = y_arr[mask]
            if sess_list is not None and len(sess_list) == len(mask):
                sess_list = [s for s, keep in zip(sess_list, mask) if keep]
        n_active = int(len(X_arr))
        self.train_rows = n_active
        if n_active < 40 or X_arr.shape[1] == 0:
            self.rules = ()
            self.newly_mined_count = 0
            self.tested_count = 0
            return self
        sess_arr = (
            np.asarray(sess_list, dtype=object)
            if sess_list is not None and len(sess_list) == n_active
            else None
        )

        names = tuple(str(n) for n in feature_names)
        name_to_idx = {n: i for i, n in enumerate(names)}
        max_support = max(self.min_support, int(self.max_support_frac * n_active))
        offer_domain_present = any(name in _MINER_OFFER_COLS_SET for name in names)

        # Precompute atomic predicates strictly on inner-train quantiles.
        atomic_defs: list[tuple[str, tuple[tuple[int, str, float], ...], np.ndarray]] = []
        predicates_by_name: dict[str, list[tuple[str, tuple[tuple[int, str, float], ...], np.ndarray]]] = {}
        for j, col_name in enumerate(names):
            col = X_arr[:, j]
            if col_name in _MINER_BINARY_COLS:
                hi_hit = col >= 0.5
                lo_hit = col < 0.5
                cands = [
                    (f"{col_name}_on", ((j, ">=", 0.5),), hi_hit),
                    (f"{col_name}_off", ((j, "<", 0.5),), lo_hit),
                ]
            else:
                q15, q85 = np.quantile(col, [0.15, 0.85])
                if float(q85) <= float(q15):
                    continue
                cands = [
                    (f"{col_name}_hi", ((j, ">=", float(q85)),), col >= float(q85)),
                    (f"{col_name}_lo", ((j, "<=", float(q15)),), col <= float(q15)),
                ]
            predicates_by_name[col_name] = cands
            # When offer features are present, non-offer market/technical columns
            # may NEVER stand alone as atomic "offer pattern" rules.
            if (not offer_domain_present) or (col_name in _MINER_OFFER_COLS_SET):
                for label, conds, hit in cands:
                    atomic_defs.append((label, conds, hit))

        all_candidates: list[tuple[str, tuple[tuple[int, str, float], ...], np.ndarray]] = list(
            atomic_defs
        )
        for offer_col in _MINER_OFFER_COLS:
            if offer_col not in name_to_idx or offer_col not in predicates_by_name:
                continue
            for ctx_col in _MINER_CONTEXT_COLS:
                if ctx_col not in name_to_idx or ctx_col not in predicates_by_name:
                    continue
                for o_lbl, o_cond, o_hit in predicates_by_name[offer_col]:
                    for c_lbl, c_cond, c_hit in predicates_by_name[ctx_col]:
                        all_candidates.append(
                            (f"{o_lbl}__AND__{c_lbl}", o_cond + c_cond, o_hit & c_hit)
                        )

        global_mean = float(np.mean(y_arr))
        scored: list[tuple[float, float, int, float, str, tuple[tuple[int, str, float], ...], np.ndarray]] = []
        for label, conds, hit in all_candidates:
            n_hit = int(np.sum(hit))
            if n_hit < self.min_support or n_hit > max_support:
                continue
            n_miss = n_active - n_hit
            if n_miss < 2:
                continue
            if sess_arr is not None:
                ordered_sess = list(dict.fromkeys(sess_arr[hit].tolist()))
                n_sess = len(ordered_sess)
                if n_sess < self.min_sessions:
                    continue
                sess_effects = np.asarray(
                    [
                        float(np.mean(y_arr[hit & (sess_arr == s)]) - global_mean)
                        for s in ordered_sess
                    ],
                    dtype=np.float64,
                )
                half = n_sess // 2
                if half < 1:
                    continue
                first_half = float(np.mean(sess_effects[:half]))
                second_half = float(np.mean(sess_effects[half:]))
                if first_half * second_half <= 0.0:
                    continue
                mean_eff = float(np.mean(sess_effects))
                se = float(np.std(sess_effects, ddof=1)) / math.sqrt(float(n_sess))
                if se <= 1e-9:
                    continue
                t_stat = mean_eff / se
                p_val = math.erfc(abs(t_stat) / math.sqrt(2.0))
                shrunk_eff = (
                    float(n_sess) / (float(n_sess) + self.shrink_k)
                ) * mean_eff
                scored.append((p_val, t_stat, n_hit, shrunk_eff, label, conds, hit))
            else:
                y_hit = y_arr[hit]
                y_miss = y_arr[~hit]
                diff = float(np.mean(y_hit) - global_mean)
                var_hit = float(np.var(y_hit, ddof=1))
                var_miss = float(np.var(y_miss, ddof=1))
                se = math.sqrt(max(var_hit / n_hit + var_miss / n_miss, 0.0))
                if se <= 1e-9:
                    continue
                t_stat = diff / se
                p_val = math.erfc(abs(t_stat) / math.sqrt(2.0))
                shrunk_eff = (float(n_hit) / (float(n_hit) + 40.0)) * diff
                scored.append((p_val, t_stat, n_hit, shrunk_eff, label, conds, hit))

        m = len(scored)
        self.tested_count = m
        if m == 0:
            self.rules = ()
            self.newly_mined_count = 0
            return self

        scored.sort(key=lambda item: (item[0], -abs(item[1]), item[4]))
        q_vals = [1.0] * m
        running_min = 1.0
        for rank in range(m - 1, -1, -1):
            p_val = scored[rank][0]
            bh = min(1.0, p_val * float(m) / float(rank + 1))
            running_min = min(running_min, bh)
            q_vals[rank] = running_min

        survivors = [
            (q_vals[i], *scored[i])
            for i in range(m)
            if q_vals[i] <= self.fdr_alpha
        ]
        survivors.sort(
            key=lambda item: (abs(item[2]), -item[0], item[3], item[5]),
            reverse=True,
        )

        kept_rules: list[tuple[Any, ...]] = []
        kept_masks: list[np.ndarray] = []
        for q_val, _p_val, t_stat, n_hit, shrunk_eff, label, conds, hit in survivors:
            duplicate = False
            for existing_mask in kept_masks:
                inter = int(np.sum(hit & existing_mask))
                union = int(np.sum(hit | existing_mask))
                if union > 0 and (inter / float(union)) > self.jaccard_cap:
                    duplicate = True
                    break
            if duplicate:
                continue
            kept_rules.append(
                (conds, float(shrunk_eff), int(n_hit), float(t_stat), float(q_val), str(label))
            )
            kept_masks.append(hit)
            if len(kept_rules) >= self.max_rules:
                break

        # Inner-ES out-of-sample sign & MAE validation gate
        if X_es is not None and y_es is not None and len(X_es) >= 20 and kept_rules:
            X_es_arr = np.asarray(X_es, dtype=np.float64)
            y_es_arr = np.asarray(y_es, dtype=np.float64)
            validated: list[tuple[Any, ...]] = []
            for rule in kept_rules:
                conds, effect_bps = rule[0], float(rule[1])
                es_hit = _eval_miner_conditions(X_es_arr, conds)
                if int(np.sum(es_hit)) >= 3:
                    if float(np.mean(y_es_arr[es_hit])) * effect_bps <= 0.0:
                        continue
                validated.append(rule)
            kept_rules = validated
            self.rules = tuple(kept_rules)
            if self.rules:
                pred_es = self.predict(X_es_arr)
                mae_zero = float(np.mean(np.abs(y_es_arr)))
                mae_miner = float(np.mean(np.abs(pred_es - y_es_arr)))
                if mae_miner >= mae_zero:
                    self.rules = ()
        else:
            self.rules = tuple(kept_rules)
        self.newly_mined_count = len(self.rules)
        return self

    def predict(
        self, X: np.ndarray, active_mask: np.ndarray | None = None
    ) -> np.ndarray:
        X_arr = np.asarray(X, dtype=np.float64)
        n = len(X_arr)
        if n == 0 or not self.rules:
            return np.zeros(n, dtype=np.float64)
        sums = np.zeros(n, dtype=np.float64)
        counts = np.zeros(n, dtype=np.float64)
        for conds, effect_bps, _support, _t_stat, _q_val, _label in self.rules:
            hit = _eval_miner_conditions(X_arr, conds)
            if bool(np.any(hit)):
                sums[hit] += float(effect_bps)
                counts[hit] += 1.0
        out = np.where(counts > 0.0, sums / np.maximum(counts, 1.0), 0.0)
        out = np.clip(out, -self.clip_bps, self.clip_bps)
        if active_mask is not None:
            out = np.where(np.asarray(active_mask, dtype=bool), out, 0.0)
        return out.astype(np.float64)


def _block_matrix(rows: Sequence[AnchorRow], block: str) -> np.ndarray:
    if not rows:
        return np.zeros((0, 0), dtype=np.float64)
    return np.vstack([np.asarray(row.features[block], dtype=np.float64) for row in rows])


def _train_rows_for_fold(
    dataset_rows: Sequence[AnchorRow], fold: Any
) -> tuple[list[AnchorRow], list[AnchorRow], list[AnchorRow]]:
    train_sessions = set(fold.train_sessions)
    val_sessions = set(fold.val_sessions)
    train = [
        row
        for row in dataset_rows
        if row.tehran_session_id in train_sessions
        and row.target_close_epoch <= fold.fit_cutoff_epoch
        and row.label_available_epoch <= fold.fit_cutoff_epoch
    ]
    inner_tr_sessions = set(fold.inner_tr_sessions)
    inner_es_sessions = set(fold.inner_es_sessions)
    inner_tr = [row for row in train if row.tehran_session_id in inner_tr_sessions]
    inner_es = [row for row in train if row.tehran_session_id in inner_es_sessions]
    val = [row for row in dataset_rows if row.tehran_session_id in val_sessions]
    return train, inner_tr, inner_es, val


def make_contract_pair(origin_epoch: int, horizon_minutes: int):
    """Lightweight, valid Stage 0 contracts for historical predictions."""

    from core.market_intelligence.pod_v32.contracts import CycleSnapshot, DecisionSpec

    cycle_id = f"hist-{int(origin_epoch)}-{int(horizon_minutes)}"
    cycle = CycleSnapshot.build(
        cycle_id,
        {"source": "pod_v32_training"},
        clock_basis="historical",
        calendar_version="v32-native-1",
        information_cutoff_epoch=int(origin_epoch),
    )
    decision = DecisionSpec(
        decision_id=f"{cycle_id}-d",
        cycle_id=cycle_id,
        horizon_minutes=int(horizon_minutes),
        origin_close_epoch=int(origin_epoch),
        target_close_epoch=int(origin_epoch) + 60 * int(horizon_minutes),
        decision_deadline_epoch=int(origin_epoch),
    )
    return cycle, decision


def _offer_indices(offer: Any, rows: Sequence[AnchorRow]) -> np.ndarray:
    lookup = {int(epoch): index for index, epoch in enumerate(offer.anchor_epochs.tolist())}
    indices = []
    for row in rows:
        if int(row.origin_close_epoch) not in lookup:
            raise KeyError(f"anchor {row.origin_close_epoch} missing from offer tensors")
        indices.append(lookup[int(row.origin_close_epoch)])
    return np.asarray(indices, dtype=np.int64)


def fit_fold_bundle(
    dataset: Any,
    fold: Any,
    horizon_minutes: int,
    offer: Any,
    *,
    workers: int = 1,
    seq_threads: int = 1,
    seed: int = 0,
) -> FoldBundle:
    """Fit every specialist for one fold/horizon strictly on causally eligible rows."""

    rows = list(dataset.for_horizon(horizon_minutes))
    train, inner_tr, inner_es, val = _train_rows_for_fold(rows, fold)
    del val
    if not train:
        raise ValueError(f"fold {fold.name} has no causally eligible training rows")
    b0_fit = fit_b0_mr(train, fit_cutoff_epoch=fold.fit_cutoff_epoch)
    bubble_target = np.asarray([row.delta_b_bps for row in train], dtype=np.float64)
    inner_tr_set = set(fold.inner_tr_sessions)
    inner_es_set = set(fold.inner_es_sessions)

    def subset(block: str, selected: Sequence[AnchorRow]) -> np.ndarray:
        return _block_matrix(selected, block)

    def fit_specialist(
        name: str,
        block: str,
        target: np.ndarray,
        extra_gate: Any | None = None,
    ) -> SpecialistRegressor:
        model = SpecialistRegressor(name, workers=workers)
        use = list(train)
        if extra_gate is not None:
            keep = [index for index, row in enumerate(train) if extra_gate(row)]
            if len(keep) < 30:
                model.fit(np.zeros((0, 0)), np.zeros(0))
                return model
            use = [train[index] for index in keep]
            target_values = target[np.asarray(keep)]
        else:
            target_values = target
        X = subset(block, use)
        if len(use) == 0 or X.shape[1] == 0:
            model.fit(np.zeros((0, 0)), np.zeros(0))
            return model
        tr_mask = np.asarray([row.tehran_session_id in inner_tr_set for row in use])
        es_mask = np.asarray([row.tehran_session_id in inner_es_set for row in use])
        if not bool(tr_mask.any()):
            tr_mask = np.ones(len(use), dtype=bool)
        model.fit(
            X[tr_mask],
            target_values[tr_mask],
            X_es=X[es_mask] if bool(es_mask.any()) else X[tr_mask],
            y_es=target_values[es_mask] if bool(es_mask.any()) else target_values[tr_mask],
        )
        return model

    xau_model = fit_specialist(
        "xau_tech",
        "xau_tech",
        np.asarray([row.r_x_bps for row in train]),
        extra_gate=lambda row: row.is_xau_open_origin,
    )
    herat_tech_model = fit_specialist(
        "herat_tech", "herat_tech", np.asarray([row.r_h_bps for row in train])
    )
    herat_pattern_model = fit_specialist(
        "herat_patterns", "herat_patterns", np.asarray([row.r_h_bps for row in train])
    )
    abs_model = fit_specialist("abs_tech", "abs_tech", bubble_target)

    train_offer_index = _offer_indices(offer, train)
    has_offers = _has_primary_offers(offer, train_offer_index)
    engine_a_model = SpecialistRegressor("abs_engine_a", workers=workers)
    engine_a_train = offer.engine_a[train_offer_index].astype(np.float64)
    tr_mask = np.asarray([row.tehran_session_id in inner_tr_set for row in train])
    es_mask = np.asarray([row.tehran_session_id in inner_es_set for row in train])
    if not bool(tr_mask.any()):
        tr_mask = np.ones(len(train), dtype=bool)
    tr_offer_mask = tr_mask & has_offers
    es_offer_mask = es_mask & has_offers
    if int(tr_offer_mask.sum()) >= 5:
        es_use_mask = es_offer_mask if bool(es_offer_mask.any()) else tr_offer_mask
        engine_a_model.fit(
            engine_a_train[tr_offer_mask],
            bubble_target[tr_offer_mask],
            X_es=engine_a_train[es_use_mask],
            y_es=bubble_target[es_use_mask],
        )
    else:
        engine_a_model.fit(np.zeros((0, 0)), np.zeros(0))

    X_cross, cross_names = _cross_pod_feature_matrix(
        train, offer, train_offer_index
    )
    es_miner_mask = es_offer_mask if bool(es_offer_mask.any()) else None
    pattern_miner_model = CausalPatternMiner().fit(
        X_cross[tr_offer_mask],
        bubble_target[tr_offer_mask],
        cross_names,
        session_ids=[
            row.tehran_session_id
            for row, keep in zip(train, tr_offer_mask)
            if bool(keep)
        ],
        X_es=X_cross[es_miner_mask] if es_miner_mask is not None else None,
        y_es=bubble_target[es_miner_mask] if es_miner_mask is not None else None,
    )
    cross_pod_model = SpecialistRegressor(
        "abs_cross_pod_cond",
        workers=workers,
        params={
            "max_depth": 2,
            "num_leaves": 4,
            "min_child_samples": 100,
            "reg_alpha": 8.0,
            "reg_lambda": 50.0,
            "n_estimators": 150,
        },
    )
    if int(tr_offer_mask.sum()) >= 5:
        es_use_mask = es_offer_mask if bool(es_offer_mask.any()) else tr_offer_mask
        cross_pod_model.fit(
            X_cross[tr_offer_mask],
            bubble_target[tr_offer_mask],
            X_es=X_cross[es_use_mask],
            y_es=bubble_target[es_use_mask],
        )
    else:
        cross_pod_model.fit(np.zeros((0, 0)), np.zeros(0))

    # News residual branches only learn where a non-zero news archive exists.
    def fit_news(
        name: str,
        target: np.ndarray,
        extra_gate: Any | None = None,
    ) -> SpecialistRegressor:
        news_present = np.asarray(
            [bool(np.any(np.asarray(row.features["news_features"]) != 0.0)) for row in train]
        )
        if int(news_present.sum()) < 60:
            model = SpecialistRegressor(name, workers=workers)
            model.fit(np.zeros((0, 0)), np.zeros(0))
            return model
        return fit_specialist(name, "news_features", target, extra_gate=extra_gate)

    news_xau = fit_news(
        "xau_news",
        np.asarray([row.r_x_bps for row in train]),
        extra_gate=lambda row: row.is_xau_open_origin,
    )
    news_herat = fit_news("herat_news", np.asarray([row.r_h_bps for row in train]))
    news_abs = fit_news("abs_news", bubble_target)

    seq_head = None
    if _TORCH_AVAILABLE and bool(tr_offer_mask.any()):
        train_seq_index = train_offer_index
        es_seq_mask = es_offer_mask if bool(es_offer_mask.any()) else tr_offer_mask
        head = SequenceHead(seed=seed, threads=seq_threads)
        head.fit(
            offer.engine_b[train_seq_index[tr_offer_mask]],
            offer.masks[train_seq_index[tr_offer_mask]],
            offer.skipped[train_seq_index[tr_offer_mask]],
            bubble_target[tr_offer_mask],
            offer.engine_b[train_seq_index[es_seq_mask]],
            offer.masks[train_seq_index[es_seq_mask]],
            offer.skipped[train_seq_index[es_seq_mask]],
            bubble_target[es_seq_mask],
        )
        seq_head = head

    time_records = [
        (time_pillar_key(row), row.delta_b_bps)
        for row in inner_tr or train
    ]
    time_pillar = TimePillarModel().fit(time_records)

    return FoldBundle(
        horizon_minutes=int(horizon_minutes),
        fold_name=str(fold.name),
        fit_cutoff_epoch=int(fold.fit_cutoff_epoch),
        b0_fit=b0_fit,
        xau_model=xau_model,
        herat_tech_model=herat_tech_model,
        herat_pattern_model=herat_pattern_model,
        abs_model=abs_model,
        engine_a_model=engine_a_model,
        news_xau_model=news_xau,
        news_herat_model=news_herat,
        news_abs_model=news_abs,
        seq_head=seq_head,
        time_pillar=time_pillar,
        feature_names={},
        pattern_miner_model=pattern_miner_model,
        cross_pod_model=cross_pod_model,
    )


def predict_fold(
    bundle: FoldBundle, rows: Sequence[AnchorRow], offer: Any
) -> list[dict[str, Any]]:
    """Per-row specialist signals plus a naive additive p50/sigma."""

    if not rows:
        return []
    offer_index = _offer_indices(offer, rows)
    has_offers_bool = _has_primary_offers(offer, offer_index)
    has_offers = has_offers_bool.astype(np.float64)
    xau_open = np.asarray([row.is_xau_open_origin for row in rows])
    X_cross, _ = _cross_pod_feature_matrix(rows, offer, offer_index)
    signals = {
        "xau_tech": bundle.xau_model.predict(_block_matrix(rows, "xau_tech")) * xau_open,
        "herat_tech": bundle.herat_tech_model.predict(_block_matrix(rows, "herat_tech")),
        "herat_patterns": bundle.herat_pattern_model.predict(_block_matrix(rows, "herat_patterns")),
        "abs_b0_mr": np.asarray(
            [b0_mr_p50(bundle.b0_fit, row.origin_bubble_bps) for row in rows], dtype=np.float64
        ),
        "abs_tech": bundle.abs_model.predict(_block_matrix(rows, "abs_tech")),
        "abs_engine_a": bundle.engine_a_model.predict(
            offer.engine_a[offer_index].astype(np.float64)
        )
        * has_offers,
        "abs_pattern_miner": (
            bundle.pattern_miner_model.predict(X_cross, active_mask=has_offers_bool)
            if bundle.pattern_miner_model is not None
            else np.zeros(len(rows), dtype=np.float64)
        ),
        "abs_cross_pod_cond": (
            bundle.cross_pod_model.predict(X_cross) * has_offers
            if bundle.cross_pod_model is not None
            else np.zeros(len(rows), dtype=np.float64)
        ),
        "xau_news": bundle.news_xau_model.predict(_block_matrix(rows, "news_features")) * xau_open,
        "herat_news": bundle.news_herat_model.predict(_block_matrix(rows, "news_features")),
        "abs_news": bundle.news_abs_model.predict(_block_matrix(rows, "news_features")),
    }
    if bundle.seq_head is not None:
        signals["abs_engine_b"] = (
            bundle.seq_head.predict(
                offer.engine_b[offer_index],
                offer.masks[offer_index],
                offer.skipped[offer_index],
            )
            * has_offers
        )
    else:
        signals["abs_engine_b"] = np.zeros(len(rows), dtype=np.float64)
    results: list[dict[str, Any]] = []
    for position, row in enumerate(rows):
        baseline = b0_mr_p50(bundle.b0_fit, row.origin_bubble_bps)
        bubble_signals = (
            float(signals["abs_tech"][position])
            + float(signals["abs_engine_a"][position])
            + float(signals["abs_engine_b"][position])
            + float(signals["abs_pattern_miner"][position])
            + float(signals["abs_cross_pod_cond"][position])
            + float(signals["abs_news"][position])
        )
        results.append(
            {
                "row": row,
                "has_offers": bool(has_offers_bool[position]),
                "baseline_p50": baseline,
                "baseline_sigma": bundle.b0_fit.sigma_bps,
                "p50": bubble_signals,
                "signals": {name: float(values[position]) for name, values in signals.items()},
            }
        )
    return results


DESK_SIGNALS: Mapping[str, tuple[str, ...]] = {
    "BUBBLE": (
        "abs_b0_mr",
        "abs_tech",
        "abs_engine_a",
        "abs_engine_b",
        "abs_pattern_miner",
        "abs_cross_pod_cond",
        "abs_news",
    ),
    "XAU": ("xau_tech", "xau_news"),
    "HERAT": ("herat_tech", "herat_patterns", "herat_news"),
}

DESK_GROUP_CAPS: Mapping[str, Mapping[str, float]] = {
    "BUBBLE": {"patterns": 0.45},
    "XAU": {},
    "HERAT": {},
}


def desk_specs(desk: str) -> tuple[SpecialistSpec, ...]:
    specs: list[SpecialistSpec] = []
    for name in DESK_SIGNALS[desk]:
        if name in (
            "abs_engine_a",
            "abs_engine_b",
            "abs_pattern_miner",
            "abs_cross_pod_cond",
        ):
            specs.append(
                SpecialistSpec(
                    name=name,
                    group="patterns",
                    evidence_ids=("offers", name),
                    common_cause_ids=("offer_flow",),
                )
            )
        else:
            specs.append(
                SpecialistSpec(
                    name=name,
                    group="core",
                    evidence_ids=(name,),
                    common_cause_ids=(),
                )
            )
    return tuple(specs)


def run_dev_oof(
    dataset: Any,
    offer: Any,
    horizon_minutes: int,
    *,
    workers: int = 1,
    seq_threads: int = 1,
) -> list[dict[str, Any]]:
    """Fit every Dev fold and collect out-of-fold predictions."""

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    rows = list(dataset.for_horizon(horizon_minutes))
    by_session: dict[str, list[AnchorRow]] = {}
    for row in rows:
        by_session.setdefault(row.tehran_session_id, []).append(row)
    oof: list[dict[str, Any]] = []
    for index, fold in enumerate(plan.folds):
        bundle = fit_fold_bundle(
            dataset,
            fold,
            horizon_minutes,
            offer,
            workers=workers,
            seq_threads=seq_threads,
            seed=1000 * (index + 1) + int(horizon_minutes),
        )
        val_rows = [row for session in fold.val_sessions for row in by_session.get(session, [])]
        predictions = predict_fold(bundle, val_rows, offer)
        for prediction in predictions:
            row = prediction["row"]
            key = time_pillar_key(row)
            fold_tp_shift = (
                float(bundle.time_pillar.center.get(key, 0.0))
                if bundle.time_pillar is not None
                else 0.0
            )
            _, fold_tp_scale = (
                bundle.time_pillar.apply(key, 0.0, 1.0, "scale_only")
                if bundle.time_pillar is not None
                else (0.0, 1.0)
            )
            oof.append(
                {
                    "row": row,
                    "anchor_id": row.anchor_id,
                    "origin_close_epoch": row.origin_close_epoch,
                    "target_close_epoch": row.target_close_epoch,
                    "label_available_epoch": row.label_available_epoch,
                    "session": row.tehran_session_id,
                    "fold": fold.name,
                    "horizon": int(horizon_minutes),
                    "realized_delta": row.delta_b_bps,
                    "realized_rx": row.r_x_bps,
                    "realized_rh": row.r_h_bps,
                    "realized_ra": row.r_a_bps,
                    "origin_bubble": row.origin_bubble_bps,
                    "baseline_p50": prediction["baseline_p50"],
                    "baseline_sigma": prediction["baseline_sigma"],
                    "has_offers": bool(prediction.get("has_offers", False)),
                    "signals": prediction["signals"],
                    "p50": prediction["p50"],
                    "time_key": key,
                    "fold_time_center_shift": fold_tp_shift,
                    "fold_time_scale_ratio": float(fold_tp_scale),
                    "xau_open": bool(row.is_xau_open_origin),
                    "venue_state": "XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED",
                    "regime": row.bubble_regime_bin,
                }
            )
    oof.sort(key=lambda item: (item["origin_close_epoch"], item["session"]))
    return oof


def fit_final_bundle(
    dataset: Any,
    horizon_minutes: int,
    offer: Any,
    *,
    workers: int = 1,
    seq_threads: int = 1,
    seed: int = 9000,
) -> FoldBundle:
    """Fit frozen pre-holdout specialists across all causally eligible Dev sessions."""

    from .dataset_builder import FoldSpec

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    train_sessions = tuple(sorted(set(plan.warmup_sessions) | set(plan.dev_sessions)))
    inner_cut = max(1, int(round(0.8 * len(train_sessions))))
    inner_tr = train_sessions[:inner_cut]
    inner_es = train_sessions[inner_cut:] or train_sessions[-1:]
    final_fold = FoldSpec(
        name="FINAL",
        val_sessions=(),
        train_sessions=train_sessions,
        inner_tr_sessions=inner_tr,
        inner_es_sessions=inner_es,
        val_start_epoch=int(plan.holdout_start_epoch),
        fit_cutoff_epoch=int(plan.training_cutoff_epoch),
    )
    return fit_fold_bundle(
        dataset,
        final_fold,
        int(horizon_minutes),
        offer,
        workers=workers,
        seq_threads=seq_threads,
        seed=int(seed) + int(horizon_minutes),
    )


def predict_desk_centers(
    bundle: FoldBundle,
    combiners_by_desk: Mapping[str, FrozenDeskCombinerFit],
    rows: Sequence[AnchorRow],
    offer: Any,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Run specialists + all three OOF combiners for each row cleanly."""

    predictions = predict_fold(bundle, rows, offer)
    fallbacks = {"XAU": 0, "HERAT": 0, "BUBBLE": 0}
    enriched: list[dict[str, Any]] = []
    for pred in predictions:
        row = pred["row"]
        origin = int(row.origin_close_epoch)
        horizon = int(row.horizon_minutes)
        signals = pred["signals"]
        baseline_p50 = float(pred["baseline_p50"])
        baseline_sigma = max(float(pred["baseline_sigma"]), 1.0)

        xau_fit = combiners_by_desk.get("XAU")
        if not row.is_xau_open_origin:
            xau_p50 = 0.0
        elif xau_fit is None or xau_fit.training_rows <= 0:
            xau_p50 = float(signals.get("xau_tech", 0.0)) + float(signals.get("xau_news", 0.0))
            fallbacks["XAU"] += 1
        else:
            try:
                xau_p50 = combiner_predict_p50(
                    xau_fit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(xau_fit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["XAU"] if k in signals},
                )
            except Exception:
                xau_p50 = 0.0
                fallbacks["XAU"] += 1

        herat_fit = combiners_by_desk.get("HERAT")
        if herat_fit is None or herat_fit.training_rows <= 0:
            herat_p50 = (
                float(signals.get("herat_tech", 0.0))
                + float(signals.get("herat_patterns", 0.0))
                + float(signals.get("herat_news", 0.0))
            )
            fallbacks["HERAT"] += 1
        else:
            try:
                herat_p50 = combiner_predict_p50(
                    herat_fit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(herat_fit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["HERAT"] if k in signals},
                )
            except Exception:
                herat_p50 = 0.0
                fallbacks["HERAT"] += 1

        bubble_fit = combiners_by_desk.get("BUBBLE")
        if bubble_fit is None or bubble_fit.training_rows <= 0:
            bubble_p50 = 0.0
            fallbacks["BUBBLE"] += 1
        else:
            try:
                bubble_p50 = combiner_predict_p50(
                    bubble_fit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(bubble_fit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["BUBBLE"] if k in signals},
                )
            except Exception:
                bubble_p50 = 0.0
                fallbacks["BUBBLE"] += 1

        enriched.append(
            {
                **pred,
                "xau_p50": float(xau_p50),
                "herat_p50": float(herat_p50),
                "bubble_p50": float(bubble_p50),
                "b0_mr_p50": float(baseline_p50),
                "time_key": time_pillar_key(row),
            }
        )
    return enriched, fallbacks


def _desk_baseline_and_realized(desk: str, record: Mapping[str, Any]) -> tuple[float, float]:
    if desk == "BUBBLE":
        return 0.0, float(record["realized_delta"])
    if desk == "XAU":
        return 0.0, float(record["realized_rx"])
    if desk == "HERAT":
        return 0.0, float(record["realized_rh"])
    raise ValueError(f"unknown desk {desk!r}")


def build_specialist_training_rows(
    desk: str, oof_rows: Sequence[Mapping[str, Any]]
) -> list[SpecialistTrainingRow]:
    names = DESK_SIGNALS[desk]
    rows: list[SpecialistTrainingRow] = []
    for record in oof_rows:
        baseline, realized = _desk_baseline_and_realized(desk, record)
        signals = {
            name: float(record["signals"][name])
            for name in names
            if name in record["signals"]
        }
        if not signals:
            continue
        rows.append(
            SpecialistTrainingRow(
                target_close_epoch=int(record["target_close_epoch"]),
                label_available_epoch=int(record["label_available_epoch"]),
                baseline_p50_bps=baseline,
                realized_delta_bps=realized,
                specialist_signals=signals,
                fold_id=str(record["fold"]),
            )
        )
    return rows


def fit_desk_combiner(
    desk: str,
    oof_rows: Sequence[Mapping[str, Any]],
    *,
    fit_cutoff_epoch: int,
    lam: float = 36.0,
) -> FrozenDeskCombinerFit:
    combiner = DeskOOFCombiner(desk)
    return combiner.fit(
        build_specialist_training_rows(desk, oof_rows),
        fit_cutoff_epoch=int(fit_cutoff_epoch),
        specialists=desk_specs(desk),
        embargo_seconds=86400,
        lam=float(lam),
        group_weight_caps=DESK_GROUP_CAPS[desk],
    )


def combiner_predict_p50(
    fit: FrozenDeskCombinerFit,
    *,
    origin_epoch: int,
    horizon_minutes: int,
    baseline_p50_bps: float,
    baseline_sigma_bps: float,
    signals: Mapping[str, float],
    suppress_unconditional_intercept: bool = True,
) -> float:
    """Combiner p50 with an optional unconditional-intercept suppression.

    A zero-weight fit has no directional evidence: it must never re-introduce
    the fitted unconditional residual intercept, so the unchanged baseline is
    returned untouched.  Otherwise the full contract/authorization/cluster
    path still runs, and the emitted center is the conditional contribution
    ``baseline + residual_sum`` clipped to the frozen fit bounds instead of
    ``p50_bps`` (which folds in the unconditional ``residual_intercept_bps``).
    """

    if sum(abs(float(w)) for w in fit.weights) <= 1e-12:
        return float(baseline_p50_bps)
    combiner = DeskOOFCombiner(fit.desk)
    cycle, decision = make_contract_pair(origin_epoch, horizon_minutes)
    result = combiner.predict(
        fit,
        origin_epoch=int(origin_epoch),
        baseline_p50_bps=float(baseline_p50_bps),
        baseline_sigma_bps=float(baseline_sigma_bps),
        specialist_signals=dict(signals),
        cycle=cycle,
        decision=decision,
    )
    if suppress_unconditional_intercept:
        lo, hi = fit.clip_bounds
        return float(
            min(max(result.baseline_p50_bps + result.residual_sum_bps, lo), hi)
        )
    return float(result.p50_bps)


def tune_combiner_lambda_on_dev(
    desk: str,
    oof_rows: Sequence[Mapping[str, Any]],
    *,
    lambdas: Sequence[float] = (
        36.0,
        250.0,
        1_500.0,
        10_000.0,
        60_000.0,
        350_000.0,
        2_000_000.0,
    ),
    embargo_seconds: int = 86400,
) -> dict[str, Any]:
    """Nested walk-forward Dev OOF lambda selector (strictly causal per fold).

    Each fold ``k`` receives a fit whose lambda is chosen using ONLY earlier
    folds ``< k`` so mutating fold ``k + 1`` labels changes fold ``k`` by ``0.0``.
    ``best_lambda`` aggregates all Dev folds solely for the frozen post-Dev holdout
    combiner.
    """

    fold_origins: dict[str, int] = {}
    for record in oof_rows:
        fold = str(record["fold"])
        origin = int(record["origin_close_epoch"])
        fold_origins[fold] = min(origin, fold_origins.get(fold, origin))
    folds = sorted(fold_origins, key=lambda f: (fold_origins[f], f))
    ordered_lambdas = tuple(float(lam) for lam in lambdas)
    fold_mae: dict[float, dict[str, float]] = {lam: {} for lam in ordered_lambdas}
    fits: dict[float, dict[str, FrozenDeskCombinerFit]] = {
        lam: {} for lam in ordered_lambdas
    }
    for fold in folds:
        val_start = fold_origins[fold]
        fit_cutoff = val_start - int(embargo_seconds)
        training_records = [
            record
            for record in oof_rows
            if int(record["target_close_epoch"]) <= fit_cutoff
            and int(record["label_available_epoch"]) <= fit_cutoff
        ]
        if not training_records:
            continue
        fold_rows = [
            record for record in oof_rows if str(record["fold"]) == fold
        ]
        for lam in ordered_lambdas:
            try:
                fit = fit_desk_combiner(
                    desk, training_records, fit_cutoff_epoch=fit_cutoff, lam=lam
                )
            except Exception:
                continue
            fits[lam][fold] = fit
            errors: list[float] = []
            for record in fold_rows:
                baseline, realized = _desk_baseline_and_realized(desk, record)
                try:
                    prediction = combiner_predict_p50(
                        fit,
                        origin_epoch=int(record["origin_close_epoch"]),
                        horizon_minutes=int(record["horizon"]),
                        baseline_p50_bps=baseline,
                        baseline_sigma_bps=float(record["baseline_sigma"]),
                        signals=record["signals"],
                    )
                except Exception:
                    continue
                errors.append(abs(prediction - realized))
            if errors:
                fold_mae[lam][fold] = float(np.mean(errors))

    nested_fits: dict[str, FrozenDeskCombinerFit] = {}
    default_lam = (
        10_000.0
        if 10_000.0 in ordered_lambdas
        else (
            ordered_lambdas[len(ordered_lambdas) // 2]
            if ordered_lambdas
            else 10_000.0
        )
    )
    for idx, fold in enumerate(folds):
        prior_folds = folds[:idx]
        chosen_lam = default_lam
        if prior_folds:
            prior_scores = {
                lam: float(np.mean([fold_mae[lam][pf] for pf in prior_folds]))
                for lam in ordered_lambdas
                if all(pf in fold_mae[lam] for pf in prior_folds)
            }
            if prior_scores:
                chosen_lam = min(prior_scores, key=lambda lam: (prior_scores[lam], lam))
        if fold in fits.get(chosen_lam, {}):
            nested_fits[fold] = fits[chosen_lam][fold]
        else:
            for lam in ordered_lambdas:
                if fold in fits.get(lam, {}):
                    nested_fits[fold] = fits[lam][fold]
                    break

    summary = {
        lam: (float(np.mean(list(vals.values()))) if vals else float("inf"))
        for lam, vals in fold_mae.items()
    }
    best = min(summary, key=lambda lam: (summary[lam], lam))
    return {"best_lambda": best, "mae_by_lambda": summary, "fits": nested_fits}


def gate_desk_combiner_on_dev_oof(
    desk: str,
    final_fit: FrozenDeskCombinerFit,
    oof_rows: Sequence[Mapping[str, Any]],
    *,
    evaluated_folds: Iterable[str],
    min_lift_bps: float = 0.02,
) -> tuple[FrozenDeskCombinerFit, dict[str, Any]]:
    """Master Brain Dev-OOF Desk Authority & Shrinkage Gate (no holdout peek)."""

    fold_set = {str(f) for f in evaluated_folds}
    pred_key = {"XAU": "oof_xau_p50", "HERAT": "oof_herat_p50", "BUBBLE": "oof_bubble_p50"}[
        desk
    ]
    real_key = {"XAU": "realized_rx", "HERAT": "realized_rh", "BUBBLE": "realized_delta"}[
        desk
    ]
    selected = [
        rec
        for rec in oof_rows
        if str(rec.get("fold")) in fold_set
        and (desk != "XAU" or bool(rec.get("xau_open", True)))
    ]
    if not selected or sum(abs(float(w)) for w in final_fit.weights) <= 1e-12:
        zero_fit = replace(
            final_fit, weights=tuple(0.0 for _ in final_fit.weights)
        )
        return zero_fit, {
            "passed": False,
            "alpha": 0.0,
            "reason": "no_active_weights",
            "n_rows": len(selected),
        }

    preds = np.asarray([float(rec.get(pred_key, 0.0)) for rec in selected], dtype=np.float64)
    reals = np.asarray([float(rec[real_key]) for rec in selected], dtype=np.float64)
    mae_zero = float(np.mean(np.abs(reals)))
    mae_raw = float(np.mean(np.abs(preds - reals)))

    alphas = (0.15, 0.30, 0.50, 0.70, 0.85, 1.0)
    alpha_maes = {
        a: float(np.mean(np.abs(a * preds - reals))) for a in alphas
    }
    best_alpha = min(alphas, key=lambda a: (alpha_maes[a], a))
    mae_best = alpha_maes[best_alpha]
    overall_lift = mae_zero - mae_best

    by_sess: dict[str, list[int]] = {}
    by_fold: dict[str, list[int]] = {}
    for idx, rec in enumerate(selected):
        by_sess.setdefault(str(rec["session"]), []).append(idx)
        by_fold.setdefault(str(rec["fold"]), []).append(idx)

    sess_lifts = [
        float(np.mean(np.abs(reals[idxs])) - np.mean(np.abs(best_alpha * preds[idxs] - reals[idxs])))
        for idxs in by_sess.values()
        if idxs
    ]
    mean_sess_lift = float(np.mean(sess_lifts)) if sess_lifts else 0.0
    improved_folds = sum(
        1
        for idxs in by_fold.values()
        if idxs
        and float(np.mean(np.abs(best_alpha * preds[idxs] - reals[idxs])))
        < float(np.mean(np.abs(reals[idxs])))
    )
    total_folds = len(by_fold)
    required_folds = math.ceil(total_folds / 2) if total_folds > 0 else 1

    passed = bool(
        overall_lift >= float(min_lift_bps)
        and mean_sess_lift > 0.0
        and improved_folds >= required_folds
    )
    summary = {
        "passed": passed,
        "alpha": float(best_alpha if passed else 0.0),
        "best_alpha_candidate": float(best_alpha),
        "mae_zero_bps": mae_zero,
        "mae_raw_bps": mae_raw,
        "mae_best_bps": mae_best,
        "overall_lift_bps": overall_lift,
        "mean_session_lift_bps": mean_sess_lift,
        "improved_folds": int(improved_folds),
        "total_folds": int(total_folds),
        "n_rows": len(selected),
    }
    scale = float(best_alpha) if passed else 0.0
    gated_fit = replace(
        final_fit, weights=tuple(float(w) * scale for w in final_fit.weights)
    )
    return gated_fit, summary
