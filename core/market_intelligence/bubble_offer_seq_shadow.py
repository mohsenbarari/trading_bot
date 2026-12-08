"""Isolated Direct Offer-Sequence Neural Shadow Model for Abshodeh bubble changes.

This module is a *pure research shadow*: it never touches ``apps/``, the live
Shadow bundles, the systemd units, or any production database.  It predicts the
future Abshodeh bubble change **directly from the chronological raw offer stream**
(``EventTape``) instead of the 5-minute bar aggregates, and evaluates itself on the
10-day frozen-cutoff benchmark head-to-head against Stationary Bubble V2
(``fit_lightgbm_l1`` + ``compute_stationary_bubble_features``).

Design contract
---------------
* **Strictly causal windows.**  :func:`extract_causal_offer_windows` only accepts
  offers with ``effective_known_epoch <= bar_end_epoch`` (the exact live
  knowledge clock), keeps the last ``seq_len`` eligible offers, re-sorts them by
  true arrival ``(occurred_epoch, source_sequence)``, and right-aligns the block so
  the final slot is always the freshest offer known at bar ``t``.
* **Pad safety.**  Padded slots carry ``PAD_SUBMARKET_ID`` / ``PAD_EVENT_ID`` /
  ``valid_mask=False``.  The network never feeds an all-``True`` padding mask to
  PyTorch attention (that softmax is ``NaN``), and pooled/conv paths are masked.
* **No target leakage.**  Every learned arm is fit only on rows whose label
  *matures* and *target bar* both land on or before the frozen cutoff.
* **Head-to-head.**  Five strategies are scored on the identical evaluation slice:
  ``zero_change``, ``bubble_v2_lgbm``, ``offer_seq_pure``, ``offer_seq_hybrid`` and
  ``v2_plus_offer_seq`` (validation-fitted convex blend per horizon/session).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
import warnings

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    HorizonLabels,
    horizon_spec,
    label_trading_time_horizons,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_lab_shadow import SHADOW_PASS_HORIZONS
from core.market_intelligence.bubble_lab_tape import (
    TARGET_SUBMARKET,
    EventTape,
    LabBarDataset,
)
from core.market_intelligence.bubble_ta_finetune_v2 import (
    build_clean_tape_and_dataset,
    compute_stationary_bubble_features,
    fit_lightgbm_l1,
)

try:  # pragma: no cover - torch is optional at import time, required at runtime
    import torch
    import torch.nn as nn
    from torch.nn import functional as F

    _TORCH_AVAILABLE = True
except ImportError:  # pragma: no cover - defensive for non-lab interpreters
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    _TORCH_AVAILABLE = False

# ``SHADOW_HORIZONS`` is the canonical 7-horizon Shadow ladder.  The lab keeps the
# single source of truth in ``bubble_lab_shadow.SHADOW_PASS_HORIZONS`` (identical
# ladder: 30m, 45m, 60m, 90m, 120m, 240m, 300m).
SHADOW_HORIZONS: tuple[str, ...] = tuple(SHADOW_PASS_HORIZONS)

DEFAULT_OFFER_SEQ_LEN = 128
N_OFFER_CONT_CHANNELS = 18
PAD_SUBMARKET_ID = 7
PAD_EVENT_ID = 32
SUBMARKET_VOCAB = 8
EVENT_VOCAB = 33
STRATEGIES: tuple[str, ...] = (
    "zero_change",
    "bubble_v2_lgbm",
    "offer_seq_pure",
    "offer_seq_hybrid",
    "v2_plus_offer_seq",
)
DEFAULT_THRESHOLD_BPS = 5.0
DEFAULT_TEST_DAYS = 10
DEFAULT_EMBARGO_SECONDS = 18_000
MIN_EMBARGO_SECONDS = 18_000
BLEND_WEIGHT_STEP = 0.1


# ---------------------------------------------------------------------------
# Strictly causal direct offer-sequence window extraction
# ---------------------------------------------------------------------------


def _log_return_channel(values: np.ndarray, divisor: float) -> np.ndarray:
    """``clip(10000*log(v[k]/v[k-1]), -150, 150)/divisor`` with zero fallback."""

    v = np.asarray(values, dtype=np.float64)
    out = np.zeros(max(v.size - 1, 0), dtype=np.float64)
    if out.size == 0:
        return out
    ok = np.isfinite(v[1:]) & np.isfinite(v[:-1]) & (v[1:] > 0.0) & (v[:-1] > 0.0)
    if np.any(ok):
        returns = BPS * np.log(v[1:][ok] / v[:-1][ok])
        out[ok] = np.clip(returns, -150.0, 150.0) / float(divisor)
    return out


def _flag_channels(flags: np.ndarray) -> np.ndarray:
    """``(m, 8)`` bit matrix of the eight microstructure event flags."""

    bits = np.asarray(flags, dtype=np.int64).reshape(-1, 1)
    shifts = np.arange(8, dtype=np.int64).reshape(1, -1)
    return ((bits >> shifts) & 1).astype(np.float32)


def extract_causal_offer_windows(
    tape: EventTape,
    bar_end_epochs: np.ndarray,
    bar_bubbles_bps: np.ndarray,
    *,
    seq_len: int = DEFAULT_OFFER_SEQ_LEN,
) -> dict[str, np.ndarray]:
    """Right-aligned, strictly causal raw-offer windows for every 5m bar.

    For bar ``i`` at ``t = bar_end_epochs[i]`` the window holds the last
    ``seq_len`` offers that were **already known** at ``t``
    (``effective_known_epoch <= t``) and pass ``is_ml_spot_eligible``.  The block
    is re-sorted by true arrival ``(occurred_epoch, source_sequence)`` and placed
    flush right, so slot ``seq_len - 1`` is always the freshest known offer and the
    leading ``0 : seq_len - m`` slots stay padding.

    Returns ``{"cont", "submarket_ids", "event_ids", "valid_mask",
    "bar_end_epoch"}``.
    """

    length = int(seq_len)
    epochs = np.asarray(bar_end_epochs, dtype=np.float64).reshape(-1)
    bubbles = np.asarray(bar_bubbles_bps, dtype=np.float64).reshape(-1)
    if epochs.shape != bubbles.shape:
        raise ValueError("bar_end_epochs and bar_bubbles_bps must be aligned 1-D arrays")
    n = int(epochs.size)

    width = max(length, 0)
    cont = np.zeros((n, width, N_OFFER_CONT_CHANNELS), dtype=np.float32)
    submarket_ids = np.full((n, width), PAD_SUBMARKET_ID, dtype=np.int64)
    event_ids = np.full((n, width), PAD_EVENT_ID, dtype=np.int64)
    valid_mask = np.zeros((n, width), dtype=bool)
    windows: dict[str, np.ndarray] = {
        "cont": cont,
        "submarket_ids": submarket_ids,
        "event_ids": event_ids,
        "valid_mask": valid_mask,
        "bar_end_epoch": np.asarray(epochs, dtype=np.int64),
    }
    if n == 0 or length <= 0 or len(tape) == 0:
        return windows

    # --- vectorized causal preparation on the tape (known order) -----------
    known_order = np.asarray(tape.known_order, dtype=np.int64)
    if known_order.size != len(tape):
        known_order = np.argsort(
            np.asarray(tape.effective_known_epoch, dtype=np.float64), kind="mergesort"
        ).astype(np.int64)
    known_order = np.asarray(known_order, dtype=np.int64)
    elig_in_known = np.asarray(tape.is_ml_spot_eligible[known_order], dtype=bool)
    known_eff = np.ascontiguousarray(
        np.asarray(tape.effective_known_epoch[known_order], dtype=np.float64)
    )
    elig_pos = np.flatnonzero(elig_in_known)
    if elig_pos.size == 0:
        return windows
    elig_prefix = np.concatenate([[0], np.cumsum(elig_in_known)]).astype(np.int64)
    elig_orig = np.asarray(known_order[elig_pos], dtype=np.int64)

    e_occ = np.ascontiguousarray(np.asarray(tape.occurred_epoch[elig_orig], np.float64))
    e_eff = np.ascontiguousarray(
        np.asarray(tape.effective_known_epoch[elig_orig], np.float64)
    )
    e_seq = np.ascontiguousarray(np.asarray(tape.source_sequence[elig_orig], np.int64))
    e_sub = np.ascontiguousarray(np.asarray(tape.submarket_code[elig_orig], np.int64))
    e_side = np.ascontiguousarray(np.asarray(tape.side_sign[elig_orig], np.float64))
    e_price = np.ascontiguousarray(
        np.asarray(tape.clean_price_toman[elig_orig], np.float64)
    )
    e_qty = np.ascontiguousarray(np.asarray(tape.quantity[elig_orig], np.float64))
    e_code = np.ascontiguousarray(np.asarray(tape.event_code[elig_orig], np.int64))
    e_flags = np.ascontiguousarray(np.asarray(tape.event_flags[elig_orig], np.int64))
    e_bub = np.ascontiguousarray(
        np.asarray(tape.offer_bubble_bps[elig_orig], np.float64)
    )
    e_par = np.ascontiguousarray(np.asarray(tape.parity_toman[elig_orig], np.float64))

    for i in range(n):
        t = float(epochs[i])
        bar_bub = float(bubbles[i]) if math.isfinite(float(bubbles[i])) else 0.0
        hi_known = int(np.searchsorted(known_eff, t, side="right"))
        stop_pos = int(elig_prefix[hi_known])
        if stop_pos <= 0:
            continue
        start_pos = max(0, stop_pos - length)
        m = stop_pos - start_pos
        sl = slice(start_pos, stop_pos)
        occ = e_occ[sl]
        # Recency order inside the window must follow true offer arrival.
        order = np.lexsort((e_seq[sl], e_eff[sl], occ))
        occ = occ[order]
        sub = e_sub[sl][order]
        side = e_side[sl][order]
        price = e_price[sl][order]
        qty = e_qty[sl][order]
        code = e_code[sl][order]
        flags = e_flags[sl][order]
        bub = e_bub[sl][order]
        par = e_par[sl][order]

        feats = np.zeros((m, N_OFFER_CONT_CHANNELS), dtype=np.float64)
        if m > 1:
            gaps = np.clip(occ[1:] - occ[:-1], 0.0, 3_600.0)
            feats[1:, 0] = np.log1p(gaps)
        feats[:, 1] = np.log1p(np.clip(t - occ, 0.0, 14_400.0))
        bub_safe = np.where(np.isfinite(bub), bub, bar_bub)
        feats[:, 2] = np.clip(bub_safe - bar_bub, -250.0, 250.0) / 50.0
        if m > 1:
            feats[1:, 3] = _log_return_channel(price, 25.0)
            feats[1:, 4] = _log_return_channel(par, 25.0)
            feats[1:, 5] = np.clip(bub[1:] - bub[:-1], -150.0, 150.0) / 25.0
        side_clip = np.clip(side, -1.0, 1.0)
        qty_clip = np.clip(
            np.nan_to_num(qty, nan=0.0, posinf=0.0, neginf=0.0), 0.0, 500.0
        )
        qty_log = np.log1p(qty_clip)
        feats[:, 6] = side_clip
        feats[:, 7] = side_clip * qty_log
        feats[:, 8] = qty_log
        feats[:, 9] = (np.asarray(sub, dtype=np.int64) == TARGET_SUBMARKET).astype(
            np.float64
        )
        feats[:, 10:N_OFFER_CONT_CHANNELS] = _flag_channels(flags)

        offset = length - m
        cont[i, offset:, :] = np.nan_to_num(feats, nan=0.0, posinf=0.0, neginf=0.0)
        submarket_ids[i, offset:] = np.clip(
            np.asarray(sub, dtype=np.int64), 0, PAD_SUBMARKET_ID - 1
        )
        event_ids[i, offset:] = np.clip(
            np.asarray(code, dtype=np.int64), 0, PAD_EVENT_ID - 1
        )
        valid_mask[i, offset:] = True
    return windows


# ---------------------------------------------------------------------------
# PyTorch neural network: causal multi-scale conv + pre-norm transformer
# ---------------------------------------------------------------------------

_TorchModuleBase = nn.Module if _TORCH_AVAILABLE else object


class OfferSequenceAttentionNet(_TorchModuleBase):  # type: ignore[misc]
    """Multi-horizon bubble-change regressor over right-aligned offer windows.

    Architecture: padded-safe embeddings -> input projection -> causal
    depthwise-separable multi-scale conv residual block -> pre-norm causal
    Transformer encoder -> attention pooling (2 learned queries) + last valid
    token -> optional macro/clock context -> regime-aware intraday/overnight head.
    """

    def __init__(
        self,
        *,
        num_horizons: int,
        context_dim: int = 0,
        d_model: int = 64,
        nhead: int = 4,
        num_layers: int = 2,
        dropout: float = 0.15,
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for OfferSequenceAttentionNet")
        super().__init__()
        self.num_horizons = int(num_horizons)
        self.context_dim = max(int(context_dim), 0)
        self.d_model = int(d_model)
        self.nhead = int(nhead)
        self.num_layers = int(num_layers)
        self.dropout_p = float(dropout)

        self.submarket_embed = nn.Embedding(
            SUBMARKET_VOCAB, 8, padding_idx=PAD_SUBMARKET_ID
        )
        self.event_embed = nn.Embedding(EVENT_VOCAB, 12, padding_idx=PAD_EVENT_ID)

        in_dim = N_OFFER_CONT_CHANNELS + 8 + 12
        self.input_proj = nn.Linear(in_dim, self.d_model)
        self.input_norm = nn.LayerNorm(self.d_model)
        self.input_act = nn.GELU()
        self.input_dropout = nn.Dropout(self.dropout_p)

        self.conv3 = nn.Conv1d(
            self.d_model, self.d_model, kernel_size=3, groups=self.d_model
        )
        self.conv7 = nn.Conv1d(
            self.d_model, self.d_model, kernel_size=7, groups=self.d_model
        )
        self.conv_mix = nn.Sequential(
            nn.Linear(2 * self.d_model, self.d_model),
            nn.GELU(),
            nn.Dropout(self.dropout_p),
        )
        self.conv_norm = nn.LayerNorm(self.d_model)

        layer = nn.TransformerEncoderLayer(
            d_model=self.d_model,
            nhead=self.nhead,
            dim_feedforward=2 * self.d_model,
            dropout=self.dropout_p,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(
            layer, num_layers=self.num_layers, enable_nested_tensor=False
        )

        self.pool_proj = nn.Linear(self.d_model, 2)
        self.pool_fuse = nn.Sequential(
            nn.Linear(3 * self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
        )

        rep_dim = self.d_model
        self.context_proj = None
        if self.context_dim > 0:
            self.context_proj = nn.Sequential(
                nn.Linear(self.context_dim, 32),
                nn.LayerNorm(32),
                nn.GELU(),
                nn.Dropout(self.dropout_p),
            )
            rep_dim = self.d_model + 32

        self.head_intra = nn.Linear(rep_dim, self.num_horizons)
        self.head_over = nn.Linear(rep_dim, self.num_horizons)

    # -- helpers ---------------------------------------------------------
    def _causal_conv_block(self, x: "torch.Tensor") -> "torch.Tensor":
        """Multi-scale depthwise causal conv residual block."""

        h = x.transpose(1, 2)
        wide3 = self.conv3(F.pad(h, (2, 0)))
        wide7 = self.conv7(F.pad(h, (6, 0)))
        mixed = self.conv_mix(torch.cat([wide3, wide7], dim=1).transpose(1, 2))
        return self.conv_norm(x + mixed)

    def forward(
        self,
        cont: "torch.Tensor",
        submarket_ids: "torch.Tensor",
        event_ids: "torch.Tensor",
        valid_mask: "torch.Tensor",
        context: "torch.Tensor" | None = None,
        overnight_flags: "torch.Tensor" | None = None,
    ) -> "torch.Tensor":
        cont = cont.float()
        sub = torch.clamp(submarket_ids.long(), 0, PAD_SUBMARKET_ID)
        evt = torch.clamp(event_ids.long(), 0, PAD_EVENT_ID)
        valid = valid_mask.bool()

        x = torch.cat([cont, self.submarket_embed(sub), self.event_embed(evt)], dim=-1)
        x = self.input_dropout(self.input_act(self.input_norm(self.input_proj(x))))
        # Padding is zeroed *before* the causal conv so left-padded slots can never
        # leak into real offers through the multi-scale receptive field.
        pad_3d = ~valid.unsqueeze(-1)
        x = x.masked_fill(pad_3d, 0.0)
        x = self._causal_conv_block(x).masked_fill(pad_3d, 0.0)

        has_any = valid.any(dim=1)
        bsz, seq_len = x.shape[0], x.shape[1]
        # Build explicit (B * nhead, L, L) causal + key-padding mask where every
        # query i can always attend to at least j == i (prevents all-masked rows
        # in the left-padded prefix from producing NaN in Transformer softmax).
        causal = torch.tril(
            torch.ones(seq_len, seq_len, device=x.device, dtype=torch.bool)
        )
        eye = torch.eye(seq_len, device=x.device, dtype=torch.bool).unsqueeze(0)
        key_ok = valid.unsqueeze(1) | eye
        block = ~(causal.unsqueeze(0) & key_ok)
        block_mh = (
            block.unsqueeze(1)
            .expand(bsz, self.nhead, seq_len, seq_len)
            .reshape(bsz * self.nhead, seq_len, seq_len)
        )
        h = self.encoder(x, mask=block_mh)
        h = h.masked_fill(pad_3d, 0.0)

        safe_valid = valid.clone()
        if torch.any(~has_any):
            safe_valid[~has_any, -1] = True
        logits = self.pool_proj(h).masked_fill(~safe_valid.unsqueeze(-1), -1e4)
        weights = torch.softmax(logits, dim=1) * has_any.float().view(-1, 1, 1)
        pooled = torch.einsum("blk,bld->bkd", weights, h).flatten(1)
        # Right-aligned windows make the final slot the freshest known offer.
        last_tok = h[:, -1, :]
        rep = self.pool_fuse(torch.cat([pooled, last_tok], dim=-1))

        if self.context_proj is not None:
            if context is None:
                ctx = rep.new_zeros((rep.shape[0], self.context_dim))
            else:
                ctx = context.float()
                if ctx.shape[1] != self.context_dim:
                    ctx = ctx[:, : self.context_dim]
                if ctx.shape[1] < self.context_dim:
                    pad = rep.new_zeros((rep.shape[0], self.context_dim - ctx.shape[1]))
                    ctx = torch.cat([ctx, pad], dim=-1)
            rep = torch.cat([rep, self.context_proj(ctx)], dim=-1)

        intra = self.head_intra(rep)
        if overnight_flags is None:
            return intra
        over = self.head_over(rep)
        flags = overnight_flags.float().view(-1, self.num_horizons)
        return (1.0 - flags) * intra + flags * over


# ---------------------------------------------------------------------------
# Training / inference helpers
# ---------------------------------------------------------------------------


def _as_target_matrix(
    values: Mapping[str, np.ndarray] | np.ndarray | None,
    horizons: tuple[str, ...],
    n: int,
) -> np.ndarray:
    """``(N, H)`` float target matrix (``nan`` where a horizon is missing)."""

    out = np.full((n, len(horizons)), np.nan, dtype=np.float64)
    if values is None or n == 0 or not horizons:
        return out
    if isinstance(values, Mapping):
        for j, horizon in enumerate(horizons):
            vec = values.get(horizon)
            if vec is None:
                continue
            arr = np.asarray(vec, dtype=np.float64).reshape(-1)
            width = min(n, arr.size)
            if width:
                out[:width, j] = arr[:width]
        return out
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    rows = min(n, arr.shape[0])
    cols = min(len(horizons), arr.shape[1])
    if rows and cols:
        out[:rows, :cols] = arr[:rows, :cols]
    return out


def _as_overnight_matrix(
    values: Mapping[str, np.ndarray] | np.ndarray | None,
    horizons: tuple[str, ...],
    n: int,
) -> np.ndarray:
    """``(N, H)`` boolean ``crosses_overnight`` matrix."""

    out = np.zeros((n, len(horizons)), dtype=bool)
    if values is None or n == 0 or not horizons:
        return out
    if isinstance(values, Mapping):
        for j, horizon in enumerate(horizons):
            vec = values.get(horizon)
            if vec is None:
                continue
            arr = np.asarray(vec, dtype=bool).reshape(-1)
            width = min(n, arr.size)
            if width:
                out[:width, j] = arr[:width]
        return out
    arr = np.asarray(values, dtype=bool)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    rows = min(n, arr.shape[0])
    cols = min(len(horizons), arr.shape[1])
    if rows and cols:
        out[:rows, :cols] = arr[:rows, :cols]
    return out


def _robust_context_stats(
    context_X: np.ndarray, train_idx: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly training-fold median/std used to standardize the context block."""

    raw = np.asarray(context_X, dtype=np.float64)
    if raw.ndim == 1:
        raw = raw.reshape(-1, 1)
    if train_idx.size == 0 or raw.size == 0:
        width = raw.shape[1] if raw.ndim == 2 else 0
        return np.zeros(width, dtype=np.float64), np.ones(width, dtype=np.float64)
    subset = raw[np.asarray(train_idx, dtype=np.int64)]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        center = np.nanmedian(subset, axis=0)
        spread = np.nanstd(subset, axis=0)
    center = np.where(np.isfinite(center), center, 0.0)
    spread = np.where(np.isfinite(spread), spread, 0.0)
    return center.astype(np.float64), np.maximum(spread, 1e-3).astype(np.float64)


