"""RentTime V3 GPU architectures, causal snapshot exporter, and CPU-vs-GPU evaluator.

This module bridges the main trading server and the isolated local GPU worker
(``local-gpu``, NVIDIA RTX 3050 Ti 4 GB VRAM) while preserving strict research
invariants:

1. ZERO reference to ``lifetime``+``_seconds`` anywhere in features, sequences,
   or text prompts.
2. Identical frozen 10-day cutoff (``cutoff_epoch = 1795874400``), 5m clean bar
   alignment, and purged embargo (``86400s``) as ``offer-rent-time-v2-10d``.
3. Strict causality: every feature, sequence window (``L=256``), prompt,
   validation shrinkage ``alpha``, consensus weight, and meta weight uses only
   pre-cutoff information (never touching ``eval_rows``).
4. Pure stdlib + scientific Python imports at module import time so the standalone
   worker on ``local-gpu`` can import PyTorch models without needing server DBs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

import numpy as np

try:  # pragma: no cover - optional when imported on minimal test envs
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    _TORCH_AVAILABLE = True
    _NetBase: type = nn.Module
except Exception:  # pragma: no cover - defensive fallback
    _TORCH_AVAILABLE = False
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    _NetBase = object

BPS = 10_000.0
SEQ_LEN_V3 = 256
MAX_PROMPT_OFFERS_V3 = 24
DEFAULT_CUTOFF_EPOCH = 1795874400
DEFAULT_EMBARGO_SECONDS = 86_400
DEFAULT_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")
DEFAULT_PRICE_HORIZONS: tuple[str, ...] = ("60m", "240m")

DEFAULT_V2_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v2-10d"
)
DEFAULT_V3_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v3-gpu-10d"
)

# Vocab dimensions matching ``offer_rent_time_v2`` sequence encodings cleanly.
SEQ_CONT_CHANNELS_V3 = 14
SUBMARKET_VOCAB = 8
SIDE_VOCAB = 3
QTY_VOCAB = 5
COND_VOCAB = 3
ENDING_VOCAB = 11
GAP_VOCAB = 7
PAD_SIDE_ID = 0
PAD_QTY_ID = 0
PAD_COND_ID = 0

GPU_STUDY = "offer-rent-time-v3-gpu-10d"

GPU_MODEL_ORDER: tuple[str, ...] = (
    "rent_neural_v3_gpu",
    "offer_seq_pure_gpu",
    "offer_seq_hybrid_gpu",
    "chronos2_gpu",
    "qwen35_08b_qlora_gpu",
    "qwen3_17b_qlora_gpu",
)

GPU_ALL_BUBBLE_MODELS: tuple[str, ...] = (
    "rent_gpu_consensus",
    "rent_neural_v3_gpu",
    "offer_seq_hybrid_gpu",
    "offer_seq_pure_gpu",
    "chronos2_gpu",
    "qwen35_08b_qlora_gpu",
    "qwen3_17b_qlora_gpu",
)

GPU_ALL_COMBINED_MAP: dict[str, str] = {
    "rent_gpu_consensus": "rent_gpu_consensus_ta",
    "rent_neural_v3_gpu": "rent_neural_v3_gpu_ta",
    "offer_seq_hybrid_gpu": "offer_seq_hybrid_gpu_ta",
    "offer_seq_pure_gpu": "offer_seq_pure_gpu_ta",
    "chronos2_gpu": "chronos2_gpu_ta",
    "qwen35_08b_qlora_gpu": "qwen35_08b_qlora_gpu_ta",
    "qwen3_17b_qlora_gpu": "qwen3_17b_qlora_gpu_ta",
}

GPU_MODEL_LABELS_FA: dict[str, str] = {
    "rent_neural_v3_gpu": "شبکه عصبی عمیق رانت‌وزمان V3 (GPU ۵سید)",
    "offer_seq_pure_gpu": "توالی آفرهای خالص ۲۵۶ (GPU)",
    "offer_seq_hybrid_gpu": "توالی آفرها + بستر ۲۵۶ (GPU)",
    "chronos2_gpu": "Chronos-2 سری زمانی چندمتغیره (GPU)",
    "qwen35_08b_qlora_gpu": "Qwen3.5-0.8B پایه QLoRA (GPU)",
    "qwen3_17b_qlora_gpu": "Qwen3-1.7B پایه QLoRA (GPU)",
    "rent_gpu_consensus": "اجماع مدل‌های GPU رانت‌وزمان",
    "rent_neural_v3_gpu_ta": "عصبی عمیق رانت‌وزمان V3 (GPU) + تکنیکال",
    "offer_seq_pure_gpu_ta": "توالی آفرهای خالص (GPU) + تکنیکال",
    "offer_seq_hybrid_gpu_ta": "توالی آفرها + بستر (GPU) + تکنیکال",
    "chronos2_gpu_ta": "Chronos-2 (GPU) + تکنیکال",
    "qwen35_08b_qlora_gpu_ta": "Qwen3.5-0.8B QLoRA (GPU) + تکنیکال",
    "qwen3_17b_qlora_gpu_ta": "Qwen3-1.7B QLoRA (GPU) + تکنیکال",
    "rent_gpu_consensus_ta": "اجماع GPU رانت‌وزمان + تکنیکال",
    "joint_v3_gpu_meta": "Joint V3 GPU Meta (CPU+GPU+تکنیکال)",
}

GPU_SERIES_COLORS: dict[str, str] = {
    "joint_v3_gpu_meta": "#00f5d4",
    "rent_neural_v3_gpu_ta": "#00bbf9",
    "rent_gpu_consensus_ta": "#fee440",
    "offer_seq_hybrid_gpu_ta": "#f15bb5",
    "offer_seq_pure_gpu_ta": "#9b5de5",
    "chronos2_gpu_ta": "#8ac926",
    "qwen35_08b_qlora_gpu_ta": "#ff924c",
    "qwen3_17b_qlora_gpu_ta": "#ff595e",
    "rent_neural_v3_gpu": "#38bdf8",
    "rent_gpu_consensus": "#facc15",
    "offer_seq_hybrid_gpu": "#e879f9",
    "offer_seq_pure_gpu": "#a78bfa",
    "chronos2_gpu": "#4ade80",
    "qwen35_08b_qlora_gpu": "#fb923c",
    "qwen3_17b_qlora_gpu": "#f43f5e",
}

GPU_MODEL_KINDS: dict[str, str] = {
    "rent_neural_v3_gpu": "single",
    "offer_seq_pure_gpu": "single",
    "offer_seq_hybrid_gpu": "single",
    "chronos2_gpu": "single",
    "qwen35_08b_qlora_gpu": "single",
    "qwen3_17b_qlora_gpu": "single",
    "rent_gpu_consensus": "single",
    "rent_neural_v3_gpu_ta": "combined",
    "offer_seq_pure_gpu_ta": "combined",
    "offer_seq_hybrid_gpu_ta": "combined",
    "chronos2_gpu_ta": "combined",
    "qwen35_08b_qlora_gpu_ta": "combined",
    "qwen3_17b_qlora_gpu_ta": "combined",
    "rent_gpu_consensus_ta": "combined",
    "joint_v3_gpu_meta": "combined",
}

_SUBMARKET_CODES = ("AB", "HE", "CO", "NA", "OT", "S5", "S6", "PD")
_QTY_CODES = ("Pad", "L1", "L2", "L3", "Big")
_END_CODES = ("E0", "E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "PD")


def _assert_no_forbidden_name(names: Sequence[str], *, context: str) -> None:
    forbidden = "lifetime" + "_seconds"
    bad = [str(n) for n in names if forbidden in str(n).lower()]
    if bad:
        raise ValueError(f"forbidden column referenced in {context}: {bad}")


# ---------------------------------------------------------------------------
# Deep GPU PyTorch architectures (self-safe mask, BF16-ready)
# ---------------------------------------------------------------------------


def _build_self_safe_causal_mask(
    valid: "torch.Tensor", *, nhead: int
) -> "torch.Tensor":
    """Explicit ``(B * nhead, L, L)`` causal+padding mask avoiding NaN softmax."""

    bsz, seq_len = valid.shape[0], valid.shape[1]
    causal = torch.tril(
        torch.ones(seq_len, seq_len, device=valid.device, dtype=torch.bool)
    )
    eye = torch.eye(seq_len, device=valid.device, dtype=torch.bool).unsqueeze(0)
    key_ok = valid.bool().unsqueeze(1) | eye
    block = ~(causal.unsqueeze(0) & key_ok)
    return (
        block.unsqueeze(1)
        .expand(bsz, int(nhead), seq_len, seq_len)
        .reshape(bsz * int(nhead), seq_len, seq_len)
    )


class _GatedResidualBlock(_NetBase):  # type: ignore[misc]
    """Compact Gated Residual Network (GRN) over snapshot features."""

    def __init__(self, in_dim: int, hidden_dim: int, dropout: float = 0.15) -> None:
        super().__init__()
        self.proj = nn.Linear(int(in_dim), int(hidden_dim))
        self.fc1 = nn.Linear(int(hidden_dim), int(hidden_dim))
        self.fc2 = nn.Linear(int(hidden_dim), int(hidden_dim) * 2)
        self.norm = nn.LayerNorm(int(hidden_dim))
        self.drop = nn.Dropout(float(dropout))

    def forward(self, x: "torch.Tensor") -> "torch.Tensor":
        base = self.proj(x)
        h = F.gelu(self.fc1(base))
        h = self.drop(h)
        a, b = self.fc2(h).chunk(2, dim=-1)
        gated = a * torch.sigmoid(b)
        return self.norm(base + gated)


class OfferRentTimeV3GPUNet(_NetBase):  # type: ignore[misc]
    """Deep multi-scale causal offer Transformer + GRN snapshot + FiLM Tehran gate.

    Compared against CPU ``OfferRentTimeV2Net`` (``L=64``, ``d_model=48``,
    2 layers, single query):
    - Operates over ``L=256`` chronological causal offers with Conv1d ``k=3,7,15``.
    - 4 Pre-Norm causal Transformer layers (``d_model=128``, ``nhead=4``).
    - 2-query attention pooling (``256`` dims) modulated via FiLM ``(gamma, beta)``
      computed from Tehran clock embeddings + GRN over all 110 coded-rent features.
    - Dual session heads ``(B, num_horizons, 2)`` (col 0 intraday, col 1 overnight).
    """

    def __init__(
        self,
        *,
        num_horizons: int,
        snapshot_dim: int,
        cont_channels: int = SEQ_CONT_CHANNELS_V3,
        d_model: int = 128,
        nhead: int = 4,
        num_layers: int = 4,
        dropout: float = 0.15,
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for OfferRentTimeV3GPUNet")
        super().__init__()
        self.num_horizons = int(num_horizons)
        self.d_model = int(d_model)
        self.nhead = int(nhead)
        self.cont_channels = int(cont_channels)
        self.snapshot_dim = max(int(snapshot_dim), 1)

        self.submarket_embed = nn.Embedding(SUBMARKET_VOCAB, 8, padding_idx=SUBMARKET_VOCAB - 1)
        self.side_embed = nn.Embedding(SIDE_VOCAB, 4, padding_idx=PAD_SIDE_ID)
        self.quantity_embed = nn.Embedding(QTY_VOCAB, 6, padding_idx=PAD_QTY_ID)
        self.conditional_embed = nn.Embedding(COND_VOCAB, 4, padding_idx=PAD_COND_ID)
        self.ending_embed = nn.Embedding(ENDING_VOCAB, 8, padding_idx=ENDING_VOCAB - 1)
        self.gap_embed = nn.Embedding(GAP_VOCAB, 6, padding_idx=GAP_VOCAB - 1)

        in_dim = self.cont_channels + 8 + 4 + 6 + 4 + 8 + 6
        self.input_proj = nn.Linear(in_dim, self.d_model)
        self.input_norm = nn.LayerNorm(self.d_model)
        self.input_drop = nn.Dropout(float(dropout))

        self.conv3 = nn.Conv1d(self.d_model, self.d_model, 3, groups=self.d_model)
        self.conv7 = nn.Conv1d(self.d_model, self.d_model, 7, groups=self.d_model)
        self.conv15 = nn.Conv1d(self.d_model, self.d_model, 15, groups=self.d_model)
        self.conv_mix = nn.Sequential(
            nn.Linear(3 * self.d_model, self.d_model),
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
        self.pool_queries = nn.Linear(self.d_model, 2)

        self.time_hour = nn.Embedding(24, 8)
        self.time_weekday = nn.Embedding(7, 4)
        self.time_jalali_day = nn.Embedding(32, 6)
        self.snapshot_grn = _GatedResidualBlock(
            self.snapshot_dim, 64, dropout=float(dropout)
        )
        context_dim = 64 + 8 + 4 + 6
        pooled_dim = 2 * self.d_model
        self.film = nn.Linear(context_dim, 2 * pooled_dim)
        self.fuse = nn.Sequential(
            nn.Linear(pooled_dim + context_dim, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        self.head = nn.Linear(self.d_model, 2 * self.num_horizons)

    def forward(
        self,
        cont: "torch.Tensor",
        ids: Mapping[str, "torch.Tensor"],
        valid: "torch.Tensor",
        time_ids: Mapping[str, "torch.Tensor"],
        snapshot: "torch.Tensor",
    ) -> "torch.Tensor":
        cont = cont.float()
        if cont.shape[-1] != self.cont_channels:
            fixed_c = cont.new_zeros((cont.shape[0], cont.shape[1], self.cont_channels))
            w_c = min(cont.shape[-1], self.cont_channels)
            fixed_c[:, :, :w_c] = cont[:, :, :w_c]
            cont = fixed_c
        mask_valid = valid.bool()
        x = torch.cat(
            [
                cont,
                self.submarket_embed(torch.clamp(ids["submarket"].long(), 0, SUBMARKET_VOCAB - 1)),
                self.side_embed(torch.clamp(ids["side"].long(), 0, SIDE_VOCAB - 1)),
                self.quantity_embed(torch.clamp(ids["quantity"].long(), 0, QTY_VOCAB - 1)),
                self.conditional_embed(torch.clamp(ids["conditional"].long(), 0, COND_VOCAB - 1)),
                self.ending_embed(torch.clamp(ids["coded_ending"].long(), 0, ENDING_VOCAB - 1)),
                self.gap_embed(torch.clamp(ids["time_gap"].long(), 0, GAP_VOCAB - 1)),
            ],
            dim=-1,
        )
        x = self.input_drop(F.gelu(self.input_norm(self.input_proj(x))))
        pad_3d = ~mask_valid.unsqueeze(-1)
        x = x.masked_fill(pad_3d, 0.0)
        h = x.transpose(1, 2)
        c3 = self.conv3(F.pad(h, (2, 0)))
        c7 = self.conv7(F.pad(h, (6, 0)))
        c15 = self.conv15(F.pad(h, (14, 0)))
        mixed = self.conv_mix(torch.cat([c3, c7, c15], dim=1).transpose(1, 2))
        x = self.conv_norm(x + mixed).masked_fill(pad_3d, 0.0)

        attn_mask = _build_self_safe_causal_mask(mask_valid, nhead=self.nhead)
        encoded = self.encoder(x, mask=attn_mask)
        encoded = encoded.masked_fill(pad_3d, 0.0)

        has_any = mask_valid.any(dim=1)
        safe_valid = mask_valid.clone()
        if torch.any(~has_any):
            safe_valid[~has_any, -1] = True
        scores = self.pool_queries(encoded).masked_fill(~safe_valid.unsqueeze(-1), -1e4)
        weights = torch.softmax(scores, dim=1) * has_any.float().view(-1, 1, 1)
        pooled = torch.einsum("blk,bld->bkd", weights, encoded).flatten(1)

        snap = snapshot.float()
        if snap.shape[1] != self.snapshot_dim:
            fixed_s = snap.new_zeros((snap.shape[0], self.snapshot_dim))
            w_s = min(snap.shape[1], self.snapshot_dim)
            fixed_s[:, :w_s] = snap[:, :w_s]
            snap = fixed_s
        clock = torch.cat(
            [
                self.time_hour(torch.clamp(time_ids["hour"].long(), 0, 23)),
                self.time_weekday(torch.clamp(time_ids["weekday"].long(), 0, 6)),
                self.time_jalali_day(torch.clamp(time_ids["jalali_day"].long(), 0, 31)),
            ],
            dim=-1,
        )
        context = torch.cat([self.snapshot_grn(snap), clock], dim=-1)
        gamma, beta = self.film(context).chunk(2, dim=-1)
        modulated = pooled * (1.0 + 0.5 * torch.tanh(gamma)) + beta
        fused = self.fuse(torch.cat([modulated, context], dim=-1))
        return self.head(fused).view(-1, self.num_horizons, 2)


class OfferSeqV3GPUNet(_NetBase):  # type: ignore[misc]
    """Offer-by-offer ``L=256`` sequence Transformer (pure or stationary hybrid)."""

    def __init__(
        self,
        *,
        num_horizons: int,
        hybrid: bool = False,
        stationary_dim: int = 12,
        cont_channels: int = SEQ_CONT_CHANNELS_V3,
        d_model: int = 96,
        nhead: int = 4,
        num_layers: int = 3,
        dropout: float = 0.15,
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for OfferSeqV3GPUNet")
        super().__init__()
        self.num_horizons = int(num_horizons)
        self.hybrid = bool(hybrid)
        self.stationary_dim = max(int(stationary_dim), 1)
        self.d_model = int(d_model)
        self.nhead = int(nhead)
        self.cont_channels = int(cont_channels)

        self.submarket_embed = nn.Embedding(SUBMARKET_VOCAB, 8, padding_idx=SUBMARKET_VOCAB - 1)
        self.side_embed = nn.Embedding(SIDE_VOCAB, 4, padding_idx=PAD_SIDE_ID)
        self.quantity_embed = nn.Embedding(QTY_VOCAB, 4, padding_idx=PAD_QTY_ID)
        self.conditional_embed = nn.Embedding(COND_VOCAB, 4, padding_idx=PAD_COND_ID)
        self.ending_embed = nn.Embedding(ENDING_VOCAB, 6, padding_idx=ENDING_VOCAB - 1)
        self.gap_embed = nn.Embedding(GAP_VOCAB, 4, padding_idx=GAP_VOCAB - 1)

        in_dim = self.cont_channels + 8 + 4 + 4 + 4 + 6 + 4
        self.input_proj = nn.Linear(in_dim, self.d_model)
        self.input_norm = nn.LayerNorm(self.d_model)
        self.input_drop = nn.Dropout(float(dropout))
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
        self.pool_queries = nn.Linear(self.d_model, 2)
        fused_in = 2 * self.d_model
        if self.hybrid:
            self.time_hour = nn.Embedding(24, 6)
            self.time_weekday = nn.Embedding(7, 4)
            self.time_jalali_day = nn.Embedding(32, 4)
            self.stat_proj = nn.Sequential(
                nn.Linear(self.stationary_dim, 24),
                nn.LayerNorm(24),
                nn.GELU(),
                nn.Dropout(float(dropout)),
            )
            fused_in += 24 + 14
        self.fuse = nn.Sequential(
            nn.Linear(fused_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        self.head = nn.Linear(self.d_model, 2 * self.num_horizons)

    def forward(
        self,
        cont: "torch.Tensor",
        ids: Mapping[str, "torch.Tensor"],
        valid: "torch.Tensor",
        time_ids: Mapping[str, "torch.Tensor"] | None = None,
        stationary: "torch.Tensor" | None = None,
    ) -> "torch.Tensor":
        cont = cont.float()
        if cont.shape[-1] != self.cont_channels:
            fixed_c = cont.new_zeros((cont.shape[0], cont.shape[1], self.cont_channels))
            w_c = min(cont.shape[-1], self.cont_channels)
            fixed_c[:, :, :w_c] = cont[:, :, :w_c]
            cont = fixed_c
        mask_valid = valid.bool()
        x = torch.cat(
            [
                cont,
                self.submarket_embed(torch.clamp(ids["submarket"].long(), 0, SUBMARKET_VOCAB - 1)),
                self.side_embed(torch.clamp(ids["side"].long(), 0, SIDE_VOCAB - 1)),
                self.quantity_embed(torch.clamp(ids["quantity"].long(), 0, QTY_VOCAB - 1)),
                self.conditional_embed(torch.clamp(ids["conditional"].long(), 0, COND_VOCAB - 1)),
                self.ending_embed(torch.clamp(ids["coded_ending"].long(), 0, ENDING_VOCAB - 1)),
                self.gap_embed(torch.clamp(ids["time_gap"].long(), 0, GAP_VOCAB - 1)),
            ],
            dim=-1,
        )
        x = self.input_drop(F.gelu(self.input_norm(self.input_proj(x))))
        pad_3d = ~mask_valid.unsqueeze(-1)
        x = x.masked_fill(pad_3d, 0.0)
        h = x.transpose(1, 2)
        c3 = self.conv3(F.pad(h, (2, 0)))
        c7 = self.conv7(F.pad(h, (6, 0)))
        mixed = self.conv_mix(torch.cat([c3, c7], dim=1).transpose(1, 2))
        x = self.conv_norm(x + mixed).masked_fill(pad_3d, 0.0)

        attn_mask = _build_self_safe_causal_mask(mask_valid, nhead=self.nhead)
        encoded = self.encoder(x, mask=attn_mask)
        encoded = encoded.masked_fill(pad_3d, 0.0)

        has_any = mask_valid.any(dim=1)
        safe_valid = mask_valid.clone()
        if torch.any(~has_any):
            safe_valid[~has_any, -1] = True
        scores = self.pool_queries(encoded).masked_fill(~safe_valid.unsqueeze(-1), -1e4)
        weights = torch.softmax(scores, dim=1) * has_any.float().view(-1, 1, 1)
        pooled = torch.einsum("blk,bld->bkd", weights, encoded).flatten(1)
        if self.hybrid:
            assert time_ids is not None and stationary is not None
            stat = stationary.float()
            if stat.shape[1] != self.stationary_dim:
                fixed_st = stat.new_zeros((stat.shape[0], self.stationary_dim))
                w_st = min(stat.shape[1], self.stationary_dim)
                fixed_st[:, :w_st] = stat[:, :w_st]
                stat = fixed_st
            clock = torch.cat(
                [
                    self.time_hour(torch.clamp(time_ids["hour"].long(), 0, 23)),
                    self.time_weekday(torch.clamp(time_ids["weekday"].long(), 0, 6)),
                    self.time_jalali_day(torch.clamp(time_ids["jalali_day"].long(), 0, 31)),
                ],
                dim=-1,
            )
            rep = torch.cat([pooled, self.stat_proj(stat), clock], dim=-1)
        else:
            rep = pooled
        return self.head(self.fuse(rep)).view(-1, self.num_horizons, 2)


# ---------------------------------------------------------------------------
# Causal prompt builder & frozen GPU snapshot exporter (server-side)
# ---------------------------------------------------------------------------


def build_causal_rent_prompts(
    dataset: Any,
    *,
    max_offers: int = MAX_PROMPT_OFFERS_V3,
) -> list[str]:
    """Build compact strictly-causal offer-by-offer coded-rent prompts per 5m bar."""

    _assert_no_forbidden_name(dataset.feature_names, context="snapshot_features")
    _assert_no_forbidden_name(
        (dataset.meta or {}).get("sequence_channels", ()), context="sequence_channels"
    )
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    n_bars = int(bar_epochs.size)
    stream = dataset.stream
    offer_ep = np.asarray(stream.occurred_epoch, dtype=np.float64)
    from core.market_intelligence.offer_rent_time_v2 import _per_offer_sequence_fields

    fields = _per_offer_sequence_fields(stream)
    f_ids = fields["ids"]
    submarket = np.asarray(f_ids["submarket"], dtype=np.int64)
    side = np.asarray(f_ids["side"], dtype=np.int64)
    qty = np.asarray(f_ids["quantity"], dtype=np.int64)
    cond = np.asarray(f_ids["conditional"], dtype=np.int64)
    ending = np.asarray(f_ids["coded_ending"], dtype=np.int64)
    dt_sec = np.asarray(fields["dt_prev"], dtype=np.float64)
    rel_bps = np.asarray(fields["rel_price"], dtype=np.float64) * 50.0

    cal = dataset.calendar
    hour = np.asarray(cal["tehran_hour"], dtype=np.int64)
    weekday = np.asarray(cal["tehran_weekday"], dtype=np.int64)
    jalali_day = np.asarray(cal["jalali_day"], dtype=np.int64)
    bubble_bps = np.nan_to_num(
        np.asarray(dataset.ds_clean.bubble_bps, dtype=np.float64), nan=0.0
    )
    first_key = dataset.horizons[0]
    overnight = np.asarray(dataset.labels[first_key].crosses_overnight, dtype=bool)

    feat_idx = {name: i for i, name in enumerate(dataset.feature_names)}
    X = np.asarray(dataset.X, dtype=np.float64)

    def _col(*names: str) -> np.ndarray:
        for name in names:
            i = feat_idx.get(name)
            if i is not None:
                return X[:, i]
        return np.zeros(n_bars, dtype=np.float64)

    cnt_5m = _col("count_300s", "cnt_5m")
    cond_share = _col("cond_share_300s", "cond_share_15m")
    rare_share = _col("rare_ending_freq_300s", "rare_share_15m")
    max_streak = _col("consec_lot3_max_300s", "max_repeat_streak_15m")
    prior_b = _col("tehran_hour_prior_bps", "tehran_prior_expected_bps")

    ends = np.searchsorted(offer_ep, bar_epochs.astype(np.float64), side="right")
    k = max(int(max_offers), 1)
    prompts: list[str] = []
    for bar_idx in range(n_bars):
        end = int(ends[bar_idx])
        start = max(0, end - k)
        tokens: list[str] = []
        for idx in range(start, end):
            sm = _SUBMARKET_CODES[int(np.clip(submarket[idx], 0, len(_SUBMARKET_CODES) - 1))]
            sd = "B" if side[idx] == 2 else ("S" if side[idx] == 1 else "N")
            qd = _QTY_CODES[int(np.clip(qty[idx], 0, len(_QTY_CODES) - 1))]
            cd = "C" if cond[idx] == 2 else "N"
            ed = _END_CODES[int(np.clip(ending[idx], 0, len(_END_CODES) - 1))]
            dt = int(round(min(max(dt_sec[idx], 0.0), 9999.0)))
            rb = float(np.clip(rel_bps[idx], -500.0, 500.0))
            tokens.append(f"{dt}:{sm}:{sd}:{cd}:{qd}:{ed}:{rb:+.1f}")
        seq_txt = ";".join(tokens) if tokens else "NONE"
        prompts.append(
            f"T H={int(hour[bar_idx]):02d} W={int(weekday[bar_idx])} "
            f"J={int(jalali_day[bar_idx]):02d} OV={int(bool(overnight[bar_idx]))} "
            f"B={bubble_bps[bar_idx]:+.1f} PR={prior_b[bar_idx]:+.1f} "
            f"N5={int(round(cnt_5m[bar_idx]))} CS={cond_share[bar_idx]:.2f} "
            f"RS={rare_share[bar_idx]:.2f} ST={max_streak[bar_idx]:.1f} | {seq_txt}"
        )
    return prompts


def export_gpu_v3_snapshot(
    output_dir: str | Path,
    *,
    offers_parquet: str | Path | None = None,
    quotes_parquet: str | Path | None = None,
    stream: Any = None,
    ds_clean: Any = None,
    test_days: int = 10,
    cutoff_epoch: int | None = DEFAULT_CUTOFF_EPOCH,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    seq_len: int = SEQ_LEN_V3,
    val_fraction: float = 0.15,
    max_prompt_offers: int = MAX_PROMPT_OFFERS_V3,
) -> dict[str, Path]:
    """Export compact frozen ``gpu_v3_snapshot.npz`` and ``gpu_v3_prompts.parquet``."""

    import pyarrow as pa
    import pyarrow.parquet as pq
    from core.market_intelligence.offer_rent_time_v2 import (
        _resolve_split,
        build_rent_time_v2_dataset,
    )

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dataset = build_rent_time_v2_dataset(
        offers_parquet=offers_parquet,
        quotes_parquet=quotes_parquet,
        stream=stream,
        ds_clean=ds_clean,
        horizons=horizons,
        seq_len=int(seq_len),
        test_days=int(test_days),
        cutoff_epoch=cutoff_epoch,
    )
    eff_cutoff = int(dataset.cutoff_epoch)
    fit_rows, val_rows, max_embargo = _resolve_split(
        dataset,
        cutoff_epoch=eff_cutoff,
        embargo_seconds=int(embargo_seconds),
        val_fraction=float(val_fraction),
    )
    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    eval_rows = np.flatnonzero(epochs > eff_cutoff).astype(np.int64)

    _assert_no_forbidden_name(dataset.feature_names, context="snapshot_features")
    _assert_no_forbidden_name(
        dataset.meta.get("sequence_channels", ()), context="sequence_channels"
    )

    seq = dataset.sequences
    seq_ids = seq["ids"]
    prompts = build_causal_rent_prompts(dataset, max_offers=int(max_prompt_offers))
    _assert_no_forbidden_name([" ".join(prompts[:5])], context="prompts")

    payload: dict[str, Any] = {
        "bar_end_epoch": epochs,
        "X": np.asarray(dataset.X, dtype=np.float32),
        "feature_names": np.asarray(list(dataset.feature_names), dtype=str),
        "horizons": np.asarray(list(dataset.horizons), dtype=str),
        "bubble_bps": np.nan_to_num(
            np.asarray(dataset.ds_clean.bubble_bps, dtype=np.float32), nan=0.0
        ),
        "parity_toman": np.nan_to_num(
            np.asarray(dataset.ds_clean.parity_price_toman, dtype=np.float64), nan=0.0
        ),
        "abshodeh_toman": np.nan_to_num(
            np.asarray(dataset.ds_clean.channel_price_toman, dtype=np.float64), nan=0.0
        ),
        "seq_cont": np.asarray(seq["cont"], dtype=np.float16),
        "seq_valid": np.asarray(seq["valid"], dtype=bool),
        "seq_submarket": np.asarray(seq_ids["submarket"], dtype=np.uint8),
        "seq_side": np.asarray(seq_ids["side"], dtype=np.uint8),
        "seq_quantity": np.asarray(seq_ids["quantity"], dtype=np.uint8),
        "seq_conditional": np.asarray(seq_ids["conditional"], dtype=np.uint8),
        "seq_coded_ending": np.asarray(seq_ids["coded_ending"], dtype=np.uint8),
        "seq_time_gap": np.asarray(seq_ids["time_gap"], dtype=np.uint8),
        "time_hour": np.asarray(dataset.calendar["tehran_hour"], dtype=np.uint8),
        "time_weekday": np.asarray(dataset.calendar["tehran_weekday"], dtype=np.uint8),
        "time_jalali_day": np.asarray(
            dataset.calendar["jalali_day"], dtype=np.uint8
        ),
        "fit_rows": np.asarray(fit_rows, dtype=np.int64),
        "val_rows": np.asarray(val_rows, dtype=np.int64),
        "eval_rows": np.asarray(eval_rows, dtype=np.int64),
        "cutoff_epoch": np.asarray([eff_cutoff], dtype=np.int64),
        "embargo_seconds": np.asarray([max_embargo], dtype=np.int64),
    }
    for key in dataset.horizons:
        payload[f"targets_{key}"] = np.asarray(
            dataset.labels[key].target_change_bps, dtype=np.float32
        )
        payload[f"overnight_{key}"] = np.asarray(
            dataset.labels[key].crosses_overnight, dtype=bool
        )
        payload[f"matured_{key}"] = np.asarray(
            dataset.matured_mask(key, eff_cutoff), dtype=bool
        )

    npz_path = out_dir / "gpu_v3_snapshot.npz"
    np.savez_compressed(npz_path, **payload)

    prompts_path = out_dir / "gpu_v3_prompts.parquet"
    table = pa.table(
        {
            "bar_end_epoch": pa.array(epochs.tolist(), type=pa.int64()),
            "prompt": pa.array(prompts, type=pa.string()),
        }
    )
    pq.write_table(table, prompts_path, compression="zstd")

    meta_path = out_dir / "gpu_v3_snapshot_meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "cutoff_epoch": eff_cutoff,
                "embargo_seconds": int(max_embargo),
                "n_bars": int(epochs.size),
                "n_features": int(dataset.n_features),
                "seq_len": int(seq_len),
                "horizons": list(dataset.horizons),
                "n_fit": int(fit_rows.size),
                "n_val": int(val_rows.size),
                "n_eval": int(eval_rows.size),
                "rare_ending": dataset.meta.get("rare_ending_threshold"),
                "rare_ending_values": dataset.meta.get("rare_ending_values"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"snapshot": npz_path, "prompts": prompts_path, "meta": meta_path}


# ---------------------------------------------------------------------------
# Unified CPU vs GPU 10-day evaluator & V3 outputs (server-side)
# ---------------------------------------------------------------------------


def _load_gpu_model_predictions(
    gpu_outputs_dir: Path,
    *,
    n_bars: int,
    horizons: Sequence[str],
    val_rows: np.ndarray,
    eval_rows: np.ndarray,
    bar_epochs: np.ndarray | None = None,
    snapshot_dir: str | Path | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, dict[str, Any]]]:
    """Load per-model ``.npz`` predictions produced on ``local-gpu``."""

    preds: dict[str, np.ndarray] = {}
    notes: dict[str, dict[str, Any]] = {}
    n_h = len(horizons)
    val_idx = np.asarray(val_rows, dtype=np.int64)
    eval_idx = np.asarray(eval_rows, dtype=np.int64)

    snap_val_epochs: np.ndarray | None = None
    snap_eval_epochs: np.ndarray | None = None
    epoch_to_row: dict[int, int] | None = None
    eff_snap_dir = (
        Path(snapshot_dir) if snapshot_dir else Path(gpu_outputs_dir).parent / "snapshot"
    )
    snap_npz = eff_snap_dir / "gpu_v3_snapshot.npz"
    if bar_epochs is not None and snap_npz.exists():
        with np.load(snap_npz, allow_pickle=False) as sdata:
            if "bar_end_epoch" in sdata and "val_rows" in sdata and "eval_rows" in sdata:
                s_ep = np.asarray(sdata["bar_end_epoch"], dtype=np.int64)
                snap_val_epochs = s_ep[np.asarray(sdata["val_rows"], dtype=np.int64)]
                snap_eval_epochs = s_ep[np.asarray(sdata["eval_rows"], dtype=np.int64)]
                epoch_to_row = {
                    int(ep): i for i, ep in enumerate(np.asarray(bar_epochs, dtype=np.int64).tolist())
                }

    def _scatter(full: np.ndarray, arr: np.ndarray, rows: np.ndarray, epochs_arr: np.ndarray | None) -> bool:
        if arr.ndim != 2 or arr.shape[1] != n_h:
            return False
        if (
            epoch_to_row is not None
            and epochs_arr is not None
            and arr.shape[0] == epochs_arr.size
        ):
            matched = 0
            for src_i, ep in enumerate(epochs_arr.tolist()):
                dst_row = epoch_to_row.get(int(ep))
                if dst_row is not None:
                    full[dst_row] = arr[src_i]
                    matched += 1
            return matched > 0
        if arr.shape[0] == rows.size:
            full[rows] = arr
            return True
        return False

    for model_id in GPU_MODEL_ORDER:
        npz_path = Path(gpu_outputs_dir) / f"{model_id}.npz"
        if not npz_path.exists():
            notes[model_id] = {"status": "missing"}
            continue
        with np.load(npz_path, allow_pickle=False) as data:
            meta_raw = (
                json.loads(str(data["meta_json"][0]))
                if "meta_json" in data
                else {}
            )
            status = str(meta_raw.get("status", "ok"))
            if status != "ok" or "pred_val" not in data or "pred_eval" not in data:
                notes[model_id] = meta_raw or {"status": status}
                continue
            p_val = np.nan_to_num(
                np.asarray(data["pred_val"], dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0
            )
            p_eval = np.nan_to_num(
                np.asarray(data["pred_eval"], dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0
            )
            full = np.full((n_bars, n_h), np.nan, dtype=np.float64)
            ok_val = _scatter(full, p_val, val_idx, snap_val_epochs)
            ok_eval = _scatter(full, p_eval, eval_idx, snap_eval_epochs)
            if not (ok_val and ok_eval):
                notes[model_id] = {
                    "status": "shape_mismatch",
                    "pred_val_shape": list(p_val.shape),
                    "pred_eval_shape": list(p_eval.shape),
                }
                continue
            preds[model_id] = full
            notes[model_id] = meta_raw
    return preds, notes


def _fit_gpu_consensus(
    gpu_preds: Mapping[str, np.ndarray],
    dataset: Any,
    *,
    keys: Sequence[str],
    val_rows: np.ndarray,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Pre-cutoff validation simplex ensemble across completed GPU models."""

    from core.market_intelligence.offer_rent_time_v2 import (
        RentTimeConsensusV2,
        _fit_shrinkage,
    )

    arm_names = tuple(m for m in GPU_MODEL_ORDER if m in gpu_preds)
    if not arm_names:
        return np.zeros((dataset.n_bars, len(keys)), dtype=np.float64), {}
    cons = RentTimeConsensusV2()
    cons.fit(
        {name: gpu_preds[name] for name in arm_names},
        {key: dataset.targets[key] for key in keys},
        val_rows,
        crosses_overnight={
            key: np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
            for key in keys
        },
        arms=arm_names,
    )
    out = np.zeros((dataset.n_bars, len(keys)), dtype=np.float64)
    val_idx = np.asarray(val_rows, dtype=np.int64)
    alphas: dict[str, dict[str, float]] = {}
    for col, key in enumerate(keys):
        ov = np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        w_in = cons.weights.get(key, {}).get("intraday", [])
        w_ov = cons.weights.get(key, {}).get("overnight", [])
        raw_col = np.zeros(dataset.n_bars, dtype=np.float64)
        for idx_arm, arm in enumerate(arm_names):
            wi = float(w_in[idx_arm]) if idx_arm < len(w_in) else 1.0 / len(arm_names)
            wo = float(w_ov[idx_arm]) if idx_arm < len(w_ov) else wi
            raw_col += np.where(ov, wo, wi) * np.nan_to_num(
                gpu_preds[arm][:, col], nan=0.0
            )
        y = np.asarray(dataset.targets[key], dtype=np.float64)
        a_in = _fit_shrinkage(raw_col, y, val_idx[~ov[val_idx]])
        a_ov = _fit_shrinkage(raw_col, y, val_idx[ov[val_idx]])
        alphas[key] = {"intraday": round(a_in, 4), "overnight": round(a_ov, 4)}
        out[:, col] = np.where(ov, a_ov, a_in) * raw_col
    return out, {"arms": list(arm_names), "weights": cons.weights, "alphas": alphas}


