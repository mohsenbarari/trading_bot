"""Standalone GPU training worker for Herat Pattern + TA V2 (RTX 3050 Ti).

Models trained strictly on sanitized ``herat_v2_snapshot.npz``:
1. ``herat_chronos2_gpu``: ``amazon/chronos-2`` multivariate 7-series 5m zero-shot
   forecast (L=128 -> future 6/12/48/144 bars) combined with causal Ridge on
   Herat domain + TA V2 covariates (fitted on ``fit_rows``, shrunk on ``val_rows``).
2. ``herat_conv_transformer_gpu``: Multi-scale causal Conv1d (k=3,7,15) +
   3-layer Pre-Norm Transformer (L=128, d_model=96) + FiLM Tehran Clock +
   dual intraday/overnight 4-horizon heads (5 seeds, SmoothL1 loss).

NEVER uses ``torch.compile`` on 16 GiB WSL2 laptops (disables Dynamo before import).
"""

from __future__ import annotations

import os

os.environ.setdefault("TORCH_COMPILE_DISABLE", "1")
os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
os.environ.setdefault("TORCHINDUCTOR_COMPILE_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import argparse
import json
import math
from pathlib import Path
import time
from typing import Any, Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

HORIZON_STEPS: tuple[int, ...] = (6, 12, 48, 144)  # 30m, 60m, 240m, 12h on 5m bars
BPS = 10_000.0


def _reset_vram(device: torch.device) -> None:
    if device.type == "cuda":
        torch.zeros(1, device=device)
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()


def _peak_vram_mib(device: torch.device) -> float:
    if device.type != "cuda":
        return 0.0
    torch.cuda.synchronize()
    return round(float(torch.cuda.max_memory_allocated()) / (1024.0 ** 2), 1)


def _fit_shrinkage_alpha(raw: np.ndarray, target: np.ndarray, idx: np.ndarray) -> float:
    if idx.size < 8:
        return 1.0
    ok = idx[np.isfinite(raw[idx]) & np.isfinite(target[idx])]
    if ok.size < 8:
        return 1.0
    best_a, best_mae = 1.0, math.inf
    for a in np.linspace(0.0, 1.0, 21):
        mae = float(np.mean(np.abs(a * raw[ok] - target[ok])))
        if mae < best_mae - 1e-12:
            best_a, best_mae = float(a), mae
    return float(np.clip(best_a, 0.0, 1.0))


def _session_shrink(
    raw: np.ndarray,
    targets: np.ndarray,
    overnight: np.ndarray,
    val_rows: np.ndarray,
) -> tuple[np.ndarray, dict[str, dict[str, float]]]:
    pred = np.zeros_like(raw, dtype=np.float64)
    alphas: dict[str, dict[str, float]] = {}
    val = np.asarray(val_rows, dtype=np.int64)
    n_h = raw.shape[1]
    for col in range(n_h):
        y = targets[:, col]
        ov = overnight[:, col].astype(bool)
        ok = val[np.isfinite(y[val])]
        a_in = _fit_shrinkage_alpha(raw[:, col], y, ok[~ov[ok]])
        a_ov = _fit_shrinkage_alpha(raw[:, col], y, ok[ov[ok]])
        alphas[str(col)] = {"intraday": round(a_in, 4), "overnight": round(a_ov, 4)}
        pred[:, col] = np.where(ov, a_ov, a_in) * raw[:, col]
    return pred, alphas


def _build_sequence_tensor(
    mv_closes: np.ndarray,
    X_all: np.ndarray,
    bar_idx: np.ndarray,
    seq_len: int,
    *,
    mv_scale: np.ndarray,
    x_mean: np.ndarray,
    x_std: np.ndarray,
) -> np.ndarray:
    """Assemble causal ``(N, seq_len, C)`` tensor of log-returns + top standardized features."""

    n_total, n_mv = mv_closes.shape
    # Use log-returns wrt previous bar + cumulative log-return wrt bar end-1 + compact normalized features
    # Keep channel count modest (~24) so RTX 3050 Ti trains 5 seeds in ~2-3 minutes
    n_feat_keep = min(X_all.shape[1], 24)
    n_ch = n_mv + 1 + n_feat_keep
    out = np.zeros((bar_idx.size, seq_len, n_ch), dtype=np.float32)

    # Precompute 1-bar log returns for all mv series (safe strictly <= t)
    log_mv = np.log(np.maximum(mv_closes.astype(np.float64), 1.0))
    ret_mv = np.zeros((n_total, n_mv), dtype=np.float32)
    if n_total > 1:
        ret_mv[1:] = np.clip(
            BPS * (log_mv[1:] - log_mv[:-1]) / np.maximum(mv_scale, 1.0),
            -6.0,
            6.0,
        ).astype(np.float32)
    # Zero out step transitions where companion was still 0.0 before first observation
    for c in range(n_mv):
        zero_mask = mv_closes[:, c] <= 0.0
        ret_mv[zero_mask, c] = 0.0
        if n_total > 1:
            ret_mv[1:][zero_mask[:-1], c] = 0.0

    Xs = np.clip((X_all[:, :n_feat_keep].astype(np.float64) - x_mean[:n_feat_keep]) / x_std[:n_feat_keep], -6.0, 6.0).astype(np.float32)

    for i, t in enumerate(bar_idx.tolist()):
        start = max(0, int(t) - seq_len + 1)
        length = int(t) - start + 1
        pad = seq_len - length
        out[i, pad:, :n_mv] = ret_mv[start : t + 1]
        # Normalized price deviation from local anchor at end of window
        anchor = max(float(mv_closes[t, 0]), 1.0)
        rel_p = np.clip(BPS * np.log(np.maximum(mv_closes[start : t + 1, 0], 1.0) / anchor) / 50.0, -6.0, 6.0)
        out[i, pad:, n_mv] = rel_p.astype(np.float32)
        out[i, pad:, n_mv + 1 :] = Xs[start : t + 1]
    return out


class _CausalConv1d(nn.Module):
    def __init__(self, c_in: int, c_out: int, kernel_size: int) -> None:
        super().__init__()
        self.pad = int(kernel_size) - 1
        self.conv = nn.Conv1d(c_in, c_out, kernel_size)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (B, C, L) -> causal left padding only
        if self.pad > 0:
            x = F.pad(x, (self.pad, 0))
        return self.conv(x)


class HeratConvTransformerNet(nn.Module):
    """Multi-scale causal Conv1d + Pre-Norm Transformer + FiLM Clock + Dual Heads."""

    def __init__(
        self,
        seq_channels: int,
        static_dim: int,
        *,
        d_model: int = 96,
        n_heads: int = 4,
        n_layers: int = 3,
        n_horizons: int = 4,
        dropout: float = 0.25,
    ) -> None:
        super().__init__()
        c_branch = d_model // 3
        c_rem = d_model - 2 * c_branch
        self.conv3 = _CausalConv1d(seq_channels, c_branch, 3)
        self.conv7 = _CausalConv1d(seq_channels, c_branch, 7)
        self.conv15 = _CausalConv1d(seq_channels, c_rem, 15)
        self.seq_norm = nn.LayerNorm(d_model)
        self.pos_emb = nn.Parameter(torch.zeros(1, 256, d_model))
        enc_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=2 * d_model,
            dropout=dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(
            enc_layer, num_layers=n_layers, enable_nested_tensor=False
        )

        self.static_proj = nn.Sequential(
            nn.LayerNorm(static_dim),
            nn.Linear(static_dim, d_model),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, d_model),
        )
        self.clock_film = nn.Linear(6, 2 * d_model)
        self.fuse = nn.Sequential(
            nn.LayerNorm(2 * d_model),
            nn.Linear(2 * d_model, d_model),
            nn.GELU(),
            nn.Dropout(dropout),
        )
        self.head_intraday = nn.Linear(d_model, n_horizons)
        self.head_overnight = nn.Linear(d_model, n_horizons)

    def forward(
        self,
        x_seq: torch.Tensor,
        x_static: torch.Tensor,
        clock_feat: torch.Tensor,
        overnight: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        b, l, _ = x_seq.shape
        xt = x_seq.transpose(1, 2)
        h = torch.cat([self.conv3(xt), self.conv7(xt), self.conv15(xt)], dim=1).transpose(1, 2)
        h = F.gelu(self.seq_norm(h))
        if l <= self.pos_emb.shape[1]:
            h = h + self.pos_emb[:, :l, :]
        # Strict causal upper-triangular mask
        mask = torch.triu(torch.ones((l, l), device=h.device, dtype=torch.bool), diagonal=1)
        h_enc = self.encoder(h, mask=mask)
        # Take last token safely even for l == 1
        seq_repr = h_enc[:, -1, :]

        st = self.static_proj(x_static)
        gamma, beta = self.clock_film(clock_feat).chunk(2, dim=-1)
        st = st * (1.0 + 0.25 * torch.tanh(gamma)) + 0.25 * beta

        fused = self.fuse(torch.cat([seq_repr, st], dim=-1))
        out_in = self.head_intraday(fused)
        out_ov = self.head_overnight(fused)
        if overnight is not None:
            ov = overnight.to(dtype=torch.bool)
            out = torch.where(ov, out_ov, out_in)
            return out, out_in
        return out_in, out_ov


def _clock_features(hour: np.ndarray, weekday: np.ndarray, jalali_day: np.ndarray) -> np.ndarray:
    ha = 2.0 * np.pi * hour.astype(np.float64) / 24.0
    wa = 2.0 * np.pi * weekday.astype(np.float64) / 7.0
    ja = 2.0 * np.pi * jalali_day.astype(np.float64) / 30.0
    return np.column_stack(
        [np.sin(ha), np.cos(ha), np.sin(wa), np.cos(wa), np.sin(ja), np.cos(ja)]
    ).astype(np.float32)


def run_herat_conv_transformer(
    snap: Mapping[str, np.ndarray],
    device: torch.device,
    *,
    seeds: Sequence[int] = (0, 1, 2, 3, 4),
    epochs: int = 24,
    batch_size: int = 128,
) -> dict[str, Any]:
    """Train 5-seed ``HeratConvTransformerNet`` on GPU and predict val+eval."""

    t0 = time.perf_counter()
    _reset_vram(device)

    mv_closes = np.asarray(snap["mv_closes"], dtype=np.float32)
    X_all = np.asarray(snap["X_all"], dtype=np.float32)
    horizons = [str(h) for h in snap["horizons"].tolist()]
    fit_rows = np.asarray(snap["fit_rows"], dtype=np.int64)
    val_rows = np.asarray(snap["val_rows"], dtype=np.int64)
    eval_rows = np.asarray(snap["eval_rows"], dtype=np.int64)
    seq_len = int(snap["seq_len"][0])
    ep = np.asarray(snap["bar_epoch"], dtype=np.int64)

    targets = np.column_stack([np.asarray(snap[f"targets_{h}"], dtype=np.float64) for h in horizons])
    overnight = np.column_stack([np.asarray(snap[f"overnight_{h}"], dtype=bool) for h in horizons])
    clock_all = _clock_features(snap["time_hour"], snap["time_weekday"], snap["time_jalali_day"])

    x_mean = np.mean(X_all[fit_rows].astype(np.float64), axis=0)
    x_std = np.std(X_all[fit_rows].astype(np.float64), axis=0)
    x_std = np.where(x_std < 1e-6, 1.0, x_std)
    Xs_all = np.clip((X_all.astype(np.float64) - x_mean) / x_std, -6.0, 6.0).astype(np.float32)

    log_mv = np.log(np.maximum(mv_closes[fit_rows].astype(np.float64), 1.0))
    mv_scale = np.ones(mv_closes.shape[1], dtype=np.float64)
    if fit_rows.size > 2:
        mv_scale = np.maximum(np.std(BPS * np.diff(log_mv, axis=0), axis=0), 5.0)

    X_seq_fit = _build_sequence_tensor(mv_closes, X_all, fit_rows, seq_len, mv_scale=mv_scale, x_mean=x_mean, x_std=x_std)
    X_seq_val = _build_sequence_tensor(mv_closes, X_all, val_rows, seq_len, mv_scale=mv_scale, x_mean=x_mean, x_std=x_std)
    X_seq_ev = _build_sequence_tensor(mv_closes, X_all, eval_rows, seq_len, mv_scale=mv_scale, x_mean=x_mean, x_std=x_std)

    y_fit = targets[fit_rows]
    ov_fit = overnight[fit_rows]
    mask_fit = np.isfinite(y_fit)

    y_scale = np.nanstd(y_fit, axis=0)
    y_scale = np.where(np.isfinite(y_scale) & (y_scale > 5.0), y_scale, 25.0)

    raw_val_seeds: list[np.ndarray] = []
    raw_ev_seeds: list[np.ndarray] = []
    seed_logs: list[dict[str, Any]] = []

    val_seq_t = torch.from_numpy(X_seq_val).to(device)
    val_st_t = torch.from_numpy(Xs_all[val_rows]).to(device)
    val_ck_t = torch.from_numpy(clock_all[val_rows]).to(device)
    val_ov_t = torch.from_numpy(overnight[val_rows]).to(device)
    y_val = targets[val_rows]

    ev_seq_t = torch.from_numpy(X_seq_ev).to(device)
    ev_st_t = torch.from_numpy(Xs_all[eval_rows]).to(device)
    ev_ck_t = torch.from_numpy(clock_all[eval_rows]).to(device)
    ev_ov_t = torch.from_numpy(overnight[eval_rows]).to(device)

    for sd in seeds:
        torch.manual_seed(int(sd))
        np.random.seed(int(sd))
        model = HeratConvTransformerNet(
            seq_channels=X_seq_fit.shape[2],
            static_dim=Xs_all.shape[1],
            d_model=96,
            n_heads=4,
            n_layers=3,
            n_horizons=len(horizons),
            dropout=0.25,
        ).to(device)
        opt = torch.optim.AdamW(model.parameters(), lr=8e-4, weight_decay=2e-2)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(epochs, 1), eta_min=8e-5)

        best_val_mae = math.inf
        best_state: dict[str, torch.Tensor] | None = None
        rng = np.random.default_rng(int(sd))
        scale_t = torch.tensor(y_scale, device=device, dtype=torch.float32)

        for ep_i in range(epochs):
            model.train()
            perm = rng.permutation(fit_rows.size)
            for s in range(0, fit_rows.size, batch_size):
                b = perm[s : s + batch_size]
                if b.size < 4:
                    continue
                xb = torch.from_numpy(X_seq_fit[b]).to(device)
                xs = torch.from_numpy(Xs_all[fit_rows[b]]).to(device)
                xc = torch.from_numpy(clock_all[fit_rows[b]]).to(device)
                xov = torch.from_numpy(ov_fit[b]).to(device)
                yb = torch.from_numpy(np.nan_to_num(y_fit[b], nan=0.0).astype(np.float32)).to(device)
                mb = torch.from_numpy(mask_fit[b].astype(np.float32)).to(device)

                opt.zero_grad(set_to_none=True)
                pred, _ = model(xb, xs, xc, xov)
                diff = (pred - yb) / scale_t
                loss_mat = F.smooth_l1_loss(diff, torch.zeros_like(diff), beta=0.5, reduction="none") * mb
                loss = loss_mat.sum() / torch.clamp(mb.sum(), min=1.0)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
            sched.step()

            model.eval()
            with torch.no_grad():
                p_val_parts: list[np.ndarray] = []
                for s in range(0, val_rows.size, 256):
                    pv, _ = model(
                        val_seq_t[s : s + 256],
                        val_st_t[s : s + 256],
                        val_ck_t[s : s + 256],
                        val_ov_t[s : s + 256],
                    )
                    p_val_parts.append(pv.cpu().numpy())
                p_val_np = np.vstack(p_val_parts) if p_val_parts else np.zeros((0, len(horizons)))
                v_mask = np.isfinite(y_val)
                val_mae = float(np.mean(np.abs(p_val_np[v_mask] - y_val[v_mask]))) if v_mask.any() else math.inf
                if val_mae < best_val_mae - 1e-6:
                    best_val_mae = val_mae
                    best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}

        if best_state is not None:
            model.load_state_dict({k: v.to(device) for k, v in best_state.items()})
        model.eval()
        with torch.no_grad():
            vp, ep_parts = [], []
            for s in range(0, val_rows.size, 256):
                pv, _ = model(val_seq_t[s : s + 256], val_st_t[s : s + 256], val_ck_t[s : s + 256], val_ov_t[s : s + 256])
                vp.append(pv.cpu().numpy())
            for s in range(0, eval_rows.size, 256):
                pe, _ = model(ev_seq_t[s : s + 256], ev_st_t[s : s + 256], ev_ck_t[s : s + 256], ev_ov_t[s : s + 256])
                ep_parts.append(pe.cpu().numpy())
        raw_val_seeds.append(np.vstack(vp) if vp else np.zeros((0, len(horizons))))
        raw_ev_seeds.append(np.vstack(ep_parts) if ep_parts else np.zeros((0, len(horizons))))
        seed_logs.append({"seed": int(sd), "best_val_mae_bps": round(best_val_mae, 3)})
        print(f"[herat_conv_transformer_gpu] seed={sd} best_val_mae={best_val_mae:.3f} bps", flush=True)

    raw_val = np.mean(raw_val_seeds, axis=0)
    raw_ev = np.mean(raw_ev_seeds, axis=0)
    full_raw = np.zeros((ep.size, len(horizons)), dtype=np.float64)
    full_raw[val_rows] = raw_val
    full_raw[eval_rows] = raw_ev
    shrunk_full, alphas = _session_shrink(full_raw, targets, overnight, val_rows)

    peak_vram = _peak_vram_mib(device)
    elapsed = round(time.perf_counter() - t0, 1)
    return {
        "raw_val": raw_val,
        "raw_eval": raw_ev,
        "pred_val": shrunk_full[val_rows],
        "pred_eval": shrunk_full[eval_rows],
        "val_epochs": ep[val_rows],
        "eval_epochs": ep[eval_rows],
        "meta": {
            "status": "ok",
            "mode": f"conv_transformer_l128_seeds={len(seeds)}",
            "elapsed_sec": elapsed,
            "peak_vram_mib": peak_vram,
            "seeds": seed_logs,
            "alphas": alphas,
        },
    }