def _standardize_context(
    context_X: np.ndarray | None, center: np.ndarray, scale: np.ndarray
) -> np.ndarray | None:
    """Apply the frozen training-fold scaler with clipped robust output."""

    if context_X is None:
        return None
    raw = np.asarray(context_X, dtype=np.float64)
    if raw.ndim == 1:
        raw = raw.reshape(-1, 1)
    center = np.asarray(center, dtype=np.float64).reshape(-1)
    scale = np.asarray(scale, dtype=np.float64).reshape(-1)
    if center.size != raw.shape[1] or scale.size != raw.shape[1]:
        width = min(center.size, raw.shape[1])
        center = center[:width]
        scale = scale[:width]
        raw = raw[:, :width]
    scaled = (raw - center) / np.maximum(scale, 1e-6)
    scaled = np.nan_to_num(scaled, nan=0.0, posinf=0.0, neginf=0.0)
    return np.clip(scaled, -8.0, 8.0).astype(np.float32)


def _window_batch_tensors(
    windows: Mapping[str, np.ndarray],
    ctx_all: np.ndarray | None,
    ov_mat: np.ndarray,
    rows: np.ndarray,
) -> tuple[Any, Any, Any, Any, Any, Any]:
    """Materialize one batch of tensors directly from the numpy windows."""

    cont_t = torch.as_tensor(
        np.ascontiguousarray(windows["cont"][rows]), dtype=torch.float32
    )
    sub_t = torch.as_tensor(
        np.ascontiguousarray(windows["submarket_ids"][rows]), dtype=torch.long
    )
    evt_t = torch.as_tensor(
        np.ascontiguousarray(windows["event_ids"][rows]), dtype=torch.long
    )
    mask_t = torch.as_tensor(
        np.ascontiguousarray(windows["valid_mask"][rows]), dtype=torch.bool
    )
    ctx_t = None
    if ctx_all is not None:
        ctx_t = torch.as_tensor(
            np.ascontiguousarray(ctx_all[rows]), dtype=torch.float32
        )
    ov_t = torch.as_tensor(np.ascontiguousarray(ov_mat[rows]), dtype=torch.float32)
    return cont_t, sub_t, evt_t, mask_t, ctx_t, ov_t