def _load_v2_oos_predictions(
    v2_dir: Path,
    *,
    bar_epochs: np.ndarray,
    post: np.ndarray,
    horizons: Sequence[str],
    price_horizons: Sequence[str],
) -> tuple[dict[str, Any], dict[str, np.ndarray], dict[str, dict[str, np.ndarray]]]:
    """Load frozen CPU V2 OOS predictions aligned identically by ``epoch``."""

    import pyarrow.parquet as pq

    v2_results = json.loads(
        (v2_dir / "offer_rent_time_v2_10d_results.json").read_text(encoding="utf-8")
    )
    table = pq.read_table(v2_dir / "predictions_v2_10d.parquet")
    modes = table["mode"].to_pylist()
    hs = table["horizon"].to_pylist()
    epochs_col = table["epoch"].to_pylist()
    models_col = table["model"].to_pylist()
    vals_col = table["value"].to_pylist()

    n_bars = int(bar_epochs.size)
    epoch_to_row = {int(ep): i for i, ep in enumerate(bar_epochs.tolist())}
    h_idx = {h: i for i, h in enumerate(horizons)}

    cpu_bubble: dict[str, np.ndarray] = {}
    cpu_price: dict[str, dict[str, np.ndarray]] = {h: {} for h in price_horizons}
    for mode, h, ep, model, val in zip(modes, hs, epochs_col, models_col, vals_col):
        row = epoch_to_row.get(int(ep))
        if row is None or val is None:
            continue
        v_f = float(val)
        if not math.isfinite(v_f):
            continue
        if mode == "bubble" and h in h_idx:
            arr = cpu_bubble.setdefault(
                str(model), np.full((n_bars, len(horizons)), np.nan, dtype=np.float64)
            )
            arr[row, h_idx[h]] = v_f
        elif mode == "price" and h in cpu_price:
            arr_p = cpu_price[h].setdefault(
                str(model), np.full(n_bars, np.nan, dtype=np.float64)
            )
            arr_p[row] = v_f
    return v2_results, cpu_bubble, cpu_price


