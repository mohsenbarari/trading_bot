"""Three independent coded-rent / Tehran-time arms plus the parallel runner.

The module implements the strictly causal 10-day benchmark of the offer-rent-time
study:

* :class:`RentTimeMLModel` - multi-horizon ``fit_lightgbm_l1`` over the tabular
  offer-state + coded-rent + Tehran-time snapshot matrix;
* :class:`RentTimeNeuralModel` - PyTorch CPU multi-scale causal sequence
  Transformer fused with Tehran-time embeddings and the minute snapshot;
* :class:`RentTimeLLMModel` - ``SmolLM2-135M`` + LoRA (or a deterministic
  ``mock`` hash/linear encoder with the identical prompt contract);
* :func:`fit_parallel_three_arms` - fits all three arms in parallel, blends them
  with a validation-fitted nonnegative consensus and scores every output on the
  identical frozen post-cutoff 10-day timeline.

Every arm is fitted on rows strictly before ``cutoff_epoch - embargo`` whose
forward label matured before ``cutoff_epoch``; nothing from the test window can
reach a fitted parameter, scaler or blend weight.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
import zlib

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_ta_finetune_v2 import fit_lightgbm_l1
from core.market_intelligence.offer_rent_time_stream import (
    COND_VOCAB,
    DEFAULT_CUTOFF_DAYS,
    DEFAULT_EMBARGO_SECONDS,
    ENDING_VOCAB,
    GAP_VOCAB,
    QTY_VOCAB,
    SEQ_CONT_CHANNELS,
    SIDE_VOCAB,
    SUBMARKET_VOCAB,
    OfferRentTimeDataset,
    RentTimeMining,
    apply_rent_time_mining,
    fit_rent_time_mining,
    format_offer_sequence_prompt,
    rent_signature_tokens,
    sequence_arrays,
)

try:  # pragma: no cover - torch is optional at import time
    import torch
    import torch.nn as nn
    from torch.nn import functional as F

    _TORCH_AVAILABLE = True
except ImportError:  # pragma: no cover - defensive for non-lab interpreters
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    _TORCH_AVAILABLE = False

DEFAULT_SEQ_LEN = 48
DEFAULT_LLM_CACHE_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/hf-cache"
)
DEFAULT_LLM_MODEL = "HuggingFaceTB/SmolLM2-135M"
MAX_PROMPT_TOKENS = 224
ARMS: tuple[str, ...] = ("ML", "Neural", "LLM", "Consensus")


def _torch_threads(count: int) -> None:
    if _TORCH_AVAILABLE:
        torch.set_num_threads(max(int(count), 1))


def _as_float(values: Any) -> np.ndarray:
    return np.asarray(values, dtype=np.float64).reshape(-1)


def _safe_div(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    num = np.asarray(numerator, dtype=np.float64)
    den = np.asarray(denominator, dtype=np.float64)
    return np.divide(num, den, out=np.zeros_like(num), where=den != 0.0)


def regression_metrics(actual: np.ndarray, predicted: np.ndarray) -> dict[str, Any]:
    """``MAE`` / ``RMSE`` / ``R2`` / directional accuracy in bps."""

    a = _as_float(actual)
    p = _as_float(predicted)
    ok = np.isfinite(a) & np.isfinite(p)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {
            "n": 0,
            "mae_bps": None,
            "rmse_bps": None,
            "r2_bps": None,
            "dir_acc": None,
            "bias_bps": None,
        }
    error = p[ok] - a[ok]
    mae = float(np.mean(np.abs(error)))
    rmse = float(math.sqrt(float(np.mean(error * error))))
    variance = float(np.sum((a[ok] - float(np.mean(a[ok]))) ** 2))
    r2 = 1.0 - float(np.sum(error * error)) / variance if variance > 0.0 else 0.0
    both = np.sign(a[ok]) != 0.0
    hits = int(np.count_nonzero(np.sign(p[ok][both]) == np.sign(a[ok][both])))
    dir_acc = float(hits / max(int(np.count_nonzero(both)), 1))
    return {
        "n": n,
        "mae_bps": mae,
        "rmse_bps": rmse,
        "r2_bps": float(r2),
        "dir_acc": dir_acc,
        "bias_bps": float(np.mean(error)),
    }


def price_from_bubble(
    parity_toman: np.ndarray, bubble_bps: np.ndarray
) -> np.ndarray:
    """Reconstruct the Toman price through the frozen quote parity."""

    parity = _as_float(parity_toman)
    bubble = _as_float(bubble_bps)
    out = np.full(parity.shape, np.nan, dtype=np.float64)
    ok = np.isfinite(parity) & (parity > 0.0) & np.isfinite(bubble)
    out[ok] = parity[ok] * np.exp(bubble[ok] / BPS)
    return out


def price_metrics(
    actual_price: np.ndarray, predicted_price: np.ndarray
) -> dict[str, Any]:
    a = _as_float(actual_price)
    p = _as_float(predicted_price)
    ok = np.isfinite(a) & np.isfinite(p)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {"n_price": 0, "mae_toman": None, "rmse_toman": None}
    error = p[ok] - a[ok]
    return {
        "n_price": n,
        "mae_toman": float(np.mean(np.abs(error))),
        "rmse_toman": float(math.sqrt(float(np.mean(error * error)))),
    }


def arm_metrics(
    actual_delta_bps: np.ndarray,
    predicted_delta_bps: np.ndarray,
    spot_bubble_bps: np.ndarray,
    parity_toman: np.ndarray,
    actual_price_toman: np.ndarray,
) -> dict[str, Any]:
    """Complete metric block of one arm on one frozen evaluation slice."""

    metrics = regression_metrics(actual_delta_bps, predicted_delta_bps)
    predicted_final = _as_float(spot_bubble_bps) + _as_float(predicted_delta_bps)
    predicted_price = price_from_bubble(parity_toman, predicted_final)
    metrics.update(price_metrics(actual_price_toman, predicted_price))
    return metrics


def _target_matrix(dataset: OfferRentTimeDataset, keys: Sequence[str]) -> np.ndarray:
    return np.column_stack(
        [
            np.asarray(dataset.targets[key]["delta_bps"], dtype=np.float64)
            for key in keys
        ]
    )


# ---------------------------------------------------------------------------
# Arm 1: multi-horizon LightGBM over the tabular coded-rent snapshot
# ---------------------------------------------------------------------------


@dataclass
class RentTimeMLModel:
    """Multi-horizon ``regression_l1`` LightGBM over the snapshot matrix."""

    keys: tuple[str, ...] = ()
    models: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    n_jobs: int = 4
    seed: int = 0
    name: str = "ML"

    def fit(
        self,
        X: np.ndarray,
        targets: Mapping[str, np.ndarray],
        train_rows: np.ndarray,
        val_rows: np.ndarray | None = None,
        *,
        n_jobs: int | None = None,
        seed: int | None = None,
    ) -> "RentTimeMLModel":
        self.keys = tuple(targets.keys())
        jobs = int(n_jobs if n_jobs is not None else self.n_jobs)
        base_seed = int(seed if seed is not None else self.seed)
        matrix = np.asarray(X, dtype=np.float64)
        rows = np.asarray(train_rows, dtype=np.int64)
        for key in self.keys:
            y = _as_float(targets[key])
            usable = rows[np.isfinite(y[rows])]
            diag: dict[str, Any] = {"n_train": int(usable.size), "n_val": 0}
            if usable.size < 8:
                diag["status"] = "INSUFFICIENT_ROWS"
                self.diagnostics[key] = diag
                continue
            x_train = matrix[usable]
            y_train = y[usable]
            x_val: np.ndarray | None = None
            y_val: np.ndarray | None = None
            if val_rows is not None:
                candidates = np.asarray(val_rows, dtype=np.int64)
                candidates = candidates[np.isfinite(y[candidates])]
                if candidates.size >= 20:
                    x_val = matrix[candidates]
                    y_val = y[candidates]
                    diag["n_val"] = int(candidates.size)
            model = fit_lightgbm_l1(
                x_train,
                y_train,
                X_val=x_val,
                y_val=y_val,
                n_jobs=max(jobs, 1),
                seed=base_seed,
            )
            self.models[key] = model
            diag["status"] = "OK"
            self.diagnostics[key] = diag
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        matrix = np.asarray(X, dtype=np.float64)
        out = np.zeros((matrix.shape[0], len(self.keys)), dtype=np.float64)
        for index, key in enumerate(self.keys):
            model = self.models.get(key)
            if model is None:
                continue
            out[:, index] = np.asarray(model.predict(matrix), dtype=np.float64)
        return out


# ---------------------------------------------------------------------------
# Arm 2: multi-scale causal offer-sequence Transformer + Tehran-time fusion
# ---------------------------------------------------------------------------

_NetBase = nn.Module if _TORCH_AVAILABLE else object


class OfferRentTimeNet(_NetBase):  # type: ignore[misc]
    """Causal offer-sequence Transformer fused with Tehran-time embeddings.

    The attention mask is built explicitly as ``~((tril) & (valid | eye))`` with
    shape ``(B * nhead, L, L)``, so every padded query still attends to its own
    slot; a bare upper-triangular mask over left-padded rows would create an
    all-masked softmax row and ``NaN`` gradients.  Hidden states are additionally
    zeroed on padded slots before pooling.
    """

    def __init__(
        self,
        *,
        num_horizons: int,
        snapshot_dim: int,
        d_model: int = 48,
        nhead: int = 4,
        num_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for OfferRentTimeNet")
        super().__init__()
        self.num_horizons = int(num_horizons)
        self.d_model = int(d_model)
        self.nhead = int(nhead)
        self.snapshot_dim = max(int(snapshot_dim), 1)

        self.submarket_embed = nn.Embedding(
            SUBMARKET_VOCAB, 8, padding_idx=SUBMARKET_VOCAB - 1
        )
        self.side_embed = nn.Embedding(SIDE_VOCAB, 4, padding_idx=0)
        self.quantity_embed = nn.Embedding(QTY_VOCAB, 4, padding_idx=0)
        self.conditional_embed = nn.Embedding(COND_VOCAB, 4, padding_idx=0)
        self.ending_embed = nn.Embedding(
            ENDING_VOCAB, 6, padding_idx=ENDING_VOCAB - 1
        )
        self.gap_embed = nn.Embedding(GAP_VOCAB, 4, padding_idx=GAP_VOCAB - 1)

        in_dim = SEQ_CONT_CHANNELS + 8 + 4 + 4 + 4 + 6 + 4
        self.input_proj = nn.Linear(in_dim, self.d_model)
        self.input_norm = nn.LayerNorm(self.d_model)
        self.input_act = nn.GELU()
        self.input_dropout = nn.Dropout(float(dropout))
        self.conv3 = nn.Conv1d(self.d_model, self.d_model, 3, groups=self.d_model)
        self.conv7 = nn.Conv1d(self.d_model, self.d_model, 7, groups=self.d_model)
        self.conv_mix = nn.Sequential(
            nn.Linear(2 * self.d_model, self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        self.conv_norm = nn.LayerNorm(self.d_model)
        layer = nn.TransformerEncoderLayer(
            d_model=self.d_model,
            nhead=self.nhead,
            dim_feedforward=2 * self.d_model,
            dropout=float(dropout),
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(
            layer, num_layers=int(num_layers), enable_nested_tensor=False
        )
        self.pool_score = nn.Linear(self.d_model, 1)
        self.time_hour = nn.Embedding(24, 6)
        self.time_weekday = nn.Embedding(7, 4)
        self.time_jalali_day = nn.Embedding(32, 4)
        self.snapshot_proj = nn.Sequential(
            nn.Linear(self.snapshot_dim, 32),
            nn.LayerNorm(32),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        rep_dim = self.d_model + 14 + 32
        self.fuse = nn.Sequential(
            nn.Linear(rep_dim, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        self.head = nn.Linear(self.d_model, self.num_horizons)

    def forward(
        self,
        cont: "torch.Tensor",
        ids: Mapping[str, "torch.Tensor"],
        valid: "torch.Tensor",
        time_ids: Mapping[str, "torch.Tensor"],
        snapshot: "torch.Tensor",
    ) -> "torch.Tensor":
        cont = cont.float()
        mask_valid = valid.bool()
        x = torch.cat(
            [
                cont,
                self.submarket_embed(
                    torch.clamp(ids["submarket"].long(), 0, SUBMARKET_VOCAB - 1)
                ),
                self.side_embed(torch.clamp(ids["side"].long(), 0, SIDE_VOCAB - 1)),
                self.quantity_embed(
                    torch.clamp(ids["quantity"].long(), 0, QTY_VOCAB - 1)
                ),
                self.conditional_embed(
                    torch.clamp(ids["conditional"].long(), 0, COND_VOCAB - 1)
                ),
                self.ending_embed(
                    torch.clamp(ids["coded_ending"].long(), 0, ENDING_VOCAB - 1)
                ),
                self.gap_embed(torch.clamp(ids["time_gap"].long(), 0, GAP_VOCAB - 1)),
            ],
            dim=-1,
        )
        x = self.input_dropout(self.input_act(self.input_norm(self.input_proj(x))))
        pad_3d = ~mask_valid.unsqueeze(-1)
        x = x.masked_fill(pad_3d, 0.0)
        h = x.transpose(1, 2)
        wide3 = self.conv3(F.pad(h, (2, 0)))
        wide7 = self.conv7(F.pad(h, (6, 0)))
        mixed = self.conv_mix(torch.cat([wide3, wide7], dim=1).transpose(1, 2))
        x = self.conv_norm(x + mixed).masked_fill(pad_3d, 0.0)

        bsz, seq_len = x.shape[0], x.shape[1]
        causal = torch.tril(
            torch.ones(seq_len, seq_len, device=x.device, dtype=torch.bool)
        )
        eye = torch.eye(seq_len, device=x.device, dtype=torch.bool).unsqueeze(0)
        key_ok = mask_valid.unsqueeze(1) | eye
        block = ~(causal.unsqueeze(0) & key_ok)
        block_mh = (
            block.unsqueeze(1)
            .expand(bsz, self.nhead, seq_len, seq_len)
            .reshape(bsz * self.nhead, seq_len, seq_len)
        )
        encoded = self.encoder(x, mask=block_mh)
        encoded = encoded.masked_fill(pad_3d, 0.0)

        has_any = mask_valid.any(dim=1)
        safe_valid = mask_valid.clone()
        if torch.any(~has_any):
            safe_valid[~has_any, -1] = True
        scores = self.pool_score(encoded).masked_fill(~safe_valid.unsqueeze(-1), -1e4)
        weights = torch.softmax(scores, dim=1) * has_any.float().view(-1, 1, 1)
        pooled = torch.einsum("blk,bld->bkd", weights, encoded).flatten(1)
        clock = torch.cat(
            [
                self.time_hour(torch.clamp(time_ids["hour"].long(), 0, 23)),
                self.time_weekday(torch.clamp(time_ids["weekday"].long(), 0, 6)),
                self.time_jalali_day(torch.clamp(time_ids["jalali_day"].long(), 0, 31)),
            ],
            dim=-1,
        )
        snapshot = snapshot.float()
        if snapshot.shape[1] != self.snapshot_dim:
            fixed = snapshot.new_zeros((snapshot.shape[0], self.snapshot_dim))
            width = min(snapshot.shape[1], self.snapshot_dim)
            fixed[:, :width] = snapshot[:, :width]
            snapshot = fixed
        rep = torch.cat([pooled, clock, self.snapshot_proj(snapshot)], dim=-1)
        return self.head(self.fuse(rep))


@dataclass
class RentTimeNeuralModel:
    """CPU trainer/inference wrapper of :class:`OfferRentTimeNet`."""

    epochs: int = 8
    batch_size: int = 256
    learning_rate: float = 2e-3
    weight_decay: float = 1e-4
    d_model: int = 48
    nhead: int = 4
    num_layers: int = 2
    dropout: float = 0.1
    patience: int = 3
    threads: int = 4
    seed: int = 0
    keys: tuple[str, ...] = ()
    net: Any = None
    snapshot_mean: np.ndarray | None = None
    snapshot_std: np.ndarray | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    name: str = "Neural"

    # -- helpers -----------------------------------------------------------
    def _scale(self, X: np.ndarray) -> np.ndarray:
        mean = self.snapshot_mean if self.snapshot_mean is not None else 0.0
        std = self.snapshot_std if self.snapshot_std is not None else 1.0
        return ((np.asarray(X, dtype=np.float64) - mean) / std).astype(np.float32)

    def _batch(
        self, dataset: OfferRentTimeDataset, X: np.ndarray, rows: np.ndarray
    ) -> tuple[Any, dict[str, Any], Any, dict[str, Any], Any]:
        window = sequence_arrays(dataset, rows)
        cont = torch.from_numpy(np.asarray(window["cont"], dtype=np.float32))
        ids = {
            name: torch.from_numpy(np.asarray(values, dtype=np.int64))
            for name, values in window["ids"].items()
        }
        valid = torch.from_numpy(np.asarray(window["valid"], dtype=bool))
        time_ids = {
            "hour": torch.from_numpy(
                np.asarray(dataset.tehran["tehran_hour"], dtype=np.int64)[rows]
            ),
            "weekday": torch.from_numpy(
                np.asarray(dataset.tehran["tehran_weekday"], dtype=np.int64)[rows]
            ),
            "jalali_day": torch.from_numpy(
                np.asarray(dataset.tehran["jalali_day"], dtype=np.int64)[rows]
            ),
        }
        snapshot = torch.from_numpy(self._scale(np.asarray(X)[rows]))
        return cont, ids, valid, time_ids, snapshot

    # -- training ----------------------------------------------------------
    def fit(
        self,
        dataset: OfferRentTimeDataset,
        X: np.ndarray,
        targets: Mapping[str, np.ndarray],
        train_rows: np.ndarray,
        val_rows: np.ndarray | None = None,
        *,
        sample_weight: np.ndarray | None = None,
        threads: int | None = None,
        seed: int | None = None,
    ) -> "RentTimeNeuralModel":
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for RentTimeNeuralModel")
        self.keys = tuple(targets.keys())
        base_seed = int(seed if seed is not None else self.seed)
        _torch_threads(int(threads if threads is not None else self.threads))
        torch.manual_seed(base_seed)
        rng = np.random.default_rng(base_seed)

        train = np.asarray(train_rows, dtype=np.int64)
        target_matrix = np.column_stack([_as_float(targets[key]) for key in self.keys])
        train = train[np.any(np.isfinite(target_matrix[train]), axis=1)]
        if train.size == 0:
            raise ValueError("no training row with a finite rent-time target")

        matrix = np.asarray(X, dtype=np.float64)
        self.snapshot_mean = np.mean(matrix[train], axis=0)
        self.snapshot_std = np.maximum(np.std(matrix[train], axis=0), 1e-6)

        self.net = OfferRentTimeNet(
            num_horizons=len(self.keys),
            snapshot_dim=matrix.shape[1],
            d_model=self.d_model,
            nhead=self.nhead,
            num_layers=self.num_layers,
            dropout=self.dropout,
        )
        optimizer = torch.optim.AdamW(
            self.net.parameters(),
            lr=float(self.learning_rate),
            weight_decay=float(self.weight_decay),
        )
        weight_all = (
            None
            if sample_weight is None
            else np.asarray(sample_weight, dtype=np.float64).reshape(-1)
        )
        val = None
        if val_rows is not None:
            candidate = np.asarray(val_rows, dtype=np.int64)
            val = candidate[np.any(np.isfinite(target_matrix[candidate]), axis=1)]

        best_state: dict[str, Any] | None = None
        best_val = math.inf
        stale = 0
        for epoch in range(int(self.epochs)):
            self.net.train()
            permutation = rng.permutation(train.size)
            total, seen = 0.0, 0
            for start in range(0, train.size, int(self.batch_size)):
                block = permutation[start : start + int(self.batch_size)]
                rows = train[block]
                cont, ids, valid, time_ids, snapshot = self._batch(
                    dataset, matrix, rows
                )
                prediction = self.net(cont, ids, valid, time_ids, snapshot)
                y = torch.from_numpy(
                    np.nan_to_num(target_matrix[rows], nan=0.0)
                ).float()
                mask = torch.from_numpy(np.isfinite(target_matrix[rows])).float()
                error = F.smooth_l1_loss(prediction, y, reduction="none", beta=1.0)
                # Row weights follow the permutation block they belong to; they are
                # never sliced by the sequential batch offset.
                if weight_all is not None:
                    weights = torch.from_numpy(weight_all[rows]).float().view(-1, 1)
                else:
                    weights = torch.ones_like(mask)
                weighted = mask * weights
                denominator = weighted.sum()
                if float(denominator) <= 0.0:
                    continue
                loss = (error * weighted).sum() / denominator
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(self.net.parameters(), 1.0)
                optimizer.step()
                total += float(loss.detach()) * int(rows.size)
                seen += int(rows.size)
            train_loss = total / max(seen, 1)
            val_loss = None
            if val is not None and val.size:
                val_loss = self._validation_loss(dataset, matrix, val, target_matrix)
                if val_loss is not None and val_loss < best_val:
                    best_val = float(val_loss)
                    best_state = {
                        key: value.detach().clone()
                        for key, value in self.net.state_dict().items()
                    }
                    stale = 0
                else:
                    stale += 1
            self.history.append(
                {"epoch": epoch + 1, "train_loss": train_loss, "val_loss": val_loss}
            )
            if val is not None and stale >= int(self.patience):
                break
        if best_state is not None:
            self.net.load_state_dict(best_state)
        return self

    def _validation_loss(
        self,
        dataset: OfferRentTimeDataset,
        X: np.ndarray,
        rows: np.ndarray,
        target_matrix: np.ndarray,
    ) -> float | None:
        self.net.eval()
        total, seen = 0.0, 0
        with torch.no_grad():
            for start in range(0, rows.size, 512):
                chunk = rows[start : start + 512]
                cont, ids, valid, time_ids, snapshot = self._batch(dataset, X, chunk)
                prediction = self.net(cont, ids, valid, time_ids, snapshot)
                y = torch.from_numpy(
                    np.nan_to_num(target_matrix[chunk], nan=0.0)
                ).float()
                mask = torch.from_numpy(np.isfinite(target_matrix[chunk])).float()
                error = torch.abs(prediction - y) * mask
                denominator = mask.sum()
                if float(denominator) <= 0.0:
                    continue
                total += float(error.sum())
                seen += int(denominator)
        self.net.train()
        return total / seen if seen else None

    # -- inference ---------------------------------------------------------
    def predict(
        self,
        dataset: OfferRentTimeDataset,
        X: np.ndarray,
        rows: np.ndarray | None = None,
        *,
        batch_size: int = 512,
    ) -> np.ndarray:
        if self.net is None:  # pragma: no cover - defensive
            raise RuntimeError("RentTimeNeuralModel.predict called before fit")
        matrix = np.asarray(X, dtype=np.float64)
        index = (
            np.arange(matrix.shape[0], dtype=np.int64)
            if rows is None
            else np.asarray(rows, dtype=np.int64)
        )
        out = np.zeros((index.size, len(self.keys)), dtype=np.float64)
        self.net.eval()
        with torch.no_grad():
            for start in range(0, index.size, int(batch_size)):
                chunk = index[start : start + int(batch_size)]
                cont, ids, valid, time_ids, snapshot = self._batch(
                    dataset, matrix, chunk
                )
                prediction = self.net(cont, ids, valid, time_ids, snapshot)
                out[start : start + chunk.size] = (
                    prediction.detach().cpu().numpy().astype(np.float64)
                )
        return out


# ---------------------------------------------------------------------------
# Arm 3: SmolLM2-135M + LoRA (or an identical-contract deterministic mock)
# ---------------------------------------------------------------------------

MOCK_VOCAB = 4_096


def _hash_token_ids(
    text: str, *, vocab: int = MOCK_VOCAB, max_len: int = MAX_PROMPT_TOKENS
) -> tuple[list[int], int]:
    """Deterministic whitespace tokenizer used by the ``mock`` backend."""

    tokens = text.split()
    ids = [1 + (zlib.crc32(token.encode("utf-8")) % (vocab - 1)) for token in tokens]
    ids = ids[: int(max_len)]
    return ids, len(ids)


class _MockPromptEncoder(nn.Module if _TORCH_AVAILABLE else object):  # type: ignore[misc]
    """Hash-embedding + linear prompt encoder (identical prompt contract)."""

    def __init__(
        self, *, vocab: int = MOCK_VOCAB, dim: int = 48, num_horizons: int = 3
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for the mock prompt encoder")
        super().__init__()
        self.embed = nn.Embedding(int(vocab), int(dim), padding_idx=0)
        self.norm = nn.LayerNorm(int(dim))
        self.fuse = nn.Sequential(
            nn.Linear(2 * int(dim), int(dim)),
            nn.GELU(),
            nn.Dropout(0.05),
        )
        self.head = nn.Linear(int(dim), int(num_horizons))

    def forward(
        self, input_ids: "torch.Tensor", attention_mask: "torch.Tensor"
    ) -> "torch.Tensor":
        mask = attention_mask.float()
        embedded = self.norm(self.embed(input_ids.long()))
        weights = mask.unsqueeze(-1)
        pooled = (embedded * weights).sum(dim=1) / weights.sum(dim=1).clamp_min(1.0)
        lengths = (mask.sum(dim=1).clamp_min(1.0).long() - 1).unsqueeze(1)
        last = embedded.gather(
            1, lengths.unsqueeze(-1).expand(-1, 1, embedded.shape[-1])
        ).squeeze(1)
        return self.head(self.fuse(torch.cat([pooled, last], dim=-1)))


class _SmolLMHead(nn.Module if _TORCH_AVAILABLE else object):  # type: ignore[misc]
    """Pooled last-valid-token linear head on top of a LoRA-adapted SmolLM2."""

    def __init__(self, backbone: Any, hidden_size: int, num_horizons: int) -> None:
        super().__init__()
        self.backbone = backbone
        self.head = nn.Linear(int(hidden_size), int(num_horizons))
        self.dropout = nn.Dropout(0.05)

    def forward(
        self, input_ids: "torch.Tensor", attention_mask: "torch.Tensor"
    ) -> "torch.Tensor":
        output = self.backbone(
            input_ids=input_ids,
            attention_mask=attention_mask,
            output_hidden_states=False,
        )
        hidden = output.last_hidden_state
        lengths = (attention_mask.sum(dim=1).clamp_min(1).long() - 1).unsqueeze(1)
        last = hidden.gather(
            1, lengths.unsqueeze(-1).expand(-1, 1, hidden.shape[-1])
        ).squeeze(1)
        return self.head(self.dropout(last))


@dataclass
class RentTimeLLMModel:
    """Offer-sequence LLM arm: SmolLM2-135M + LoRA, or a fast ``mock`` twin."""

    backend: str = "mock"
    keys: tuple[str, ...] = ()
    max_seq_len: int = MAX_PROMPT_TOKENS
    max_train_samples: int = 4_000
    epochs: int = 2
    batch_size: int = 16
    learning_rate: float = 2e-3
    lora_rank: int = 8
    lora_alpha: int = 16
    lora_dropout: float = 0.05
    cache_dir: Path = DEFAULT_LLM_CACHE_DIR
    model_name: str = DEFAULT_LLM_MODEL
    threads: int = 4
    seed: int = 0
    net: Any = None
    tokenizer: Any = None
    history: list[dict[str, Any]] = field(default_factory=list)
    name: str = "LLM"

    # -- prompt / tokenization --------------------------------------------
    def prompts(
        self,
        dataset: OfferRentTimeDataset,
        rows: Sequence[int] | np.ndarray,
        mining: RentTimeMining | None = None,
    ) -> list[str]:
        return [
            format_offer_sequence_prompt(dataset, int(row), mining)
            for row in np.asarray(rows, dtype=np.int64).reshape(-1).tolist()
        ]

    def _encode(self, prompts: Sequence[str]) -> tuple[np.ndarray, np.ndarray]:
        if self.backend == "mock":
            encoded = [
                _hash_token_ids(text, max_len=int(self.max_seq_len)) for text in prompts
            ]
            width = max((length for _, length in encoded), default=1)
            width = max(min(width, int(self.max_seq_len)), 1)
            ids = np.zeros((len(encoded), width), dtype=np.int64)
            mask = np.zeros((len(encoded), width), dtype=np.int64)
            for row, (tokens, _length) in enumerate(encoded):
                if not tokens:
                    continue
                ids[row, : len(tokens)] = tokens
                mask[row, : len(tokens)] = 1
            return ids, mask
        batch = self.tokenizer(
            list(prompts),
            padding=True,
            truncation=True,
            max_length=int(self.max_seq_len),
            return_tensors="pt",
        )
        return (
            batch["input_ids"].numpy().astype(np.int64),
            batch["attention_mask"].numpy().astype(np.int64),
        )

    # -- model construction ------------------------------------------------
    def _build(self, num_horizons: int) -> Any:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for RentTimeLLMModel")
        if self.backend == "mock":
            return _MockPromptEncoder(num_horizons=int(num_horizons))
        if self.backend != "smollm2":
            raise ValueError(f"unsupported llm_backend: {self.backend}")
        from peft import LoraConfig, get_peft_model
        from transformers import AutoModel, AutoTokenizer

        cache = str(Path(self.cache_dir))
        Path(cache).mkdir(parents=True, exist_ok=True)
        self.tokenizer = AutoTokenizer.from_pretrained(self.model_name, cache_dir=cache)
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        self.tokenizer.padding_side = "right"
        base = AutoModel.from_pretrained(
            self.model_name,
            cache_dir=cache,
            dtype=torch.float32,
        )
        config = LoraConfig(
            r=int(self.lora_rank),
            lora_alpha=int(self.lora_alpha),
            lora_dropout=float(self.lora_dropout),
            bias="none",
            task_type="FEATURE_EXTRACTION",
            target_modules=[
                "q_proj",
                "k_proj",
                "v_proj",
                "o_proj",
                "gate_proj",
                "up_proj",
                "down_proj",
            ],
        )
        adapted = get_peft_model(base, config)
        hidden = int(getattr(adapted.config, "hidden_size", 576))
        return _SmolLMHead(adapted, hidden, int(num_horizons))

    # -- training ----------------------------------------------------------
    def fit(
        self,
        dataset: OfferRentTimeDataset,
        targets: Mapping[str, np.ndarray],
        train_rows: np.ndarray,
        val_rows: np.ndarray | None = None,
        *,
        mining: RentTimeMining | None = None,
        sample_weight: np.ndarray | None = None,
        threads: int | None = None,
        seed: int | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> "RentTimeLLMModel":
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for RentTimeLLMModel")
        self.keys = tuple(targets.keys())
        base_seed = int(seed if seed is not None else self.seed)
        _torch_threads(int(threads if threads is not None else self.threads))
        torch.manual_seed(base_seed)
        rng = np.random.default_rng(base_seed)

        rows = np.sort(np.asarray(train_rows, dtype=np.int64))
        target_matrix = np.column_stack([_as_float(targets[key]) for key in self.keys])
        rows = rows[np.any(np.isfinite(target_matrix[rows]), axis=1)]
        if rows.size == 0:
            raise ValueError("no training row with a finite rent-time target")
        limit = int(max(self.max_train_samples, 1))
        if rows.size > limit:
            picks = np.linspace(0, rows.size - 1, limit).astype(np.int64)
            rows = rows[np.unique(picks)]

        self.net = self._build(len(self.keys))
        trainable = [p for p in self.net.parameters() if p.requires_grad]
        lr = (
            min(float(self.learning_rate), 3e-4)
            if self.backend == "smollm2"
            else float(self.learning_rate)
        )
        decay = 0.01 if self.backend == "smollm2" else 0.0
        loss_beta = 10.0 if self.backend == "smollm2" else 1.0
        optimizer = torch.optim.AdamW(trainable, lr=lr, weight_decay=decay)
        weight_all = (
            None
            if sample_weight is None
            else np.asarray(sample_weight, dtype=np.float64).reshape(-1)
        )
        prompts = self.prompts(dataset, rows, mining)
        input_ids, attention = self._encode(prompts)
        for epoch in range(int(self.epochs)):
            self.net.train()
            permutation = rng.permutation(rows.size)
            total, seen = 0.0, 0
            for start in range(0, rows.size, int(self.batch_size)):
                block = permutation[start : start + int(self.batch_size)]
                chosen = rows[block]
                ids = torch.from_numpy(input_ids[block])
                mask = torch.from_numpy(attention[block])
                prediction = self.net(ids, mask)
                y = torch.from_numpy(
                    np.nan_to_num(target_matrix[chosen], nan=0.0)
                ).float()
                valid = torch.from_numpy(np.isfinite(target_matrix[chosen])).float()
                error = F.smooth_l1_loss(prediction, y, reduction="none", beta=loss_beta)
                # The row weights are indexed by the permutation block itself.
                if weight_all is not None:
                    weights = torch.from_numpy(weight_all[chosen]).float().view(-1, 1)
                else:
                    weights = torch.ones_like(valid)
                weighted = valid * weights
                denominator = weighted.sum()
                if float(denominator) <= 0.0:
                    continue
                loss = (error * weighted).sum() / denominator
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(trainable, 1.0)
                optimizer.step()
                total += float(loss.detach()) * int(chosen.size)
                seen += int(chosen.size)
            train_loss = total / max(seen, 1)
            self.history.append({"epoch": epoch + 1, "train_loss": train_loss})
            if progress is not None:
                progress(
                    f"LLM epoch {epoch + 1}/{int(self.epochs)} train_loss={train_loss:.3f} (n={seen})"
                )
        return self

    # -- inference ---------------------------------------------------------
    def predict(
        self,
        dataset: OfferRentTimeDataset,
        rows: Sequence[int] | np.ndarray,
        *,
        mining: RentTimeMining | None = None,
        batch_size: int | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> np.ndarray:
        if self.net is None:  # pragma: no cover - defensive
            raise RuntimeError("RentTimeLLMModel.predict called before fit")
        index = np.asarray(rows, dtype=np.int64).reshape(-1)
        out = np.zeros((index.size, len(self.keys)), dtype=np.float64)
        step = int(
            batch_size
            if batch_size is not None
            else (max(self.batch_size, 1) if self.backend == "mock" else 64)
        )
        self.net.eval()
        report_every = max(step * 25, 1)
        next_report = report_every
        with torch.inference_mode():
            for start in range(0, index.size, step):
                chunk = index[start : start + step]
                prompts = self.prompts(dataset, chunk, mining)
                input_ids, attention = self._encode(prompts)
                prediction = self.net(
                    torch.from_numpy(input_ids), torch.from_numpy(attention)
                )
                out[start : start + chunk.size] = (
                    prediction.detach().cpu().numpy().astype(np.float64)
                )
                done = min(start + chunk.size, index.size)
                if progress is not None and (done >= next_report or done == index.size):
                    progress(f"LLM inference {done}/{index.size}")
                    next_report += report_every
        return out


# ---------------------------------------------------------------------------
# Causal split, consensus blend and the parallel three-arm runner
# ---------------------------------------------------------------------------


def _simplex_weights(errors: np.ndarray, step: float = 0.05) -> np.ndarray:
    """Nonnegative blend weights summing to one (validation MAE optimum)."""

    matrix = np.asarray(errors, dtype=np.float64)
    n_arms = int(matrix.shape[1])
    if n_arms == 1:
        return np.ones(1, dtype=np.float64)
    levels = max(int(round(1.0 / float(step))), 1)
    best_weight = np.full(n_arms, 1.0 / n_arms, dtype=np.float64)
    best_score = math.inf

    def compositions(total: int, parts: int):
        if parts == 1:
            yield (total,)
            return
        for head in range(total + 1):
            for rest in compositions(total - head, parts - 1):
                yield (head,) + rest

    for combo in compositions(levels, n_arms):
        weight = np.asarray(combo, dtype=np.float64) / float(levels)
        score = float(np.mean(np.abs(matrix @ weight)))
        if score < best_score:
            best_score = score
            best_weight = weight
    return best_weight


def causal_fit_split(
    dataset: OfferRentTimeDataset,
    cutoff_epoch: int,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    *,
    val_fraction: float = 0.2,
) -> dict[str, Any]:
    """Inner fit/validation split, both strictly before ``cutoff - embargo``."""

    rows = np.flatnonzero(dataset.train_mask(int(cutoff_epoch), int(embargo_seconds)))
    if rows.size < 20:
        raise ValueError(
            f"need at least 20 eligible pre-cutoff rows, got {int(rows.size)}"
        )
    n_val = int(max(round(rows.size * float(val_fraction)), 5))
    n_val = min(n_val, rows.size - 10) if rows.size > 15 else max(rows.size // 4, 1)
    val_rows = rows[rows.size - n_val :]
    fit_rows = rows[: rows.size - n_val]
    maturity = np.maximum.reduce(
        [
            np.asarray(dataset.targets[key]["maturity_epoch"], dtype=np.int64)
            for key in dataset.horizons
        ]
    )
    val_start = int(dataset.grid_epoch[val_rows[0]])
    guarded = fit_rows[maturity[fit_rows] <= val_start - int(embargo_seconds)]
    if guarded.size >= 10:
        fit_rows = guarded
    return {
        "fit_rows": np.asarray(fit_rows, dtype=np.int64),
        "val_rows": np.asarray(val_rows, dtype=np.int64),
        "val_start_epoch": int(val_start),
    }


def recency_weights(
    dataset: OfferRentTimeDataset,
    reference_epoch: int,
    *,
    half_life_days: float = 45.0,
) -> np.ndarray:
    """Exponential recency weights per grid row (1.0 at the reference epoch)."""

    grids = np.asarray(dataset.grid_epoch, dtype=np.float64)
    decay = math.log(2.0) / (max(float(half_life_days), 1e-6) * 86_400.0)
    age = np.clip(float(reference_epoch) - grids, 0.0, None)
    return np.exp(-decay * age)


def _jsonable(value: Any) -> Any:
    """Recursively convert numpy scalars / arrays into plain JSON types."""

    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, np.ndarray):
        return [_jsonable(item) for item in value.tolist()]
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def fit_parallel_three_arms(
    dataset: OfferRentTimeDataset,
    *,
    horizons: Sequence[str] | None = None,
    cutoff_days: int = DEFAULT_CUTOFF_DAYS,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    llm_backend: str = "smollm2",
    max_llm_train_samples: int = 4_000,
    max_llm_epochs: int = 2,
    n_jobs: int = 12,
    seed: int = 0,
    neural_epochs: int = 8,
    neural_d_model: int = 48,
    neural_layers: int = 2,
    neural_nhead: int = 4,
    mining_kwargs: Mapping[str, Any] | None = None,
    llm_model_name: str = DEFAULT_LLM_MODEL,
    llm_cache_dir: str | Path = DEFAULT_LLM_CACHE_DIR,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Fit ML + Neural + LLM in parallel, blend, and score the frozen 10 days."""

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    keys = tuple(
        key for key in dataset.horizons if horizons is None or key in set(horizons)
    )
    if not keys:
        raise ValueError("no matching horizon in the dataset")
    started = time.perf_counter()
    grid = np.asarray(dataset.grid_epoch, dtype=np.int64)
    cutoff_epoch = int(grid[-1]) - int(cutoff_days) * 86_400
    embargo = int(embargo_seconds)
    _log(
        f"cutoff_epoch={cutoff_epoch} (last grid {int(grid[-1])}), "
        f"embargo={embargo}s, horizons={','.join(keys)}"
    )

    mining = fit_rent_time_mining(
        dataset,
        cutoff_epoch=cutoff_epoch,
        embargo_seconds=embargo,
        **(dict(mining_kwargs) if mining_kwargs else {}),
    )
    X, feature_names = apply_rent_time_mining(dataset, mining)
    _log(
        f"coded-rent mining done: train_rows={mining.train_rows}, "
        f"features={len(feature_names)}, signatures={mining.meta.get('signatures_total')}"
    )

    split = causal_fit_split(dataset, cutoff_epoch, embargo)
    fit_rows = split["fit_rows"]
    val_rows = split["val_rows"]
    eval_all = np.flatnonzero(grid > cutoff_epoch)
    if eval_all.size == 0:
        raise ValueError("no post-cutoff rows to evaluate")
    targets = {key: np.asarray(dataset.targets[key]["delta_bps"], np.float64) for key in keys}
    weights = recency_weights(dataset, int(split["val_start_epoch"]))
    blend_val_rows = val_rows
    if str(llm_backend) != "mock" and val_rows.size > 1_500:
        picks = np.linspace(0, val_rows.size - 1, 1_500).astype(np.int64)
        blend_val_rows = val_rows[np.unique(picks)]
    predict_rows = np.unique(np.concatenate([blend_val_rows, eval_all]))
    _log(
        f"split: fit={fit_rows.size}, val={val_rows.size} (blend={blend_val_rows.size}), "
        f"eval={eval_all.size}, predict_rows={predict_rows.size}"
    )

    threads_per_arm = max(int(n_jobs) // 3, 1)
    timing: dict[str, float] = {}
    predictions: dict[str, np.ndarray] = {}
    models: dict[str, Any] = {}
    failures: dict[str, str] = {}
    lock_timing: dict[str, float] = {}

    def _run_ml() -> np.ndarray:
        arm = RentTimeMLModel(n_jobs=max(threads_per_arm, 1), seed=seed)
        arm.fit(
            X,
            targets,
            fit_rows,
            val_rows,
            n_jobs=max(threads_per_arm, 1),
            seed=seed,
        )
        models["ML"] = arm
        return arm.predict(X[predict_rows])

    def _run_neural() -> np.ndarray:
        arm = RentTimeNeuralModel(
            epochs=int(neural_epochs),
            d_model=int(neural_d_model),
            num_layers=int(neural_layers),
            nhead=int(neural_nhead),
            threads=max(threads_per_arm, 1),
            seed=seed,
        )
        arm.fit(
            dataset,
            X,
            targets,
            fit_rows,
            val_rows,
            sample_weight=weights,
            threads=max(threads_per_arm, 1),
            seed=seed,
        )
        models["Neural"] = arm
        return arm.predict(dataset, X, predict_rows)

    def _run_llm() -> np.ndarray:
        arm = RentTimeLLMModel(
            backend=str(llm_backend),
            max_train_samples=int(max_llm_train_samples),
            epochs=int(max_llm_epochs),
            threads=max(threads_per_arm, 1),
            seed=seed,
            model_name=str(llm_model_name),
            cache_dir=Path(llm_cache_dir),
        )
        arm.fit(
            dataset,
            targets,
            fit_rows,
            val_rows,
            mining=mining,
            sample_weight=weights,
            threads=max(threads_per_arm, 1),
            seed=seed,
            progress=progress,
        )
        models["LLM"] = arm
        return arm.predict(dataset, predict_rows, mining=mining, progress=progress)

    def _timed(name: str, worker: Callable[[], np.ndarray]) -> None:
        begin = time.perf_counter()
        try:
            predictions[name] = np.asarray(worker(), dtype=np.float64)
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            failures[name] = f"{type(exc).__name__}: {exc}"
            predictions[name] = np.zeros((predict_rows.size, len(keys)))
        lock_timing[name] = time.perf_counter() - begin

    _log(
        f"launching 3 arms in parallel (threads/arm={threads_per_arm}, "
        f"llm_backend={llm_backend})"
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        future_map = {
            pool.submit(_timed, "ML", _run_ml): "ML",
            pool.submit(_timed, "Neural", _run_neural): "Neural",
            pool.submit(_timed, "LLM", _run_llm): "LLM",
        }
        for future in as_completed(future_map):
            name = future_map[future]
            future.result()
            _log(f"{name} arm finished in {lock_timing.get(name, 0.0):.1f}s")
            if name == "Neural":
                _torch_threads(max(int(n_jobs), 1))
    timing.update(lock_timing)
    if failures:
        _log(f"arm failures: {json.dumps(failures, ensure_ascii=False)}")
    _log(
        "arm timings: "
        + ", ".join(f"{name}={timing[name]:.1f}s" for name in ("ML", "Neural", "LLM"))
    )

    # --- strictly validation-fitted nonnegative consensus ------------------
    blend_start = time.perf_counter()
    val_pos = np.searchsorted(predict_rows, blend_val_rows)
    arm_names = ("ML", "Neural", "LLM")
    consensus = np.zeros((predict_rows.size, len(keys)), dtype=np.float64)
    consensus_weights: dict[str, list[float]] = {}
    for j, key in enumerate(keys):
        y_val = targets[key][blend_val_rows]
        stacked_pred = np.column_stack(
            [predictions[name][val_pos, j] for name in arm_names]
        )
        errors = stacked_pred - np.nan_to_num(y_val, nan=0.0)[:, None]
        usable = np.isfinite(y_val) & np.all(np.isfinite(errors), axis=1)
        weight = (
            _simplex_weights(errors[usable])
            if int(np.count_nonzero(usable)) >= 5
            else np.full(len(arm_names), 1.0 / len(arm_names))
        )
        consensus_weights[key] = [float(value) for value in weight]
        stacked_all = np.column_stack(
            [predictions[name][:, j] for name in arm_names]
        )
        consensus[:, j] = stacked_all @ weight
    predictions["Consensus"] = consensus
    timing["Consensus"] = time.perf_counter() - blend_start
    _log(f"consensus weights: {json.dumps(consensus_weights)}")

    # --- frozen post-cutoff evaluation on the identical timeline -----------
    hour = np.asarray(dataset.tehran["tehran_hour"], dtype=np.int64)
    weekday = np.asarray(dataset.tehran["tehran_weekday"], dtype=np.int64)
    jalali_day = np.asarray(dataset.tehran["jalali_day"], dtype=np.int64)
    jalali_text = dataset.tehran["jalali_date"]
    time_text = dataset.tehran["tehran_time"]
    spot_bubble = np.asarray(dataset.spot_bubble_bps, dtype=np.float64)
    parity = np.asarray(dataset.parity_toman, dtype=np.float64)

    metrics: dict[str, Any] = {}
    series: dict[str, Any] = {}
    for j, key in enumerate(keys):
        target = targets[key]
        price_target = np.asarray(dataset.targets[key]["price_toman"], dtype=np.float64)
        tgt_epoch = np.asarray(dataset.targets[key]["target_epoch"], dtype=np.int64)
        eval_rows = eval_all[np.isfinite(target[eval_all])]
        if eval_rows.size == 0:
            metrics[key] = {}
            continue
        nonoverlap = nonoverlapping_indices(grid, tgt_epoch, eval_rows)
        pos = np.searchsorted(predict_rows, eval_rows)
        pos_no = np.searchsorted(predict_rows, nonoverlap)
        block: dict[str, Any] = {}
        for name in ARMS:
            arm_block = arm_metrics(
                target[nonoverlap],
                predictions[name][pos_no, j],
                spot_bubble[nonoverlap],
                parity[nonoverlap],
                price_target[nonoverlap],
            )
            arm_block["n_eval_all"] = int(eval_rows.size)
            arm_block["mae_bps_all"] = float(
                np.mean(np.abs(predictions[name][pos, j] - target[eval_rows]))
            )
            block[name] = arm_block
        metrics[key] = block

        date_codes, date_list = _codes(jalali_text[eval_rows])
        time_codes, time_list = _codes(time_text[eval_rows])
        rent_tokens = [
            (rent_signature_tokens(dataset, int(row), mining, limit=1) or ["-"])[0]
            for row in eval_rows.tolist()
        ]
        rent_codes, rent_list = _codes(np.asarray(rent_tokens, dtype=object))
        points = []
        for k, row in enumerate(eval_rows.tolist()):
            points.append(
                [
                    int(grid[row]),
                    int(date_codes[k]),
                    int(time_codes[k]),
                    int(weekday[row]),
                    int(hour[row]),
                    int(jalali_day[row]),
                    round(float(target[row]), 4),
                    round(float(spot_bubble[row]), 4),
                    round(float(parity[row]), 2),
                    round(float(price_target[row]), 2),
                    round(float(predictions["ML"][pos[k], j]), 4),
                    round(float(predictions["Neural"][pos[k], j]), 4),
                    round(float(predictions["LLM"][pos[k], j]), 4),
                    round(float(predictions["Consensus"][pos[k], j]), 4),
                    int(rent_codes[k]),
                ]
            )
        series[key] = {
            "minutes": int(dataset.targets[key]["minutes"][0]),
            "dates": list(date_list),
            "times": list(time_list),
            "rents": list(rent_list),
            "points": points,
        }
        _log(
            f"{key}: eval={int(eval_rows.size)} nonoverlap={int(nonoverlap.size)} "
            f"mae_bps(cons)={block['Consensus']['mae_bps']:.3f}"
        )

    # --- discovered coded-rent fingerprints: train vs 10-day OOS -----------
    fingerprints = _coded_rent_fingerprints(
        dataset, mining, targets, eval_all, keys
    )
    tehran_effects = _tehran_time_effects(
        dataset,
        targets,
        eval_all,
        keys,
        cutoff_epoch=cutoff_epoch,
        embargo_seconds=embargo,
    )

    timing["total"] = time.perf_counter() - started
    result = {
        "generated_at_epoch": int(time.time()),
        "study": "offer-rent-time-10d",
        "cutoff_epoch": cutoff_epoch,
        "cutoff_days": int(cutoff_days),
        "embargo_seconds": embargo,
        "last_grid_epoch": int(grid[-1]),
        "horizons": list(keys),
        "horizon_minutes": {
            key: int(dataset.targets[key]["minutes"][0]) for key in keys
        },
        "llm_backend": str(llm_backend),
        "feature_names": list(feature_names),
        "feature_count": len(feature_names),
        "consensus_weights": consensus_weights,
        "timing_seconds": timing,
        "arm_failures": failures,
        "metrics": metrics,
        "series": series,
        "coded_rent_fingerprints": fingerprints,
        "tehran_time_effects": tehran_effects,
        "mining": mining.as_summary(),
        "dataset": {
            "rows": int(dataset.n_rows),
            "features": len(feature_names),
            "sequence_len": int(dataset.sequence_len),
            "step_minutes": int(dataset.step_minutes),
            "split": {
                "fit_rows": int(fit_rows.size),
                "val_rows": int(val_rows.size),
                "eval_rows": int(eval_all.size),
            },
            "offers": dict(dataset.stream.meta),
            "grid": dict(dataset.meta),
        },
        "diagnostics": {
            "ml": getattr(models.get("ML"), "diagnostics", {}),
            "neural": getattr(models.get("Neural"), "history", []),
            "llm": getattr(models.get("LLM"), "history", []),
        },
    }
    _log(f"total wall clock {timing['total']:.1f}s")
    return _jsonable(result)


def _codes(values: Any) -> tuple[np.ndarray, list[str]]:
    """Map an object array of labels to integer codes plus a legend list."""

    arr = np.asarray(values, dtype=object).reshape(-1)
    texts = np.asarray([str(item) for item in arr.tolist()], dtype=object)
    unique, inverse = np.unique(texts, return_inverse=True)
    return np.asarray(inverse, dtype=np.int64), [str(item) for item in unique.tolist()]


def _coded_rent_fingerprints(
    dataset: OfferRentTimeDataset,
    mining: RentTimeMining,
    targets: Mapping[str, np.ndarray],
    eval_all: np.ndarray,
    keys: Sequence[str],
    *,
    top: int = 18,
) -> list[dict[str, Any]]:
    """Top mined coded-rent fingerprints scored on the frozen 10-day window."""

    stream = dataset.stream
    last = np.asarray(dataset.last_offer_index, dtype=np.int64)
    parity = np.asarray(dataset.parity_toman, dtype=np.float64)
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for signature in mining.top_signatures:
        token = (str(signature["mod"]), int(signature["value"]), str(signature["horizon"]))
        if token in seen or signature["horizon"] not in set(keys):
            continue
        seen.add(token)
        if len(entries) >= int(top):
            break
        key = str(signature["horizon"])
        target = np.asarray(targets[key], dtype=np.float64)
        values = np.asarray(stream.rent_mods[signature["mod"]], dtype=np.int64)[last]
        eval_rows = eval_all[np.isfinite(target[eval_all])]
        selected = eval_rows[values[eval_rows] == int(signature["value"])]
        oos_mean = None
        oos_hit = None
        oos_support = int(selected.size)
        oos_toman = None
        if selected.size:
            observed = target[selected]
            oos_mean = float(np.mean(observed))
            direction = 1.0 if signature["mean_bps"] > 0.0 else -1.0
            hits = np.sign(observed) == direction
            oos_hit = float(np.count_nonzero(hits) / observed.size)
            finite_parity = parity[selected][np.isfinite(parity[selected])]
            if finite_parity.size:
                oos_toman = float(np.mean(finite_parity) * math.expm1(oos_mean / BPS))
        entries.append(
            {
                "mod": signature["mod"],
                "modulus": int(signature["modulus"]),
                "horizon": key,
                "value": int(signature["value"]),
                "sign": signature["sign"],
                "mean_bps_train": float(signature["mean_bps"]),
                "hit_rate_train": float(signature["hit_rate"]),
                "support_train": int(signature["support"]),
                "mean_bps_oos": oos_mean,
                "hit_rate_oos": oos_hit,
                "support_oos": oos_support,
                "shift_toman_oos": oos_toman,
            }
        )
    return entries


def _tehran_time_effects(
    dataset: OfferRentTimeDataset,
    targets: Mapping[str, np.ndarray],
    eval_all: np.ndarray,
    keys: Sequence[str],
    *,
    cutoff_epoch: int,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    profile_key: str = "H60",
) -> dict[str, Any]:
    """Tehran hour / weekday / Jalali day-of-month profiles: train vs OOS."""

    if not keys:
        return {}
    key = profile_key if profile_key in set(keys) else keys[0]
    target = np.asarray(targets[key], dtype=np.float64)
    cutoff = int(cutoff_epoch)
    hour = np.asarray(dataset.tehran["tehran_hour"], dtype=np.int64)
    weekday = np.asarray(dataset.tehran["tehran_weekday"], dtype=np.int64)
    jalali_day = np.asarray(dataset.tehran["jalali_day"], dtype=np.int64)
    train_rows = np.flatnonzero(
        dataset.train_mask(cutoff, int(embargo_seconds), horizon=key)
        & np.isfinite(target)
    )
    oos_rows = eval_all[np.isfinite(target[eval_all])]
    profiles: dict[str, Any] = {"horizon": key}
    for family, keys_array, size in (
        ("tehran_hour", hour, 24),
        ("tehran_weekday", weekday, 7),
        ("jalali_day", jalali_day, 32),
    ):
        rows: list[dict[str, Any]] = []
        for value in range(int(size)):
            train_sel = train_rows[keys_array[train_rows] == value]
            oos_sel = oos_rows[keys_array[oos_rows] == value]
            rows.append(
                {
                    "key": int(value),
                    "n_train": int(train_sel.size),
                    "n_oos": int(oos_sel.size),
                    "mean_bps_train": float(np.mean(target[train_sel]))
                    if train_sel.size
                    else None,
                    "mean_bps_oos": float(np.mean(target[oos_sel]))
                    if oos_sel.size
                    else None,
                }
            )
        profiles[family] = rows
    return profiles