def _run_model_bps(
    model: Any,
    windows: Mapping[str, np.ndarray],
    ctx_all: np.ndarray | None,
    ov_mat: np.ndarray,
    rows: np.ndarray,
    *,
    batch_size: int = 256,
) -> np.ndarray:
    """Batched ``eval()`` inference returning ``(len(rows), H)`` bps values."""

    width = int(np.asarray(ov_mat).shape[1])
    out = np.zeros((int(rows.size), width), dtype=np.float64)
    if rows.size == 0 or width == 0:
        return out
    was_training = bool(getattr(model, "training", False))
    model.eval()
    step = max(int(batch_size), 1)
    with torch.no_grad():
        for start in range(0, rows.size, step):
            block = rows[start : start + step]
            tensors = _window_batch_tensors(windows, ctx_all, ov_mat, block)
            pred = model(
                tensors[0],
                tensors[1],
                tensors[2],
                tensors[3],
                context=tensors[4],
                overnight_flags=tensors[5],
            )
            out[start : start + block.size] = (
                pred.detach().cpu().numpy().astype(np.float64)
            )
    model.train(was_training)
    return out


def _cpu_state_dict(model: Any) -> dict[str, Any]:
    """Model weights as detached CPU copies (numpy-safe, reloadable)."""

    return {
        key: value.detach().cpu().clone() for key, value in model.state_dict().items()
    }