def evaluate_rent_time_v3_gpu_vs_cpu(
    *,
    gpu_outputs_dir: str | Path,
    v2_results_dir: str | Path = DEFAULT_V2_OUTPUT_DIR,
    snapshot_dir: str | Path | None = None,
    offers_parquet: str | Path | None = None,
    quotes_parquet: str | Path | None = None,
    ohlcv_db_path: str | Path | None = None,
    stream: Any = None,
    ds_clean: Any = None,
    v2_result: Mapping[str, Any] | None = None,
    ohlcv_fixture: Mapping[str, Any] | None = None,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    price_horizons: Sequence[str] = DEFAULT_PRICE_HORIZONS,
    test_days: int = 10,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_jobs: int = 12,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Compare every GPU V3 model (Single & +TA) side-by-side against all 22 CPU V2 models."""

    from core.market_intelligence.offer_rent_time_v2 import (
        DEFAULT_OHLCV_DB,
        MODEL_KINDS,
        MODEL_LABELS_FA,
        RENT_TIME_MODELS,
        RentTimeMLV2,
        _abshodeh_target_prices,
        _apply_session_blend,
        _chart_series,
        _evaluate_bubble_group,
        _evaluate_price_group,
        _fill_ta_horizons,
        _fit_session_blend,
        _frozen_ta_signals,
        _joint_v2_meta_prices,
        _jsonable,
        _resolve_split,
        build_rent_time_v2_dataset,
        compute_causal_clock_prior,
        nonoverlapping_indices,
        recency_weights,
        HALF_LIFE_DAYS,
        PRIOR_WEIGHT,
        _solve_shrunk_mae_weights,
    )
    from core.market_intelligence.offer_rent_time_v2_chart import SERIES_COLORS

    def _log(msg: str) -> None:
        if progress is not None:
            progress(msg)

    started = time.perf_counter()
    keys = tuple(str(k) for k in horizons)
    price_keys = tuple(str(k) for k in price_horizons if str(k) in set(keys))
    v2_dir = Path(v2_results_dir)
    gpu_dir = Path(gpu_outputs_dir)

    dataset = build_rent_time_v2_dataset(
        offers_parquet=offers_parquet,
        quotes_parquet=quotes_parquet,
        stream=stream,
        ds_clean=ds_clean,
        horizons=keys,
        seq_len=64,
        test_days=int(test_days),
        cutoff_epoch=None if v2_result is not None else DEFAULT_CUTOFF_EPOCH,
    )
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    cutoff_epoch = int(dataset.cutoff_epoch)
    fit_rows, val_rows, max_embargo = _resolve_split(
        dataset,
        cutoff_epoch=cutoff_epoch,
        embargo_seconds=int(embargo_seconds),
        val_fraction=0.15,
    )
    post = np.flatnonzero(bar_epochs > cutoff_epoch)
    columns = {key: i for i, key in enumerate(keys)}

    # --- Load CPU V2 results cleanly ---------------------------------------
    if v2_result is not None:
        v2_json = dict(v2_result)
        cpu_bubble: dict[str, np.ndarray] = {}
        cpu_price: dict[str, dict[str, np.ndarray]] = {h: {} for h in price_keys}
        cs_v2 = v2_json.get("chart_series") or {}
        for h in keys:
            b_models = ((cs_v2.get("bubble") or {}).get(h) or {}).get("models") or {}
            for m_name, vals in b_models.items():
                arr = cpu_bubble.setdefault(
                    m_name, np.full((dataset.n_bars, len(keys)), np.nan, dtype=np.float64)
                )
                for p_i, val in zip(post.tolist(), vals):
                    if val is not None:
                        arr[p_i, columns[h]] = float(val)
        for h in price_keys:
            p_models = ((cs_v2.get("price") or {}).get(h) or {}).get("models") or {}
            for m_name, vals in p_models.items():
                arr_p = cpu_price[h].setdefault(
                    m_name, np.full(dataset.n_bars, np.nan, dtype=np.float64)
                )
                for p_i, val in zip(post.tolist(), vals):
                    if val is not None:
                        arr_p[p_i] = float(val)
    else:
        v2_json, cpu_bubble, cpu_price = _load_v2_oos_predictions(
            v2_dir,
            bar_epochs=bar_epochs,
            post=post,
            horizons=keys,
            price_horizons=price_keys,
        )
        v2_last_bar = v2_json.get("last_bar_epoch")
        if v2_last_bar is not None:
            post = post[bar_epochs[post] <= int(v2_last_bar)]

    # --- Load GPU V3 predictions + validation consensus --------------------
    gpu_raw_preds, gpu_notes = _load_gpu_model_predictions(
        gpu_dir,
        n_bars=dataset.n_bars,
        horizons=keys,
        val_rows=val_rows,
        eval_rows=post,
        bar_epochs=bar_epochs,
        snapshot_dir=snapshot_dir,
    )
    gpu_cons, gpu_cons_info = _fit_gpu_consensus(
        gpu_raw_preds, dataset, keys=keys, val_rows=val_rows
    )
    gpu_preds: dict[str, np.ndarray] = dict(gpu_raw_preds)
    if gpu_raw_preds:
        gpu_preds["rent_gpu_consensus"] = gpu_cons

    # Merge bubble predictions (CPU V2 + GPU V3)
    bubble_preds: dict[str, np.ndarray] = {}
    bubble_preds.update(cpu_bubble)
    bubble_preds.update(gpu_preds)

    bubble_order = [m for m in GPU_ALL_BUBBLE_MODELS if m in bubble_preds]
    bubble_order += [m for m in bubble_preds if m not in bubble_order]
    bubble_models = tuple(bubble_order)

    # --- Bubble leaderboards (pure single mode) ----------------------------
    parity = np.nan_to_num(
        np.asarray(dataset.ds_clean.parity_price_toman, dtype=np.float64), nan=0.0
    )
    bubble_targets = {key: dataset.targets[key] for key in keys}
    resolved = {key: post[np.isfinite(bubble_targets[key][post])] for key in keys}
    nonoverlap = {
        key: nonoverlapping_indices(bar_epochs, dataset.maturity[key], resolved[key])
        for key in keys
    }
    bubble_groups: dict[str, dict[str, np.ndarray]] = {
        f"all ({'+'.join(keys)})": resolved
    }
    for key in keys:
        bubble_groups[key] = {key: resolved[key]}
    bubble_groups["nonoverlapping"] = nonoverlap
    bubble_leaderboards = {
        group: _evaluate_bubble_group(
            tuple(rows_by_key.keys()),
            columns,
            rows_by_key,
            bubble_targets,
            parity,
            bubble_preds,
            bubble_models,
        )
        for group, rows_by_key in bubble_groups.items()
    }

    # --- Frozen TA signals for GPU Combined (+TA) & Joint V3 GPU Meta ------
    ta_signals: dict[str, dict[str, np.ndarray]] = {}
    if price_keys and ohlcv_fixture is None:
        eff_ohlcv = ohlcv_db_path or DEFAULT_OHLCV_DB
        ta_signals, ta_notes = _frozen_ta_signals(
            eff_ohlcv,
            bar_epochs,
            price_keys,
            cutoff_epoch=cutoff_epoch,
            train_idx=fit_rows,
            val_idx=val_rows,
            seed=int(seed),
            n_jobs=int(n_jobs),
            progress=progress,
        )
    else:
        ta_notes = {"ta": "synthetic ohlcv_fixture: TA skipped"}

    # Fit fast RentTimeMLV2 (1.5s) ONLY to feed Joint V3 Meta pre-cutoff val_rows
    ml_val = RentTimeMLV2(n_jobs=min(int(n_jobs), 6), seed=int(seed))
    w_full = np.ones(dataset.n_bars, dtype=np.float64)
    if fit_rows.size:
        w_full[fit_rows] = recency_weights(
            bar_epochs[fit_rows], float(bar_epochs[fit_rows[-1]])
        )
    ov_by_key = {
        key: np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        for key in keys
    }
    ml_val.fit(
        dataset.X,
        {key: dataset.targets[key] for key in keys},
        fit_rows,
        val_rows=val_rows,
        sample_weight=w_full,
        crosses_overnight=ov_by_key,
    )
    ml_val_preds = ml_val.predict(dataset.X, crosses_overnight=ov_by_key)

    absh = np.asarray(dataset.ds_clean.channel_price_toman, dtype=np.float64)
    origin_price = np.where(np.isfinite(absh) & (absh > 0.0), absh, np.nan)
    parity_key = np.asarray(dataset.ds_clean.parity_price_toman, dtype=np.float64)
    bubble_key = np.asarray(dataset.ds_clean.bubble_bps, dtype=np.float64)

    price_frames: dict[str, dict[str, Any]] = {}
    gpu_combined_models: list[str] = []
    for key in price_keys:
        col = columns[key]
        ov_key = np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        _tidx, target_price, returns = _abshodeh_target_prices(dataset, key)
        prices: dict[str, np.ndarray] = dict(cpu_price.get(key) or {})

        # Single prices for all GPU models
        for gm in gpu_preds:
            delta = np.nan_to_num(gpu_preds[gm][:, col], nan=0.0)
            prices[gm] = parity_key * np.exp((bubble_key + delta) / BPS)

        ta = ta_signals.get(key)
        if ta is not None:
            ta_ens = np.asarray(ta["herat_ens"], dtype=np.float64)
            val_ok = val_rows[np.isfinite(returns[val_rows])]
            for gm, cm in GPU_ALL_COMBINED_MAP.items():
                if gm not in gpu_preds:
                    continue
                delta = np.nan_to_num(gpu_preds[gm][:, col], nan=0.0)
                w_blend = _fit_session_blend(delta, ta_ens, returns, val_ok, ov_key)
                comb_ret = _apply_session_blend(delta, ta_ens, w_blend, ov_key)
                prices[cm] = origin_price * np.exp(comb_ret / BPS)
                if cm not in gpu_combined_models:
                    gpu_combined_models.append(cm)

            # Joint V3 GPU Meta: combines best GPU neural + GPU consensus + CPU ML V2 + TA + clock
            best_gpu_sig = (
                gpu_preds["rent_neural_v3_gpu"][:, col]
                if "rent_neural_v3_gpu" in gpu_preds
                else np.zeros(dataset.n_bars, dtype=np.float64)
            )
            cons_gpu_sig = (
                gpu_preds["rent_gpu_consensus"][:, col]
                if "rent_gpu_consensus" in gpu_preds
                else best_gpu_sig
            )
            ml_sig = ml_val_preds[:, col]
            clock = compute_causal_clock_prior(
                bar_epochs,
                np.nan_to_num(np.asarray(returns, dtype=np.float64), nan=0.0),
                np.where(
                    np.asarray(dataset.labels[key].maturity_epoch, dtype=np.int64) > 0,
                    np.asarray(dataset.labels[key].maturity_epoch, dtype=np.int64),
                    np.iinfo(np.int64).max,
                ),
                half_life_days=float(HALF_LIFE_DAYS),
                prior_weight=float(PRIOR_WEIGHT),
            )
            mat = np.nan_to_num(
                np.column_stack(
                    [
                        np.asarray(best_gpu_sig, dtype=np.float64),
                        np.asarray(cons_gpu_sig, dtype=np.float64),
                        np.asarray(ml_sig, dtype=np.float64),
                        np.asarray(ta["herat_rule"], dtype=np.float64),
                        np.asarray(ta["her_lgb"], dtype=np.float64),
                        np.asarray(ta["xau_lgb"], dtype=np.float64),
                        clock,
                    ]
                ),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            )
            w_meta: dict[str, np.ndarray] = {
                "intraday": np.array([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
                "overnight": np.array([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
            }
            usable = np.asarray(val_rows, dtype=np.int64)
            usable = usable[np.isfinite(returns[usable])] if usable.size else usable
            if usable.size:
                for sess, sel in (("intraday", ~ov_key[usable]), ("overnight", ov_key[usable])):
                    chosen = usable[sel]
                    if chosen.size >= 15:
                        w_meta[sess] = _solve_shrunk_mae_weights(
                            mat[chosen], returns[chosen], min_weight_sum=0.0
                        )
            pred_ret = np.where(
                ov_key, mat @ w_meta["overnight"], mat @ w_meta["intraday"]
            )
            prices["joint_v3_gpu_meta"] = origin_price * np.exp(pred_ret / BPS)
            if "joint_v3_gpu_meta" not in gpu_combined_models:
                gpu_combined_models.append("joint_v3_gpu_meta")

        resolved_p = post[np.isfinite(target_price[post]) & np.isfinite(origin_price[post])]
        nonov_p = nonoverlapping_indices(bar_epochs, dataset.maturity[key], resolved_p)
        price_frames[key] = {
            "rows": resolved_p,
            "nonoverlapping": nonov_p,
            "actual": target_price,
            "origin": origin_price,
            "overnight": ov_key,
            "prices": prices,
        }

    all_price_models = []
    for key in price_frames:
        for m in price_frames[key]["prices"]:
            if m not in all_price_models:
                all_price_models.append(m)
    price_models = tuple(all_price_models)

    price_leaderboards: dict[str, Any] = {}
    if price_frames:
        pooled_p = f"all ({'+'.join(price_frames.keys())})"
        price_groups: dict[str, dict[str, np.ndarray]] = {
            pooled_p: {k: f["rows"] for k, f in price_frames.items()}
        }
        for k, f in price_frames.items():
            price_groups[k] = {k: f["rows"]}
        price_groups["intraday"] = {
            k: f["rows"][~f["overnight"][f["rows"]]] for k, f in price_frames.items()
        }
        price_groups["overnight"] = {
            k: f["rows"][f["overnight"][f["rows"]]] for k, f in price_frames.items()
        }
        price_groups["nonoverlapping"] = {
            k: f["nonoverlapping"] for k, f in price_frames.items()
        }
        for group, rows_by_key in price_groups.items():
            g_keys = tuple(rows_by_key.keys())
            g_models = tuple(
                m
                for m in price_models
                if all(m in price_frames[k]["prices"] for k in g_keys)
            )
            price_leaderboards[group] = _evaluate_price_group(
                g_keys, rows_by_key, price_frames, g_models
            )
        for group, rows in price_leaderboards.items():
            leader = rows[0] if rows else {}
            _log(
                f"price leaderboard [{group}]: {leader.get('model')} "
                f"MAE={leader.get('mae_toman')} T skill={leader.get('skill_pct')}%"
            )

    merged_labels = {**MODEL_LABELS_FA, **GPU_MODEL_LABELS_FA}
    merged_kinds = {**MODEL_KINDS, **GPU_MODEL_KINDS}
    merged_colors = {**SERIES_COLORS, **GPU_SERIES_COLORS}

    bubble_pooled_key = f"all ({'+'.join(keys)})"
    price_pooled_key = (
        f"all ({'+'.join(price_frames.keys())})" if price_frames else "all"
    )
    chart_series = _chart_series(
        dataset,
        price_frames=price_frames,
        bubble_preds=bubble_preds,
        bubble_models=bubble_models,
        price_models=price_models,
        keys=keys,
        price_keys=price_keys,
        post=post,
        bubble_leaderboards=bubble_leaderboards,
        price_leaderboards=price_leaderboards,
        bubble_pooled_key=bubble_pooled_key,
        price_pooled_key=price_pooled_key,
    )
    for m_name, entry in (chart_series.get("model_meta") or {}).items():
        if m_name in merged_labels:
            entry["label_fa"] = merged_labels[m_name]
        if m_name in merged_kinds:
            entry["kind"] = merged_kinds[m_name]

    # Compute CPU vs GPU gate comparison
    price_pooled = price_leaderboards.get(price_pooled_key, [])
    by_p = {r.get("model"): r for r in price_pooled}
    cpu_champ_mae = (by_p.get("joint_v2_meta") or {}).get("mae_toman")
    best_gpu_combined = None
    best_gpu_model = None
    for cm in gpu_combined_models:
        row = by_p.get(cm)
        if row and row.get("mae_toman") is not None:
            if best_gpu_combined is None or float(row["mae_toman"]) < best_gpu_combined:
                best_gpu_combined = float(row["mae_toman"])
                best_gpu_model = cm
    gpu_single_rows = [
        r
        for r in bubble_leaderboards.get(bubble_pooled_key, [])
        if r.get("model") in gpu_preds
    ]
    gpu_single_positive = any(
        r.get("skill_pct") is not None and float(r["skill_pct"]) > 0.0
        for r in gpu_single_rows
    )
    gpu_beats_cpu = bool(
        best_gpu_combined is not None
        and cpu_champ_mae is not None
        and best_gpu_combined < float(cpu_champ_mae)
    )
    verdict = (
        "PASS_PROMOTE_CANDIDATE"
        if (gpu_single_positive and gpu_beats_cpu)
        else ("RESEARCH_COMPLEMENTARY_ONLY" if gpu_single_positive else "HOLD")
    )
    promotion_gate = {
        "single_mode_bubble_positive": bool(gpu_single_positive),
        "combined_price_beats_bubble_v2_ta": gpu_beats_cpu,
        "fast_cpu_runtime": True,
        "verdict": verdict,
        "best_combined_model": best_gpu_model,
        "best_combined_mae_toman": best_gpu_combined,
        "bubble_v2_ta_mae_toman": cpu_champ_mae,
        "cpu_champion_mae_toman": cpu_champ_mae,
        "rent_time_seconds": round(
            float(sum(float(n.get("elapsed_sec") or 0.0) for n in gpu_notes.values())),
            1,
        ),
    }

    result = {
        "study": GPU_STUDY,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_epoch": int(time.time()),
        "test_days": int(test_days),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[post[-1]]) if post.size else int(bar_epochs[-1]),
        "embargo_seconds": int(max_embargo),
        "horizons": list(keys),
        "horizon_minutes": dict(dataset.horizon_minutes),
        "price_horizons": list(price_keys),
        "feature_count": int(dataset.n_features),
        "sequence_len": SEQ_LEN_V3,
        "splits": {
            "n_fit": int(fit_rows.size),
            "n_val": int(val_rows.size),
            "n_eval": int(post.size),
        },
        "gpu_models": gpu_notes,
        "gpu_consensus": gpu_cons_info,
        "baseline_notes": {**(v2_json.get("baseline_notes") or {}), **ta_notes},
        "bubble_leaderboards": bubble_leaderboards,
        "price_leaderboards": price_leaderboards,
        "promotion_gate": promotion_gate,
        "chart_series": chart_series,
        "model_labels": merged_labels,
        "model_kinds": merged_kinds,
        "series_colors": merged_colors,
        "coded_rent": v2_json.get("coded_rent") or {},
        "rent_time": v2_json.get("rent_time") or {},
        "timing_seconds": {
            "eval_total": time.perf_counter() - started,
            **{
                f"gpu_{k}": float(v.get("elapsed_sec") or 0.0)
                for k, v in gpu_notes.items()
                if isinstance(v, Mapping) and v.get("elapsed_sec") is not None
            },
        },
    }
    return _jsonable(result)


def render_v3_gpu_report_md(result: Mapping[str, Any]) -> str:
    """Render CPU-vs-GPU Markdown comparison report."""

    from core.market_intelligence.offer_rent_time_v2_chart import (
        render_offer_rent_time_v2_report_md,
    )

    base_md = render_offer_rent_time_v2_report_md(result)
    labels = result.get("model_labels") or GPU_MODEL_LABELS_FA
    lines = [
        "# مقایسه GPU (RTX 3050 Ti) در برابر CPU سرور · RentTime V3 (۱۰ روز خارج از نمونه)",
        "",
        "## خلاصه اجرای مدل‌های GPU",
        "",
        "| مدل | وضعیت | زمان (ثانیه) | بیشینه VRAM (MiB) | آلفا / توضیح |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for m_id, info in (result.get("gpu_models") or {}).items():
        if not isinstance(info, Mapping):
            continue
        lines.append(
            f"| {labels.get(m_id, m_id)} (`{m_id}`) | {info.get('status', '—')} | "
            f"{info.get('elapsed_sec', '—')} | {info.get('peak_vram_mib', '—')} | "
            f"{info.get('mode', info.get('error', 'OK'))} |"
        )
    lines.append("")
    return "\n".join(lines) + "\n" + base_md


def write_rent_time_v3_gpu_outputs(
    output_dir: str | Path, result: Mapping[str, Any]
) -> dict[str, Path]:
    """Write ``chart.html``, ``report.md``, ``results.json``, ``predictions.parquet``."""

    from core.market_intelligence.offer_rent_time_v2_chart import (
        render_offer_rent_time_v2_chart_html,
        write_predictions_v2_parquet,
    )

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    chart_path = out_dir / "offer_rent_time_v3_gpu_10d_chart.html"
    report_path = out_dir / "offer_rent_time_v3_gpu_10d_report.md"
    results_path = out_dir / "offer_rent_time_v3_gpu_10d_results.json"
    parquet_path = out_dir / "predictions_v3_gpu_10d.parquet"

    chart_html = render_offer_rent_time_v2_chart_html(result).replace(
        "<title>رانت و زمان تهران V2 · نمودار یکپارچهٔ همهٔ مدل‌ها (۱۰ روز)</title>",
        "<title>مقایسه GPU و CPU · رانت و زمان تهران V3 (۱۰ روز)</title>",
    )
    chart_path.write_text(chart_html, encoding="utf-8")
    report_path.write_text(render_v3_gpu_report_md(result), encoding="utf-8")
    results_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_predictions_v2_parquet(parquet_path, result)
    return {
        "chart": chart_path,
        "report": report_path,
        "results": results_path,
        "predictions": parquet_path,
    }


__all__ = [
    "DEFAULT_CUTOFF_EPOCH",
    "DEFAULT_EMBARGO_SECONDS",
    "DEFAULT_HORIZONS",
    "DEFAULT_PRICE_HORIZONS",
    "DEFAULT_V2_OUTPUT_DIR",
    "DEFAULT_V3_OUTPUT_DIR",
    "GPU_MODEL_KINDS",
    "GPU_MODEL_LABELS_FA",
    "GPU_MODEL_ORDER",
    "GPU_SERIES_COLORS",
    "GPU_STUDY",
    "MAX_PROMPT_OFFERS_V3",
    "OfferRentTimeV3GPUNet",
    "OfferSeqV3GPUNet",
    "SEQ_LEN_V3",
    "build_causal_rent_prompts",
    "evaluate_rent_time_v3_gpu_vs_cpu",
    "export_gpu_v3_snapshot",
    "render_v3_gpu_report_md",
    "write_rent_time_v3_gpu_outputs",
]