def run_herat_chronos2(
    snap: Mapping[str, np.ndarray],
    device: torch.device,
    *,
    batch_size: int = 16,
    ctx_len: int = 128,
) -> dict[str, Any]:
    """Run ``amazon/chronos-2`` multivariate zero-shot forecast + causal Ridge on Herat V2."""

    from chronos import BaseChronosPipeline
    from sklearn.linear_model import RidgeCV

    t0 = time.perf_counter()
    _reset_vram(device)

    mv_closes = np.asarray(snap["mv_closes"], dtype=np.float64)
    X_all = np.asarray(snap["X_all"], dtype=np.float64)
    horizons = [str(h) for h in snap["horizons"].tolist()]
    fit_rows = np.asarray(snap["fit_rows"], dtype=np.int64)
    val_rows = np.asarray(snap["val_rows"], dtype=np.int64)
    eval_rows = np.asarray(snap["eval_rows"], dtype=np.int64)
    ep = np.asarray(snap["bar_epoch"], dtype=np.int64)

    targets = np.column_stack([np.asarray(snap[f"targets_{h}"], dtype=np.float64) for h in horizons])
    overnight = np.column_stack([np.asarray(snap[f"overnight_{h}"], dtype=bool) for h in horizons])

    print("[herat_chronos2_gpu] loading amazon/chronos-2…", flush=True)
    try:
        pipe = BaseChronosPipeline.from_pretrained(
            "amazon/chronos-2",
            device_map=str(device),
            dtype=torch.bfloat16 if device.type == "cuda" else torch.float32,
            local_files_only=True,
        )
    except Exception:
        pipe = BaseChronosPipeline.from_pretrained(
            "amazon/chronos-2",
            device_map=str(device),
            dtype=torch.bfloat16 if device.type == "cuda" else torch.float32,
        )

    max_step = max(HORIZON_STEPS)  # 144 (12h on 5m bars)
    # Build causal context batches on val_rows and eval_rows using 7-channel multivariate series
    target_indices = np.concatenate([val_rows, eval_rows])
    inputs: list[np.ndarray] = []
    for idx in target_indices.tolist():
        s = max(0, int(idx) - ctx_len + 1)
        win = mv_closes[s : idx + 1].T.copy()  # (C=7, L)
        if win.shape[1] < ctx_len:
            pad_col = np.repeat(win[:, :1], ctx_len - win.shape[1], axis=1)
            win = np.concatenate([pad_col, win], axis=1)
        # Replace zero initial history with anchor start of window cleanly (no future lookahead!)
        for ch in range(win.shape[0]):
            pos = win[ch] > 0.0
            if pos.any():
                first_v = float(win[ch][pos][0])
                win[ch] = np.where(win[ch] > 0.0, win[ch], first_v)
            else:
                win[ch] = 1.0
        inputs.append(win.astype(np.float32))

    zs_rets = np.zeros((target_indices.size, len(HORIZON_STEPS)), dtype=np.float64)
    print(f"[herat_chronos2_gpu] forecasting {len(inputs)} multivariate windows (7ch x L={ctx_len} -> H={max_step})…", flush=True)
    for b_start in range(0, len(inputs), batch_size):
        chunk = inputs[b_start : b_start + batch_size]
        with torch.no_grad():
            q_out, _m_out = pipe.predict_quantiles(
                chunk, prediction_length=max_step, quantile_levels=[0.1, 0.5, 0.9]
            )
        # q_out is list of tensors or tensor; index channel 0 (HERAT_PAPER_TOMORROW) quantile 0.5
        for j, q_item in enumerate(q_out):
            q_np = q_item.detach().float().cpu().numpy()
            # shape can be (n_vars, pred_len, n_q) or (pred_len, n_q)
            if q_np.ndim == 3:
                med_traj = q_np[0, :, 1]
            elif q_np.ndim == 2:
                med_traj = q_np[:, 1]
            else:
                continue
            origin_p = max(float(mv_closes[target_indices[b_start + j], 0]), 1.0)
            for col, step in enumerate(HORIZON_STEPS):
                f_px = max(float(med_traj[step - 1]), 1.0)
                zs_rets[b_start + j, col] = float(np.clip(BPS * math.log(f_px / origin_p), -350.0, 350.0))

    # Covariate Ridge residual (fitted strictly on fit_rows, blended cleanly on val_rows)
    x_mean = np.mean(X_all[fit_rows], axis=0)
    x_std = np.std(X_all[fit_rows], axis=0)
    x_std = np.where(x_std < 1e-6, 1.0, x_std)
    Xs = np.clip((X_all - x_mean) / x_std, -6.0, 6.0)

    cov_pred = np.zeros((ep.size, len(horizons)), dtype=np.float64)
    for col in range(len(horizons)):
        y = targets[:, col]
        ok = fit_rows[np.isfinite(y[fit_rows])]
        if ok.size >= 25:
            reg = RidgeCV(alphas=(50.0, 200.0, 800.0)).fit(Xs[ok], y[ok])
            cov_pred[:, col] = reg.predict(Xs)

    raw_full = np.zeros((ep.size, len(horizons)), dtype=np.float64)
    raw_full[target_indices] = 0.65 * zs_rets + 0.35 * cov_pred[target_indices]
    shrunk_full, alphas = _session_shrink(raw_full, targets, overnight, val_rows)

    peak_vram = _peak_vram_mib(device)
    elapsed = round(time.perf_counter() - t0, 1)
    print(f"[herat_chronos2_gpu] DONE in {elapsed}s | VRAM={peak_vram} MiB", flush=True)
    return {
        "raw_val": raw_full[val_rows],
        "raw_eval": raw_full[eval_rows],
        "pred_val": shrunk_full[val_rows],
        "pred_eval": shrunk_full[eval_rows],
        "val_epochs": ep[val_rows],
        "eval_epochs": ep[eval_rows],
        "meta": {
            "status": "ok",
            "mode": "chronos2_7ch_multivariate_L128+causal_ridge",
            "elapsed_sec": elapsed,
            "peak_vram_mib": peak_vram,
            "alphas": alphas,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Train Herat Pattern + TA V2 GPU models")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument(
        "--models",
        nargs="+",
        default=["herat_chronos2_gpu", "herat_conv_transformer_gpu"],
    )
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with np.load(args.snapshot, allow_pickle=False) as d:
        snap = {k: np.asarray(d[k]) for k in d.files}

    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    summary: dict[str, Any] = {}

    for m in args.models:
        if m == "herat_chronos2_gpu":
            res = run_herat_chronos2(snap, device)
        elif m == "herat_conv_transformer_gpu":
            seeds = tuple(int(args.seed) + i for i in range(5))
            res = run_herat_conv_transformer(snap, device, seeds=seeds)
        else:
            raise ValueError(f"Unknown model id: {m}")

        out_npz = out_dir / f"{m}.npz"
        np.savez_compressed(
            out_npz,
            raw_val=res["raw_val"],
            raw_eval=res["raw_eval"],
            pred_val=res["pred_val"],
            pred_eval=res["pred_eval"],
            val_epochs=res["val_epochs"],
            eval_epochs=res["eval_epochs"],
            meta_json=np.asarray([json.dumps(res["meta"], ensure_ascii=False)]),
        )
        summary[m] = res["meta"]

    (out_dir / "herat_gpu_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