def _build_model_from_bundle(model_bundle: Mapping[str, Any]) -> Any:
    """Rebuild the network from a serialized bundle and load its weights."""

    config = dict(model_bundle.get("config") or {})
    model = OfferSequenceAttentionNet(**config)
    state = model_bundle.get("state_dict") or {}
    if state:
        model.load_state_dict(
            {
                k: (v if isinstance(v, torch.Tensor) else torch.as_tensor(v))
                for k, v in state.items()
            }
        )
    model.eval()
    return model


def train_offer_seq_model(
    windows: Mapping[str, np.ndarray],
    context_X: np.ndarray | None,
    targets_bps: Mapping[str, np.ndarray] | np.ndarray,
    crosses_overnight: Mapping[str, np.ndarray] | np.ndarray,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    *,
    horizons: Sequence[str] = SHADOW_HORIZONS,
    use_context: bool = True,
    d_model: int = 64,
    epochs: int = 18,
    batch_size: int = 128,
    lr: float = 1.5e-3,
    weight_decay: float = 2e-2,
    half_life_days: float = 30.0,
    patience: int = 4,
    n_jobs: int = 8,
    seed: int = 0,
) -> dict[str, Any]:
    """Fit the direct offer-sequence network on one causal train/val split.

    Targets are scaled per horizon by ``max(median(|y|), 5.0)`` (train fold only),
    the optional context block is robustly standardized on the train fold only, and
    sample weights follow a ``half_life_days`` exponential decay.  Early stopping
    uses the unweighted validation L1 MAE in bps across every finite cell.
    """

    if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
        raise RuntimeError("torch is required for train_offer_seq_model")

    hor = tuple(str(h) for h in horizons)
    torch.set_num_threads(max(1, int(n_jobs)))
    torch.manual_seed(int(seed))
    rng = np.random.default_rng(int(seed))

    cont = np.asarray(windows["cont"], dtype=np.float32)
    n = int(cont.shape[0])
    length = int(cont.shape[1]) if cont.ndim == 3 else 0
    train_rows = np.asarray(train_idx, dtype=np.int64).reshape(-1)
    train_rows = train_rows[(train_rows >= 0) & (train_rows < n)]
    val_rows = np.asarray(val_idx, dtype=np.int64).reshape(-1)
    val_rows = val_rows[(val_rows >= 0) & (val_rows < n)]

    y_all = _as_target_matrix(targets_bps, hor, n)
    ov_all = _as_overnight_matrix(crosses_overnight, hor, n)

    scale = np.full(len(hor), 5.0, dtype=np.float64)
    for j in range(len(hor)):
        column = y_all[train_rows, j] if train_rows.size else np.empty(0)
        column = column[np.isfinite(column)]
        if column.size:
            scale[j] = max(float(np.median(np.abs(column))), 5.0)

    use_ctx = bool(use_context and context_X is not None)
    ctx_center = np.zeros(0, dtype=np.float64)
    ctx_scale = np.ones(0, dtype=np.float64)
    ctx_all: np.ndarray | None = None
    context_dim = 0
    if use_ctx:
        ctx_center, ctx_scale = _robust_context_stats(np.asarray(context_X), train_rows)
        ctx_all = _standardize_context(context_X, ctx_center, ctx_scale)
        context_dim = int(ctx_all.shape[1]) if ctx_all is not None else 0

    bar_epochs = np.asarray(windows["bar_end_epoch"], dtype=np.float64)
    half_life = max(float(half_life_days), 1e-6) * 86_400.0
    if train_rows.size:
        reference = float(np.max(bar_epochs[train_rows]))
        ages = np.clip(reference - bar_epochs[train_rows], 0.0, None)
        weights = np.power(0.5, ages / half_life)
        weights = weights / max(float(np.mean(weights)), 1e-6)
    else:
        weights = np.ones(0, dtype=np.float64)

    config = {
        "num_horizons": len(hor),
        "context_dim": context_dim,
        "d_model": int(d_model),
        "nhead": 4,
        "num_layers": 2,
        "dropout": 0.15,
    }
    model = OfferSequenceAttentionNet(**config)
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=float(lr), weight_decay=float(weight_decay)
    )
    total_epochs = max(int(epochs), 0)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimizer, T_max=max(total_epochs, 1)
    )

    y_tensor = torch.as_tensor(y_all, dtype=torch.float32)
    scale_t = torch.as_tensor(scale, dtype=torch.float32).view(1, -1)
    step = max(int(batch_size), 1)

    history: list[dict[str, float]] = []
    best_mae = math.inf
    best_state = _cpu_state_dict(model)
    best_epoch = 0
    stale = 0

    for epoch in range(1, total_epochs + 1):
        model.train()
        if train_rows.size == 0:
            break
        perm = rng.permutation(train_rows.size)
        epoch_loss = 0.0
        batches = 0
        for start in range(0, perm.size, step):
            p_block = perm[start : start + step]
            block = train_rows[p_block]
            tensors = _window_batch_tensors(windows, ctx_all, ov_all, block)
            pred = model(
                tensors[0],
                tensors[1],
                tensors[2],
                tensors[3],
                context=tensors[4],
                overnight_flags=tensors[5],
            )
            target = y_tensor[block]
            finite = torch.isfinite(target)
            target = torch.nan_to_num(target, nan=0.0, posinf=0.0, neginf=0.0)
            per_cell = F.smooth_l1_loss(
                pred / scale_t, target / scale_t, beta=0.75, reduction="none"
            )
            w_t = torch.as_tensor(
                np.ascontiguousarray(weights[p_block]),
                dtype=torch.float32,
            ).view(-1, 1)
            weight_mask = finite.float() * w_t
            denom = torch.clamp(weight_mask.sum(), min=1e-6)
            loss = (per_cell * weight_mask).sum() / denom
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            epoch_loss += float(loss.detach().cpu())
            batches += 1
        scheduler.step()

        val_mae = math.inf
        if val_rows.size:
            pred_val = _run_model_bps(
                model, windows, ctx_all, ov_all, val_rows, batch_size=max(step * 2, 256)
            )
            target_val = y_all[val_rows]
            finite_val = np.isfinite(target_val)
            if np.any(finite_val):
                val_mae = float(
                    np.mean(np.abs(pred_val[finite_val] - target_val[finite_val]))
                )
        history.append(
            {
                "epoch": float(epoch),
                "train_loss": epoch_loss / max(batches, 1),
                "val_mae_bps": val_mae if math.isfinite(val_mae) else -1.0,
            }
        )
        if val_mae < best_mae - 1e-6:
            best_mae = val_mae
            best_state = _cpu_state_dict(model)
            best_epoch = epoch
            stale = 0
        else:
            stale += 1
            if stale >= max(int(patience), 1):
                break

    return {
        "config": config,
        "state_dict": best_state,
        "horizons": hor,
        "scale": {h: float(scale[j]) for j, h in enumerate(hor)},
        "context_center": np.asarray(ctx_center, dtype=np.float64),
        "context_scale": np.asarray(ctx_scale, dtype=np.float64),
        "use_context": use_ctx,
        "history": history,
        "best_epoch": int(best_epoch),
        "epochs_run": len(history),
        "best_val_mae_bps": best_mae if math.isfinite(best_mae) else None,
        "n_train": int(train_rows.size),
        "n_val": int(val_rows.size),
        "seq_len": int(length),
        "n_bars": int(n),
    }


def predict_offer_seq_model(
    model_bundle: dict[str, Any],
    windows: Mapping[str, np.ndarray],
    context_X: np.ndarray | None,
    crosses_overnight: Mapping[str, np.ndarray] | np.ndarray,
    indices: np.ndarray,
    *,
    batch_size: int = 256,
) -> dict[str, np.ndarray]:
    """Predict every horizon for ``indices`` with the fitted offer-sequence net."""

    if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
        raise RuntimeError("torch is required for predict_offer_seq_model")

    hor = tuple(str(h) for h in (model_bundle.get("horizons") or ()))
    model = model_bundle.get("_model")
    if model is None:
        model = _build_model_from_bundle(model_bundle)
        model_bundle["_model"] = model
    model.eval()

    cont = np.asarray(windows["cont"], dtype=np.float32)
    n = int(cont.shape[0])
    raw_idx = np.asarray(indices, dtype=np.int64).reshape(-1)
    out = {h: np.zeros(raw_idx.size, dtype=np.float64) for h in hor}
    if raw_idx.size == 0 or n == 0:
        return out

    ctx_all = None
    if model_bundle.get("use_context"):
        ctx_all = _standardize_context(
            context_X,
            model_bundle.get("context_center", np.zeros(0)),
            model_bundle.get("context_scale", np.ones(0)),
        )
    ov_all = _as_overnight_matrix(crosses_overnight, hor, n)
    safe = np.clip(raw_idx, 0, n - 1)
    with torch.no_grad():
        preds = _run_model_bps(
            model, windows, ctx_all, ov_all, safe, batch_size=batch_size
        )
    for j, horizon in enumerate(hor):
        if j < preds.shape[1]:
            out[horizon] = np.asarray(preds[:, j], dtype=np.float64)
    return out


# ---------------------------------------------------------------------------
# Strict 10-day frozen-cutoff head-to-head benchmark
# ---------------------------------------------------------------------------


def _eval_offer_slice(
    y: np.ndarray,
    pred: np.ndarray,
    parity: np.ndarray,
    *,
    threshold_bps: float = DEFAULT_THRESHOLD_BPS,
) -> dict[str, Any]:
    """``n`` / ``mae_bps`` / ``zero_mae_bps`` / ``skill_pct`` / ``dir_acc`` / Toman."""

    actual = np.asarray(y, dtype=np.float64).reshape(-1)
    forecast = np.asarray(pred, dtype=np.float64).reshape(-1)
    par = np.asarray(parity, dtype=np.float64).reshape(-1)
    ok = np.isfinite(actual) & np.isfinite(forecast)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {
            "n": 0,
            "mae_bps": None,
            "zero_mae_bps": None,
            "skill_pct": None,
            "dir_acc": None,
            "mae_toman": None,
        }
    yv = actual[ok]
    pv = forecast[ok]
    par_v = par[ok] if par.size == actual.size else np.full(yv.shape, np.nan)
    mae = float(np.mean(np.abs(yv - pv)))
    zero_mae = float(np.mean(np.abs(yv)))
    skill = round(100.0 * (1.0 - mae / zero_mae), 2) if zero_mae > 1e-12 else None
    directional = np.abs(yv) >= float(threshold_bps)
    dir_acc = (
        round(float(np.mean(np.sign(yv[directional]) == np.sign(pv[directional]))), 4)
        if np.any(directional)
        else None
    )
    mae_toman = None
    tradable = np.isfinite(par_v) & (par_v > 0.0)
    if np.any(tradable):
        mae_toman = int(
            round(
                float(
                    np.mean(np.abs(yv[tradable] - pv[tradable]) / BPS * par_v[tradable])
                )
            )
        )
    return {
        "n": n,
        "mae_bps": round(mae, 3),
        "zero_mae_bps": round(zero_mae, 3),
        "skill_pct": skill,
        "dir_acc": dir_acc,
        "mae_toman": mae_toman,
    }


def _causal_cutoff_split(
    bar_epochs: np.ndarray,
    cutoff_epoch: int,
    max_embargo: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Chronological inner train/val split, purged and embargoed before cutoff."""

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    train_all = np.flatnonzero(epochs <= int(cutoff_epoch) - int(max_embargo))
    if train_all.size < 12:
        train_all = np.flatnonzero(epochs <= int(cutoff_epoch))
    if train_all.size < 4:
        if train_all.size:
            return train_all.astype(np.int64), np.empty(0, dtype=np.int64)
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    n_inner = int(round(0.8 * float(train_all.size)))
    n_inner = min(max(n_inner, 1), train_all.size - 1)
    train_idx = np.asarray(train_all[:n_inner], dtype=np.int64)
    val_pool = np.asarray(train_all[n_inner:], dtype=np.int64)
    val_cut = int(epochs[int(train_idx[-1])]) + int(max_embargo)
    val_idx = val_pool[epochs[val_pool] > val_cut]
    if val_idx.size == 0:
        val_idx = val_pool
    return train_idx, np.asarray(val_idx, dtype=np.int64)


def _fold_mask(
    labels: HorizonLabels, idx: np.ndarray, cutoff_epoch: int
) -> np.ndarray:
    """Rows of ``idx`` whose label matured **and** landed before the cutoff."""

    rows = np.asarray(idx, dtype=np.int64)
    if rows.size == 0:
        return rows
    maturity = np.asarray(labels.maturity_epoch, dtype=np.int64)[rows]
    target = np.asarray(labels.target_change_bps, dtype=np.float64)[rows]
    target_epoch = np.asarray(labels.target_epoch, dtype=np.int64)[rows]
    ok = (maturity > 0) & np.isfinite(target) & (target_epoch <= int(cutoff_epoch))
    return np.asarray(rows[ok], dtype=np.int64)


def _blend_grid() -> np.ndarray:
    steps = int(round(1.0 / BLEND_WEIGHT_STEP))
    return np.clip(np.arange(steps + 1, dtype=np.float64) * BLEND_WEIGHT_STEP, 0.0, 1.0)


def run_offer_seq_10d_benchmark(
    offers_parquet: str | Path | None = None,
    quotes_parquet: str | Path | None = None,
    *,
    tape: EventTape | None = None,
    dataset: LabBarDataset | None = None,
    horizons: Sequence[str] = SHADOW_HORIZONS,
    test_days: int = DEFAULT_TEST_DAYS,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    seq_len: int = DEFAULT_OFFER_SEQ_LEN,
    epochs: int = 18,
    batch_size: int = 128,
    learning_rate: float = 1.5e-3,
    d_model: int = 64,
    half_life_days: float = 30.0,
    patience: int = 4,
    threshold_bps: float = DEFAULT_THRESHOLD_BPS,
    n_jobs: int = 8,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Strict 10-day frozen-cutoff comparison of Bubble V2 vs offer-sequence nets.

    ``tape``/``dataset`` may be supplied directly (synthetic unit fixtures); when
    omitted the frozen research exports are rebuilt through
    :func:`build_clean_tape_and_dataset` so the monotonic-quote filter is applied.
    """

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    hor = tuple(str(h) for h in horizons)
    if not hor:
        raise ValueError("at least one horizon is required")

    quote_stats: dict[str, dict[str, int]] = {}
    if tape is None or dataset is None:
        if offers_parquet is None or quotes_parquet is None:
            raise ValueError(
                "provide tape+dataset or offers_parquet+quotes_parquet"
            )
        _log("building clean tape + dataset from the frozen parquet exports...")
        tape, dataset, quote_stats = build_clean_tape_and_dataset(
            offers_parquet, quotes_parquet
        )

    bar_epochs = np.ascontiguousarray(np.asarray(dataset.bar_end_epoch, dtype=np.int64))
    bubbles = np.asarray(dataset.bubble_bps, dtype=np.float64)
    parity = np.asarray(dataset.parity_price_toman, dtype=np.float64)
    n_bars = int(bar_epochs.size)
    if n_bars < 8:
        raise ValueError(f"need at least 8 bars, got {n_bars}")

    stat_names, stat_mat = compute_stationary_bubble_features(dataset)
    cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400
    max_embargo = max(int(embargo_seconds), int(MIN_EMBARGO_SECONDS))
    specs = tuple(horizon_spec(h) for h in hor)
    labels = label_trading_time_horizons(bar_epochs, bubbles, specs)
    _log(
        f"bars={n_bars}, horizons={','.join(hor)}, cutoff_epoch={cutoff_epoch}, "
        f"last_bar={int(bar_epochs[-1])}, stationary_features={stat_mat.shape[1]}"
    )

    _log(f"extracting strictly causal offer windows (seq_len={int(seq_len)})...")
    windows = extract_causal_offer_windows(
        tape, bar_epochs, bubbles, seq_len=int(seq_len)
    )
    coverage = float(np.mean(windows["valid_mask"].any(axis=1)))
    _log(f"offer window coverage={coverage:.3f}")

    train_idx, val_idx = _causal_cutoff_split(bar_epochs, cutoff_epoch, max_embargo)
    eval_idx = np.flatnonzero(bar_epochs > cutoff_epoch)
    if eval_idx.size == 0:
        raise ValueError("no bars after the cutoff epoch; increase the history")
    _log(
        f"splits: train={train_idx.size}, val={val_idx.size}, eval={eval_idx.size} "
        f"(embargo={max_embargo}s)"
    )

    targets = {
        h: np.asarray(labels[h].target_change_bps, dtype=np.float64) for h in hor
    }
    overnight = {
        h: np.asarray(labels[h].crosses_overnight, dtype=bool) for h in hor
    }
    # Training-side view: a label only exists when it matured AND resolved before
    # the frozen cutoff, so no post-cutoff target can reach the nets or the blend.
    train_targets: dict[str, np.ndarray] = {}
    for h in hor:
        label = labels[h]
        vec = np.array(targets[h], dtype=np.float64, copy=True)
        maturity = np.asarray(label.maturity_epoch, dtype=np.int64)
        target_epoch = np.asarray(label.target_epoch, dtype=np.int64)
        unsafe = (
            (maturity <= 0)
            | (target_epoch <= 0)
            | (target_epoch > int(cutoff_epoch))
        )
        vec[unsafe] = np.nan
        train_targets[h] = vec


    # --- arm 1: Stationary Bubble V2 (LightGBM L1) ------------------------
    _log("training Stationary Bubble V2 (fit_lightgbm_l1 + stationary features)...")
    v2_preds: dict[str, np.ndarray] = {}
    v2_diag: dict[str, Any] = {}
    for h in hor:
        lbl = labels[h]
        fold_train = _fold_mask(lbl, train_idx, cutoff_epoch)
        fold_val = _fold_mask(lbl, val_idx, cutoff_epoch)
        pred = np.zeros(n_bars, dtype=np.float64)
        diag: dict[str, Any] = {
            "n_train": int(fold_train.size),
            "n_val": int(fold_val.size),
        }
        if fold_train.size >= 8:
            x_train = stat_mat[fold_train].astype(np.float64)
            y_train = targets[h][fold_train]
            x_val = stat_mat[fold_val].astype(np.float64) if fold_val.size else None
            y_val = targets[h][fold_val] if fold_val.size else None
            try:
                model = fit_lightgbm_l1(
                    x_train,
                    y_train,
                    X_val=x_val,
                    y_val=y_val,
                    seed=int(seed),
                    n_jobs=int(n_jobs),
                )
                pred = np.asarray(
                    model.predict(stat_mat.astype(np.float64)), dtype=np.float64
                )
                diag["trained"] = True
            except Exception as exc:  # pragma: no cover - defensive
                diag["trained"] = False
                diag["error"] = f"{type(exc).__name__}: {exc}"
        else:
            diag["trained"] = False
            diag["error"] = "insufficient purged training rows"
        v2_preds[h] = np.nan_to_num(pred, nan=0.0, posinf=0.0, neginf=0.0)
        v2_diag[h] = diag

    # --- arms 2/3: Direct Offer-Sequence nets -----------------------------
    _log("training offer_seq_pure (raw offers only)...")
    pure_bundle = train_offer_seq_model(
        windows,
        None,
        train_targets,
        overnight,
        train_idx,
        val_idx,
        horizons=hor,
        use_context=False,
        d_model=int(d_model),
        epochs=int(epochs),
        batch_size=int(batch_size),
        lr=float(learning_rate),
        half_life_days=float(half_life_days),
        patience=int(patience),
        n_jobs=int(n_jobs),
        seed=int(seed),
    )
    _log("training offer_seq_hybrid (raw offers + stationary macro/clock context)...")
    hybrid_bundle = train_offer_seq_model(
        windows,
        stat_mat,
        train_targets,
        overnight,
        train_idx,
        val_idx,
        horizons=hor,
        use_context=True,
        d_model=int(d_model),
        epochs=int(epochs),
        batch_size=int(batch_size),
        lr=float(learning_rate),
        half_life_days=float(half_life_days),
        patience=int(patience),
        n_jobs=int(n_jobs),
        seed=int(seed),
    )

    all_rows = np.arange(n_bars, dtype=np.int64)
    pure_preds = predict_offer_seq_model(pure_bundle, windows, None, overnight, all_rows)
    hybrid_preds = predict_offer_seq_model(
        hybrid_bundle, windows, stat_mat, overnight, all_rows
    )

    # --- arm 4: validation-fitted convex blend per (horizon, session) -----
    _log("fitting v2_plus_offer_seq convex blend weights on the validation fold...")
    grid = _blend_grid()
    blend_weights: dict[str, dict[str, float]] = {}
    blend_diag: dict[str, dict[str, Any]] = {}
    for h in hor:
        lbl = labels[h]
        ov = np.asarray(lbl.crosses_overnight, dtype=bool)
        actual = train_targets[h]
        weights_h: dict[str, float] = {}
        diag_h: dict[str, Any] = {}
        for session, selector in (("intraday", ~ov), ("overnight", ov)):
            candidate = val_idx[selector[val_idx]] if val_idx.size else val_idx
            valid = (
                candidate[
                    (np.asarray(lbl.maturity_epoch, dtype=np.int64)[candidate] > 0)
                    & np.isfinite(actual[candidate])
                ]
                if candidate.size
                else candidate
            )
            best_w = 0.0
            best_mae: float | None = None
            if valid.size:
                for w in grid:
                    blended = (1.0 - w) * v2_preds[h][valid] + w * hybrid_preds[h][valid]
                    mae = float(np.mean(np.abs(actual[valid] - blended)))
                    if best_mae is None or mae < best_mae - 1e-12:
                        best_w = float(w)
                        best_mae = mae
            weights_h[session] = float(np.clip(best_w, 0.0, 1.0))
            diag_h[session] = {
                "n_val": int(valid.size),
                "val_mae_bps": round(best_mae, 3) if best_mae is not None else None,
            }
        blend_weights[h] = weights_h
        blend_diag[h] = diag_h

    blend_preds: dict[str, np.ndarray] = {}
    for h in hor:
        ov = np.asarray(labels[h].crosses_overnight, dtype=bool)
        weight = np.where(ov, blend_weights[h]["overnight"], blend_weights[h]["intraday"])
        blend_preds[h] = (1.0 - weight) * v2_preds[h] + weight * hybrid_preds[h]

    predictions: dict[str, dict[str, np.ndarray]] = {
        "zero_change": {h: np.zeros(n_bars, dtype=np.float64) for h in hor},
        "bubble_v2_lgbm": v2_preds,
        "offer_seq_pure": pure_preds,
        "offer_seq_hybrid": hybrid_preds,
        "v2_plus_offer_seq": blend_preds,
    }

    # --- evaluation on the frozen post-cutoff slice ------------------------
    _log("evaluating the 5 strategies on the frozen post-cutoff slice...")
    per_horizon: dict[str, Any] = {}
    eval_label_counts: dict[str, Any] = {}
    pooled: dict[str, dict[str, list[np.ndarray]]] = {
        strat: {"y": [], "pred": [], "parity": []} for strat in STRATEGIES
    }
    for h in hor:
        lbl = labels[h]
        actual = targets[h]
        ov = np.asarray(lbl.crosses_overnight, dtype=bool)
        maturity = np.asarray(lbl.maturity_epoch, dtype=np.int64)
        nonov = nonoverlapping_indices(bar_epochs, maturity, eval_idx)
        slices = {
            "all": eval_idx,
            "intraday": eval_idx[~ov[eval_idx]],
            "overnight": eval_idx[ov[eval_idx]],
            "nonoverlapping": np.asarray(nonov, dtype=np.int64),
        }
        h_doc: dict[str, Any] = {}
        for sname, sidx in slices.items():
            h_doc[sname] = {
                strat: _eval_offer_slice(
                    actual[sidx],
                    predictions[strat][h][sidx],
                    parity[sidx],
                    threshold_bps=float(threshold_bps),
                )
                for strat in STRATEGIES
            }
        for strat in STRATEGIES:
            pooled[strat]["y"].append(actual[eval_idx])
            pooled[strat]["pred"].append(predictions[strat][h][eval_idx])
            pooled[strat]["parity"].append(parity[eval_idx])
        eval_label_counts[h] = {
            "n_eval_rows": int(eval_idx.size),
            "n_matured": int(
                np.count_nonzero((maturity[eval_idx] > 0) & np.isfinite(actual[eval_idx]))
            ),
            "n_intraday": int(slices["intraday"].size),
            "n_overnight": int(slices["overnight"].size),
            "n_nonoverlapping": int(slices["nonoverlapping"].size),
        }
        per_horizon[h] = h_doc

    overall: dict[str, Any] = {}
    for strat in STRATEGIES:
        y_cat = np.concatenate(pooled[strat]["y"]) if pooled[strat]["y"] else np.empty(0)
        p_cat = (
            np.concatenate(pooled[strat]["pred"])
            if pooled[strat]["pred"]
            else np.empty(0)
        )
        par_cat = (
            np.concatenate(pooled[strat]["parity"])
            if pooled[strat]["parity"]
            else np.empty(0)
        )
        overall[strat] = _eval_offer_slice(
            y_cat, p_cat, par_cat, threshold_bps=float(threshold_bps)
        )

    # --- single-bar CPU inference latency ---------------------------------
    _log("measuring CPU inference latency (1 bar / 32 bars)...")
    latency_ms: dict[str, dict[str, float]] = {}
    for name, bundle, ctx in (
        ("offer_seq_pure", pure_bundle, None),
        ("offer_seq_hybrid", hybrid_bundle, stat_mat),
    ):
        entry: dict[str, float] = {}
        for key, count in (("bars_1", 1), ("bars_32", 32)):
            probe = eval_idx[:count] if eval_idx.size >= count else eval_idx
            if probe.size == 0:
                probe = np.arange(min(count, n_bars), dtype=np.int64)
            entry[key] = _measure_inference_ms(
                bundle, windows, ctx, overnight, probe
            )
        latency_ms[name] = entry

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "module": "bubble_offer_seq_shadow",
        "note": (
            "Direct raw-offer-sequence neural shadow vs Stationary Bubble V2 on a "
            "frozen 10-day cutoff; every learned arm is fit only on labels that "
            "matured before the cutoff."
        ),
        "seq_len": int(seq_len),
        "test_days": int(test_days),
        "embargo_seconds": int(max_embargo),
        "horizons": list(hor),
        "strategies": list(STRATEGIES),
        "n_jobs": int(n_jobs),
        "seed": int(seed),
        "threshold_bps": float(threshold_bps),
        "n_bars": int(n_bars),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[-1]),
        "offer_window_coverage": round(float(coverage), 4),
        "stationary_feature_names": list(stat_names),
        "quote_filter_stats": quote_stats,
        "splits": {
            "n_train": int(train_idx.size),
            "n_val": int(val_idx.size),
            "n_eval": int(eval_idx.size),
            "train_start_epoch": int(bar_epochs[train_idx[0]])
            if train_idx.size
            else None,
            "train_end_epoch": int(bar_epochs[train_idx[-1]])
            if train_idx.size
            else None,
            "val_start_epoch": int(bar_epochs[val_idx[0]]) if val_idx.size else None,
            "val_end_epoch": int(bar_epochs[val_idx[-1]]) if val_idx.size else None,
            "eval_start_epoch": int(bar_epochs[eval_idx[0]]),
            "eval_end_epoch": int(bar_epochs[eval_idx[-1]]),
        },
        "models": {
            "bubble_v2_lgbm": v2_diag,
            "offer_seq_pure": _bundle_summary(pure_bundle),
            "offer_seq_hybrid": _bundle_summary(hybrid_bundle),
        },
        "blend_weights": blend_weights,
        "blend_validation": blend_diag,
        "eval_label_counts": eval_label_counts,
        "evaluation": {"overall": overall, "per_horizon": per_horizon},
        "latency_ms": latency_ms,
    }
    _log("benchmark complete.")
    return report


def _bundle_summary(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """JSON-safe summary of one trained offer-sequence bundle (no weights)."""

    summary: dict[str, Any] = {}
    for key, value in bundle.items():
        if key in ("state_dict", "_model"):
            continue
        summary[key] = value.tolist() if isinstance(value, np.ndarray) else value
    state = bundle.get("state_dict") or {}
    summary["n_parameters"] = int(
        sum(int(value.numel()) for value in state.values() if hasattr(value, "numel"))
    )
    return summary


def _measure_inference_ms(
    model_bundle: dict[str, Any],
    windows: Mapping[str, np.ndarray],
    context_X: np.ndarray | None,
    crosses_overnight: Mapping[str, np.ndarray] | np.ndarray,
    rows: np.ndarray,
    *,
    repeats: int = 3,
) -> float:
    """Warm CPU inference latency in milliseconds for one fixed row batch."""

    # Warm-up also rebuilds/caches the network so the timing is pure inference.
    predict_offer_seq_model(model_bundle, windows, context_X, crosses_overnight, rows)
    best = math.inf
    for _ in range(max(int(repeats), 1)):
        started = time.perf_counter()
        predict_offer_seq_model(
            model_bundle, windows, context_X, crosses_overnight, rows
        )
        best = min(best, (time.perf_counter() - started) * 1_000.0)
    return float(max(best, 1e-6))


def render_offer_seq_report_md(report: dict[str, Any]) -> str:
    """Render the Markdown head-to-head report for the offer-sequence shadow."""

    horizons = [str(h) for h in (report.get("horizons") or [])]
    lines: list[str] = [
        "# Direct Offer-Sequence Neural Shadow · 10-Day Frozen-Cutoff Benchmark",
        "",
        f"- Generated (UTC): `{report.get('generated_at_utc', '')}`",
        f"- Cutoff Epoch: `{report.get('cutoff_epoch')}` -> Last Bar: "
        f"`{report.get('last_bar_epoch')}` (`test_days={report.get('test_days')}`)",
        f"- Sequence Length: `{report.get('seq_len')}` · "
        f"Embargo: `{report.get('embargo_seconds')}s` · "
        f"Horizons: `{', '.join(horizons)}`",
        f"- Offer Window Coverage: `{report.get('offer_window_coverage')}` · "
        f"Bars: `{report.get('n_bars')}`",
        f"- Note: {report.get('note', '')}",
        "",
        "## Splits (strictly chronological, purged + embargoed)",
        "",
        "| Split | n | Start Epoch | End Epoch |",
        "|---|---:|---:|---:|",
    ]
    splits = report.get("splits") or {}
    for name in ("train", "val", "eval"):
        lines.append(
            f"| `{name}` | {splits.get('n_' + name, 0)} | "
            f"`{splits.get(name + '_start_epoch')}` | "
            f"`{splits.get(name + '_end_epoch')}` |"
        )

    models = report.get("models") or {}
    lines.extend(["", "## Learned Arms", ""])
    lines.append("| Arm | n_train | n_val | Epochs | Best Val MAE (bps) | Params |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    v2 = models.get("bubble_v2_lgbm") or {}
    for h in horizons:
        entry = v2.get(h) or {}
        lines.append(
            f"| `bubble_v2_lgbm:{h}` | {entry.get('n_train', 0)} | "
            f"{entry.get('n_val', 0)} | - | - | - |"
        )
    for arm in ("offer_seq_pure", "offer_seq_hybrid"):
        entry = models.get(arm) or {}
        best = entry.get("best_val_mae_bps")
        best_text = "-" if best is None else f"{float(best):.3f}"
        lines.append(
            f"| `{arm}` | {entry.get('n_train', 0)} | {entry.get('n_val', 0)} | "
            f"{entry.get('epochs_run', 0)} | {best_text} | "
            f"{entry.get('n_parameters', 0)} |"
        )

    lines.extend(["", "## Blend Weights (`v2_plus_offer_seq`, validation-fitted)", ""])
    lines.append("| Horizon | Session | w_offer_seq | n_val | Val MAE (bps) |")
    lines.append("|---|---|---:|---:|---:|")
    weights = report.get("blend_weights") or {}
    validation = report.get("blend_validation") or {}
    for h in horizons:
        for session in ("intraday", "overnight"):
            w = (weights.get(h) or {}).get(session)
            diag = (validation.get(h) or {}).get(session) or {}
            lines.append(
                f"| `{h}` | `{session}` | {w} | {diag.get('n_val', 0)} | "
                f"{diag.get('val_mae_bps')} |"
            )

    lines.extend(["", "## CPU Inference Latency (warm, per call)", ""])
    lines.append("| Arm | 1 bar (ms) | 32 bars (ms) |")
    lines.append("|---|---:|---:|")
    latency = report.get("latency_ms") or {}
    for arm in ("offer_seq_pure", "offer_seq_hybrid"):
        entry = latency.get(arm) or {}
        one = entry.get("bars_1")
        many = entry.get("bars_32")
        one_text = "-" if one is None else f"{float(one):.3f}"
        many_text = "-" if many is None else f"{float(many):.3f}"
        lines.append(f"| `{arm}` | {one_text} | {many_text} |")

    evaluation = report.get("evaluation") or {}
    overall = evaluation.get("overall") or {}
    lines.extend(["", "## Overall · All Horizons Pooled (post-cutoff)", ""])
    lines.append(
        "| Strategy | n | MAE (bps) | Zero MAE (bps) | Skill % | Dir Acc | MAE (Toman) |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for strat in report.get("strategies") or STRATEGIES:
        metrics = overall.get(strat) or {}
        lines.append(
            f"| `{strat}` | {metrics.get('n', 0)} | {metrics.get('mae_bps')} | "
            f"{metrics.get('zero_mae_bps')} | {metrics.get('skill_pct')} | "
            f"{metrics.get('dir_acc')} | {metrics.get('mae_toman')} |"
        )

    per_horizon = evaluation.get("per_horizon") or {}
    lines.extend(["", "## Per Horizon / Session (post-cutoff)", ""])
    lines.append(
        "| Horizon | Slice | Strategy | n | MAE (bps) | Skill % | Dir Acc | MAE (Toman) |"
    )
    lines.append("|---|---|---|---:|---:|---:|---:|---:|")
    for h in horizons:
        h_doc = per_horizon.get(h) or {}
        for slice_name in ("all", "intraday", "overnight", "nonoverlapping"):
            slice_doc = h_doc.get(slice_name) or {}
            for strat in report.get("strategies") or STRATEGIES:
                metrics = slice_doc.get(strat) or {}
                lines.append(
                    f"| `{h}` | `{slice_name}` | `{strat}` | {metrics.get('n', 0)} | "
                    f"{metrics.get('mae_bps')} | {metrics.get('skill_pct')} | "
                    f"{metrics.get('dir_acc')} | {metrics.get('mae_toman')} |"
                )
    lines.append("")
    return "\n".join(lines)


def save_offer_seq_report(
    out_dir: str | Path, report: dict[str, Any]
) -> tuple[Path, Path]:
    """Write ``offer_seq_10d_report.json`` + ``offer_seq_10d_report.md`` atomically."""

    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "offer_seq_10d_report.json"
    md_path = dest / "offer_seq_10d_report.md"
    json_tmp = dest / ".offer_seq_10d_report.json.tmp"
    md_tmp = dest / ".offer_seq_10d_report.md.tmp"
    json_tmp.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    json_tmp.replace(json_path)
    md_tmp.write_text(render_offer_seq_report_md(report), encoding="utf-8")
    md_tmp.replace(md_path)
    return json_path, md_path













