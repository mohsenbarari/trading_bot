"""Standalone GPU worker trainer for RentTime V3 on ``local-gpu`` (RTX 3050 Ti 4GB).

Reads ONLY the compact frozen snapshot ``gpu_v3_snapshot.npz`` and causal
``gpu_v3_prompts.parquet`` produced on the server, trains GPU models sequentially
with strict memory cleanup (``gc.collect()`` + ``torch.cuda.empty_cache()``),
checkpoints each model to ``<output_dir>/<model_id>.npz``, and never touches
live production files or ``lifetime``+``_seconds``.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Sequence

# Prevent PyTorch 2.6 inductor from spawning 20 x 300MB compile workers on WSL2
os.environ.setdefault("TORCH_COMPILE_DISABLE", "1")
os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
os.environ.setdefault("TORCHINDUCTOR_COMPILE_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import torch
import torch.nn as nn
import torch.nn.functional as F

from core.market_intelligence.offer_rent_time_v3_gpu import (
    GPU_MODEL_ORDER,
    OfferRentTimeV3GPUNet,
    OfferSeqV3GPUNet,
)

STATIONARY_CONTEXT_CANDIDATES: tuple[str, ...] = (
    "bubble_vs_recent_center_bps",
    "bubble_ret_15m_bps",
    "bubble_ret_60m_bps",
    "bubble_ret_240m_bps",
    "bubble_z_48",
    "bubble_z_288",
    "bubble_vs_spot_bps",
    "cond_share_300s",
    "rare_ending_freq_300s",
    "share_nonround_100k_300s",
    "tehran_hour_prior_bps",
    "tehran_weekday_prior_bps",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Train RentTime V3 models on RTX 3050 Ti")
    parser.add_argument(
        "--snapshot",
        default=str(Path.home() / "gpu-lab" / "data" / "gpu_v3_snapshot.npz"),
    )
    parser.add_argument(
        "--prompts",
        default=str(Path.home() / "gpu-lab" / "data" / "gpu_v3_prompts.parquet"),
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path.home() / "gpu-lab" / "outputs"),
    )
    parser.add_argument(
        "--models",
        default="all",
        help="Comma-separated subset of: " + ",".join(GPU_MODEL_ORDER),
    )
    parser.add_argument("--force", action="store_true", help="Re-train existing outputs")
    parser.add_argument("--seed", type=int, default=0)
    return parser.parse_args(argv)


def _clear_gpu() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()


def _peak_vram_mib() -> float:
    if not torch.cuda.is_available():
        return 0.0
    return round(float(torch.cuda.max_memory_allocated()) / (1024.0 * 1024.0), 1)


def _fit_shrinkage(
    raw_pred: np.ndarray, target: np.ndarray, rows: np.ndarray
) -> float:
    idx = np.asarray(rows, dtype=np.int64)
    if idx.size < 8:
        return 1.0
    ok = idx[np.isfinite(raw_pred[idx]) & np.isfinite(target[idx])]
    if ok.size < 8:
        return 1.0
    best_a, best_mae = 1.0, math.inf
    for alpha in np.linspace(0.0, 1.0, 21):
        mae = float(np.mean(np.abs(alpha * raw_pred[ok] - target[ok])))
        if mae < best_mae - 1e-12:
            best_a, best_mae = float(alpha), mae
    return float(np.clip(best_a, 0.0, 1.0))


def _apply_session_shrinkage(
    raw_all: np.ndarray,
    targets: Mapping[str, np.ndarray],
    overnight: Mapping[str, np.ndarray],
    horizons: Sequence[str],
    val_rows: np.ndarray,
) -> tuple[np.ndarray, dict[str, dict[str, float]]]:
    """Fit per-horizon session ``alpha`` strictly on ``val_rows``."""

    out = np.zeros_like(raw_all, dtype=np.float64)
    alphas: dict[str, dict[str, float]] = {}
    val_idx = np.asarray(val_rows, dtype=np.int64)
    for col, h in enumerate(horizons):
        ov = np.asarray(overnight[h], dtype=bool)
        y = np.asarray(targets[h], dtype=np.float64)
        pred = np.asarray(raw_all[:, col], dtype=np.float64)
        a_in = _fit_shrinkage(pred, y, val_idx[~ov[val_idx]])
        a_ov = _fit_shrinkage(pred, y, val_idx[ov[val_idx]])
        alphas[h] = {"intraday": round(a_in, 4), "overnight": round(a_ov, 4)}
        out[:, col] = np.where(ov, a_ov, a_in) * pred
    return out, alphas


def _recency_weights(epochs: np.ndarray, ref_epoch: float, half_life_days: float = 45.0) -> np.ndarray:
    decay = math.log(2.0) / (max(half_life_days, 1.0) * 86_400.0)
    age = np.clip(float(ref_epoch) - epochs.astype(np.float64), 0.0, None)
    return np.exp(-decay * age).astype(np.float32)


def _eval_val_mae_bps(
    pred_full: np.ndarray,
    targets: Mapping[str, np.ndarray],
    horizons: Sequence[str],
    val_rows: np.ndarray,
) -> dict[str, float]:
    out: dict[str, float] = {}
    idx = np.asarray(val_rows, dtype=np.int64)
    errs: list[float] = []
    for col, h in enumerate(horizons):
        y = np.asarray(targets[h], dtype=np.float64)
        ok = idx[np.isfinite(y[idx]) & np.isfinite(pred_full[idx, col])]
        if ok.size:
            mae = float(np.mean(np.abs(pred_full[ok, col] - y[ok])))
            out[h] = round(mae, 3)
            errs.append(mae)
    if errs:
        out["mean"] = round(float(np.mean(errs)), 3)
    return out


def _save_model_output(
    out_dir: Path,
    model_id: str,
    *,
    raw_val: np.ndarray,
    raw_eval: np.ndarray,
    pred_val: np.ndarray,
    pred_eval: np.ndarray,
    alphas: Mapping[str, Any],
    metrics: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{model_id}.npz"
    np.savez_compressed(
        path,
        raw_val=np.asarray(raw_val, dtype=np.float32),
        raw_eval=np.asarray(raw_eval, dtype=np.float32),
        pred_val=np.asarray(pred_val, dtype=np.float32),
        pred_eval=np.asarray(pred_eval, dtype=np.float32),
        alphas_json=np.asarray([json.dumps(alphas, ensure_ascii=False)], dtype=str),
        metrics_json=np.asarray([json.dumps(metrics, ensure_ascii=False)], dtype=str),
        meta_json=np.asarray([json.dumps(meta, ensure_ascii=False)], dtype=str),
    )
    return path


def _save_error_output(out_dir: Path, model_id: str, error: str, elapsed: float) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{model_id}.npz"
    np.savez_compressed(
        path,
        meta_json=np.asarray(
            [json.dumps({"status": "error", "error": error, "elapsed_sec": round(elapsed, 1)})],
            dtype=str,
        ),
    )
    return path


def _load_snapshot(path: Path) -> dict[str, Any]:
    with np.load(path, allow_pickle=False) as z:
        horizons = tuple(str(x) for x in z["horizons"].tolist())
        feat_names = tuple(str(x) for x in z["feature_names"].tolist())
        data: dict[str, Any] = {
            "bar_end_epoch": np.asarray(z["bar_end_epoch"], dtype=np.int64),
            "X": np.asarray(z["X"], dtype=np.float32),
            "feature_names": feat_names,
            "horizons": horizons,
            "bubble_bps": np.asarray(z["bubble_bps"], dtype=np.float32),
            "seq_cont": np.asarray(z["seq_cont"], dtype=np.float16),
            "seq_valid": np.asarray(z["seq_valid"], dtype=bool),
            "ids": {
                "submarket": np.asarray(z["seq_submarket"], dtype=np.uint8),
                "side": np.asarray(z["seq_side"], dtype=np.uint8),
                "quantity": np.asarray(z["seq_quantity"], dtype=np.uint8),
                "conditional": np.asarray(z["seq_conditional"], dtype=np.uint8),
                "coded_ending": np.asarray(z["seq_coded_ending"], dtype=np.uint8),
                "time_gap": np.asarray(z["seq_time_gap"], dtype=np.uint8),
            },
            "time_ids": {
                "hour": np.asarray(z["time_hour"], dtype=np.uint8),
                "weekday": np.asarray(z["time_weekday"], dtype=np.uint8),
                "jalali_day": np.asarray(z["time_jalali_day"], dtype=np.uint8),
            },
            "fit_rows": np.asarray(z["fit_rows"], dtype=np.int64),
            "val_rows": np.asarray(z["val_rows"], dtype=np.int64),
            "eval_rows": np.asarray(z["eval_rows"], dtype=np.int64),
            "cutoff_epoch": int(z["cutoff_epoch"][0]),
            "targets": {h: np.asarray(z[f"targets_{h}"], dtype=np.float64) for h in horizons},
            "overnight": {h: np.asarray(z[f"overnight_{h}"], dtype=bool) for h in horizons},
            "matured": {h: np.asarray(z[f"matured_{h}"], dtype=bool) for h in horizons},
        }
    return data


def _extract_stationary_matrix(snap: Mapping[str, Any]) -> np.ndarray:
    name_to_idx = {name: i for i, name in enumerate(snap["feature_names"])}
    cols = [
        snap["X"][:, name_to_idx[c]]
        for c in STATIONARY_CONTEXT_CANDIDATES
        if c in name_to_idx
    ]
    if not cols:
        return snap["X"][:, : min(12, snap["X"].shape[1])]
    return np.column_stack(cols).astype(np.float32)


def _gpu_batch_tensors(
    snap: Mapping[str, Any],
    indices: np.ndarray,
    *,
    device: torch.device,
    extra_matrix: np.ndarray | None = None,
) -> tuple[torch.Tensor, dict[str, torch.Tensor], torch.Tensor, dict[str, torch.Tensor], torch.Tensor | None]:
    cont = torch.from_numpy(snap["seq_cont"][indices].astype(np.float32)).to(device, non_blocking=True)
    valid = torch.from_numpy(snap["seq_valid"][indices]).to(device, non_blocking=True)
    ids = {
        k: torch.from_numpy(v[indices].astype(np.int64)).to(device, non_blocking=True)
        for k, v in snap["ids"].items()
    }
    time_ids = {
        k: torch.from_numpy(v[indices].astype(np.int64)).to(device, non_blocking=True)
        for k, v in snap["time_ids"].items()
    }
    ext = (
        torch.from_numpy(extra_matrix[indices].astype(np.float32)).to(device, non_blocking=True)
        if extra_matrix is not None
        else None
    )
    return cont, ids, valid, time_ids, ext


def _predict_sequence_model(
    net: nn.Module,
    snap: Mapping[str, Any],
    rows: np.ndarray,
    extra_matrix: np.ndarray | None,
    target_scale: np.ndarray,
    *,
    device: torch.device,
    mode: str,
    batch_size: int = 256,
) -> np.ndarray:
    net.eval()
    horizons = snap["horizons"]
    n_rows = int(rows.size)
    out = np.zeros((n_rows, len(horizons)), dtype=np.float64)
    ov_mat = np.column_stack([snap["overnight"][h] for h in horizons])
    use_amp = device.type == "cuda"
    with torch.no_grad():
        for start in range(0, n_rows, batch_size):
            block = rows[start : start + batch_size]
            cont, ids, valid, time_ids, ext = _gpu_batch_tensors(
                snap, block, device=device, extra_matrix=extra_matrix
            )
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=use_amp):
                if mode == "rent_v3":
                    raw_heads = net(cont, ids, valid, time_ids, ext)
                elif mode == "seq_hybrid":
                    raw_heads = net(cont, ids, valid, time_ids=time_ids, stationary=ext)
                else:
                    raw_heads = net(cont, ids, valid)
            ov_t = torch.from_numpy(ov_mat[block].astype(np.int64)).to(device).unsqueeze(-1)
            picked = torch.gather(raw_heads.float(), 2, ov_t).squeeze(-1).cpu().numpy()
            out[start : start + batch_size] = picked * target_scale[None, :]
    return out


def _train_sequence_ensemble(
    model_id: str,
    snap: Mapping[str, Any],
    *,
    mode: str,
    seeds: Sequence[int],
    epochs: int,
    batch_size: int,
    learning_rate: float,
    weight_decay: float,
    patience: int,
    out_dir: Path,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    _clear_gpu()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    horizons = snap["horizons"]
    n_h = len(horizons)
    fit_rows = snap["fit_rows"]
    val_rows = snap["val_rows"]
    eval_rows = snap["eval_rows"]

    if mode == "rent_v3":
        raw_feat = snap["X"]
        mean = np.nanmean(raw_feat[fit_rows], axis=0, keepdims=True)
        std = np.nanstd(raw_feat[fit_rows], axis=0, keepdims=True)
        std = np.where(std < 1e-6, 1.0, std)
        extra_mat = np.clip((raw_feat - mean) / std, -8.0, 8.0).astype(np.float32)
    elif mode == "seq_hybrid":
        raw_stat = _extract_stationary_matrix(snap)
        mean = np.nanmean(raw_stat[fit_rows], axis=0, keepdims=True)
        std = np.nanstd(raw_stat[fit_rows], axis=0, keepdims=True)
        std = np.where(std < 1e-6, 1.0, std)
        extra_mat = np.clip((raw_stat - mean) / std, -8.0, 8.0).astype(np.float32)
    else:
        extra_mat = None

    # Robust target scaling fit strictly on fit_rows
    y_raw = np.column_stack([snap["targets"][h] for h in horizons]).astype(np.float64)
    matured_mat = np.column_stack([snap["matured"][h] for h in horizons])
    ov_mat = np.column_stack([snap["overnight"][h] for h in horizons])
    scales = []
    for col in range(n_h):
        ok = fit_rows[matured_mat[fit_rows, col] & np.isfinite(y_raw[fit_rows, col])]
        q75 = float(np.quantile(np.abs(y_raw[ok, col]), 0.75)) if ok.size >= 8 else 25.0
        scales.append(max(q75, 5.0))
    target_scale = np.asarray(scales, dtype=np.float64)
    y_scaled = np.nan_to_num(y_raw / target_scale[None, :], nan=0.0).astype(np.float32)
    w_all = np.zeros(snap["bar_end_epoch"].size, dtype=np.float32)
    w_all[fit_rows] = _recency_weights(
        snap["bar_end_epoch"][fit_rows], float(snap["bar_end_epoch"][fit_rows[-1]])
    )

    acc_val = np.zeros((val_rows.size, n_h), dtype=np.float64)
    acc_eval = np.zeros((eval_rows.size, n_h), dtype=np.float64)
    seed_logs: list[dict[str, Any]] = []
    use_amp = device.type == "cuda"

    for s_idx, sd in enumerate(seeds):
        torch.manual_seed(int(sd))
        np.random.seed(int(sd))
        if mode == "rent_v3":
            net: nn.Module = OfferRentTimeV3GPUNet(
                num_horizons=n_h,
                snapshot_dim=extra_mat.shape[1],
                cont_channels=snap["seq_cont"].shape[-1],
                d_model=128,
                nhead=4,
                num_layers=4,
                dropout=0.15,
            ).to(device)
        elif mode == "seq_hybrid":
            net = OfferSeqV3GPUNet(
                num_horizons=n_h,
                hybrid=True,
                stationary_dim=extra_mat.shape[1],
                cont_channels=snap["seq_cont"].shape[-1],
                d_model=96,
                nhead=4,
                num_layers=3,
                dropout=0.15,
            ).to(device)
        else:
            net = OfferSeqV3GPUNet(
                num_horizons=n_h,
                hybrid=False,
                cont_channels=snap["seq_cont"].shape[-1],
                d_model=96,
                nhead=4,
                num_layers=3,
                dropout=0.15,
            ).to(device)

        opt = torch.optim.AdamW(
            net.parameters(), lr=float(learning_rate), weight_decay=float(weight_decay)
        )
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(epochs, 1))
        scaler = torch.amp.GradScaler("cuda", enabled=False)  # BF16 needs no GradScaler

        best_val_mae = math.inf
        best_state: dict[str, torch.Tensor] | None = None
        no_imp = 0

        for ep in range(1, int(epochs) + 1):
            net.train()
            rng = np.random.default_rng(int(sd) * 100 + ep)
            perm = fit_rows[rng.permutation(fit_rows.size)]
            tot_loss = 0.0
            n_batches = 0
            for start in range(0, perm.size, batch_size):
                block = perm[start : start + batch_size]
                cont, ids, valid, time_ids, ext = _gpu_batch_tensors(
                    snap, block, device=device, extra_matrix=extra_mat
                )
                y_t = torch.from_numpy(y_scaled[block]).to(device, non_blocking=True)
                m_t = torch.from_numpy(matured_mat[block] & np.isfinite(y_raw[block])).to(
                    device, non_blocking=True
                )
                ov_t = torch.from_numpy(ov_mat[block].astype(np.int64)).to(
                    device, non_blocking=True
                ).unsqueeze(-1)
                w_t = torch.from_numpy(w_all[block]).to(device, non_blocking=True).unsqueeze(-1)

                opt.zero_grad(set_to_none=True)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=use_amp):
                    if mode == "rent_v3":
                        raw_heads = net(cont, ids, valid, time_ids, ext)
                    elif mode == "seq_hybrid":
                        raw_heads = net(cont, ids, valid, time_ids=time_ids, stationary=ext)
                    else:
                        raw_heads = net(cont, ids, valid)
                    pred = torch.gather(raw_heads, 2, ov_t).squeeze(-1)
                    huber = F.huber_loss(pred, y_t, reduction="none", delta=1.0)
                    sign_loss = F.softplus(-pred * torch.sign(y_t)) * (y_t.abs() > 0.05).float()
                    loss_mat = (0.90 * huber + 0.10 * sign_loss) * w_t
                    denom = torch.clamp(m_t.float().sum(), min=1.0)
                    loss = (loss_mat * m_t.float()).sum() / denom
                scaler.scale(loss).backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
                tot_loss += float(loss.detach().cpu())
                n_batches += 1
            sched.step()

            val_pred = _predict_sequence_model(
                net, snap, val_rows, extra_mat, target_scale, device=device, mode=mode
            )
            tmp_full = np.zeros((snap["bar_end_epoch"].size, n_h), dtype=np.float64)
            tmp_full[val_rows] = val_pred
            val_metrics = _eval_val_mae_bps(tmp_full, snap["targets"], horizons, val_rows)
            val_mae = float(val_metrics.get("mean", math.inf))
            if val_mae < best_val_mae - 1e-4:
                best_val_mae = val_mae
                best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
                no_imp = 0
            else:
                no_imp += 1
            if ep == 1 or ep == epochs or no_imp == 0 or ep % 5 == 0:
                print(
                    f"[{model_id}] seed={sd} ep={ep}/{epochs} "
                    f"loss={tot_loss/max(n_batches,1):.4f} val_mae={val_mae:.3f} bps",
                    flush=True,
                )
            if no_imp >= int(patience):
                break

        if best_state is not None:
            net.load_state_dict({k: v.to(device) for k, v in best_state.items()})
        p_val_s = _predict_sequence_model(
            net, snap, val_rows, extra_mat, target_scale, device=device, mode=mode
        )
        p_eval_s = _predict_sequence_model(
            net, snap, eval_rows, extra_mat, target_scale, device=device, mode=mode
        )
        acc_val += p_val_s / len(seeds)
        acc_eval += p_eval_s / len(seeds)
        seed_logs.append({"seed": int(sd), "best_val_mae_bps": round(best_val_mae, 3)})
        del net, opt, best_state
        torch.cuda.empty_cache()

    n_bars = snap["bar_end_epoch"].size
    raw_full = np.zeros((n_bars, n_h), dtype=np.float64)
    raw_full[val_rows] = acc_val
    raw_full[eval_rows] = acc_eval
    shrunk_full, alphas = _apply_session_shrinkage(
        raw_full, snap["targets"], snap["overnight"], horizons, val_rows
    )
    metrics = _eval_val_mae_bps(shrunk_full, snap["targets"], horizons, val_rows)
    elapsed = time.perf_counter() - t0
    vram = _peak_vram_mib()
    meta = {
        "status": "ok",
        "mode": f"{mode}_seeds={len(seeds)}",
        "elapsed_sec": round(elapsed, 1),
        "peak_vram_mib": vram,
        "seeds": seed_logs,
    }
    _save_model_output(
        out_dir,
        model_id,
        raw_val=acc_val,
        raw_eval=acc_eval,
        pred_val=shrunk_full[val_rows],
        pred_eval=shrunk_full[eval_rows],
        alphas=alphas,
        metrics=metrics,
        meta=meta,
    )
    _clear_gpu()
    print(f"[{model_id}] DONE in {elapsed:.1f}s | VRAM={vram} MiB | val={metrics}", flush=True)
    return meta


def _train_chronos2(snap: Mapping[str, Any], out_dir: Path) -> dict[str, Any]:
    """Open-source 2026 multivariate time-series foundation model (amazon/chronos-2)."""

    model_id = "chronos2_gpu"
    t0 = time.perf_counter()
    _clear_gpu()
    try:
        from chronos import Chronos2Pipeline
        from sklearn.linear_model import Ridge

        device = "cuda" if torch.cuda.is_available() else "cpu"
        horizons = snap["horizons"]
        horizon_bars = {h: max(int(round(int(h.rstrip("m")) / 5)), 1) for h in horizons}
        max_h_bars = max(horizon_bars.values())
        pipe = Chronos2Pipeline.from_pretrained(
            "amazon/chronos-2",
            device_map=device,
            dtype=torch.bfloat16 if device == "cuda" else torch.float32,
        )

        # Select top 4 causal stationary/coded-rent covariates matching stationary dims
        cov_idx = [
            i
            for i, name in enumerate(snap["feature_names"])
            if name in ("cond_share_300s", "rare_ending_freq_300s", "hour_sin", "hour_cos")
        ][:4]
        bub = np.nan_to_num(snap["bubble_bps"].astype(np.float32), nan=0.0)
        fit_rows = snap["fit_rows"]
        val_rows = snap["val_rows"]
        eval_rows = snap["eval_rows"]

        # Evaluate causal 128-bar rolling context windows on recent fit + all val + all eval
        # Keep fit subset to latest 1500 bars for fast multivariate quantile calibration
        cal_fit = fit_rows[-min(1500, fit_rows.size) :]
        query_rows = np.concatenate([cal_fit, val_rows, eval_rows])
        ctx_len = 128
        raw_preds = np.zeros((query_rows.size, len(horizons)), dtype=np.float64)

        batch_sz = 64
        for start in range(0, query_rows.size, batch_sz):
            chunk = query_rows[start : start + batch_sz]
            inputs = []
            for row_i in chunk.tolist():
                a = max(0, row_i - ctx_len + 1)
                win_y = bub[a : row_i + 1]
                if win_y.size < ctx_len:
                    pad_y = np.full(ctx_len - win_y.size, float(win_y[0]), dtype=np.float32)
                    win_y = np.concatenate([pad_y, win_y])
                entry: dict[str, Any] = {"target": win_y}
                if cov_idx:
                    cov_block = {}
                    for ci in cov_idx:
                        cname = snap["feature_names"][ci]
                        cv = snap["X"][a : row_i + 1, ci].astype(np.float32)
                        if cv.size < ctx_len:
                            cv = np.concatenate([np.full(ctx_len - cv.size, float(cv[0]), dtype=np.float32), cv])
                        cov_block[cname] = cv
                    entry["past_covariates"] = cov_block
                inputs.append(entry)
            quantiles, _mean = pipe.predict_quantiles(
                inputs,
                prediction_length=max_h_bars,
                quantile_levels=[0.5],
                batch_size=len(inputs),
            )
            # ``quantiles`` is list of (1, max_h_bars, 1) tensors in Chronos2Pipeline
            for local_j, (row_i, q_tensor) in enumerate(zip(chunk.tolist(), quantiles)):
                q_arr = q_tensor.detach().cpu().float().numpy().reshape(-1)
                anchor = float(bub[row_i])
                for c_idx, h in enumerate(horizons):
                    step_idx = min(horizon_bars[h] - 1, q_arr.size - 1)
                    raw_preds[start + local_j, c_idx] = float(q_arr[step_idx] - anchor)

        # Build calibrated full array strictly from cal_fit Ridge residual refinement
        n_bars = snap["bar_end_epoch"].size
        raw_full = np.zeros((n_bars, len(horizons)), dtype=np.float64)
        n_cal = cal_fit.size
        n_val = val_rows.size
        raw_cal = raw_preds[:n_cal]
        raw_val = raw_preds[n_cal : n_cal + n_val]
        raw_eval = raw_preds[n_cal + n_val :]

        # Shrink zero-shot Chronos2 + coded-rent residual on pre-cutoff cal_fit cleanly
        cal_mat = np.column_stack(
            [
                raw_cal,
                np.nan_to_num(snap["X"][cal_fit][:, cov_idx], nan=0.0),
            ]
        )
        val_mat = np.column_stack([raw_val, np.nan_to_num(snap["X"][val_rows][:, cov_idx], nan=0.0)])
        eval_mat = np.column_stack([raw_eval, np.nan_to_num(snap["X"][eval_rows][:, cov_idx], nan=0.0)])
        cal_val = np.zeros_like(raw_val)
        cal_eval = np.zeros_like(raw_eval)
        for col, h in enumerate(horizons):
            y_cal = snap["targets"][h][cal_fit]
            ok = np.isfinite(y_cal)
            if int(ok.sum()) >= 32:
                ridge = Ridge(alpha=50.0)
                ridge.fit(cal_mat[ok], y_cal[ok])
                cal_val[:, col] = ridge.predict(val_mat)
                cal_eval[:, col] = ridge.predict(eval_mat)
            else:
                cal_val[:, col] = raw_val[:, col]
                cal_eval[:, col] = raw_eval[:, col]

        raw_full[val_rows] = 0.5 * raw_val + 0.5 * cal_val
        raw_full[eval_rows] = 0.5 * raw_eval + 0.5 * cal_eval
        shrunk_full, alphas = _apply_session_shrinkage(
            raw_full, snap["targets"], snap["overnight"], horizons, val_rows
        )
        metrics = _eval_val_mae_bps(shrunk_full, snap["targets"], horizons, val_rows)
        elapsed = time.perf_counter() - t0
        vram = _peak_vram_mib()
        meta = {
            "status": "ok",
            "mode": "chronos2_zero_shot+causal_covariate_ridge",
            "elapsed_sec": round(elapsed, 1),
            "peak_vram_mib": vram,
        }
        _save_model_output(
            out_dir,
            model_id,
            raw_val=raw_full[val_rows],
            raw_eval=raw_full[eval_rows],
            pred_val=shrunk_full[val_rows],
            pred_eval=shrunk_full[eval_rows],
            alphas=alphas,
            metrics=metrics,
            meta=meta,
        )
        del pipe
        _clear_gpu()
        print(f"[{model_id}] DONE in {elapsed:.1f}s | VRAM={vram} MiB | val={metrics}", flush=True)
        return meta
    except Exception as exc:  # noqa: BLE001 - fail-open for sibling models
        elapsed = time.perf_counter() - t0
        err = f"{type(exc).__name__}: {exc}"
        _save_error_output(out_dir, model_id, err, elapsed)
        _clear_gpu()
        print(f"[{model_id}] FAILED cleanly in {elapsed:.1f}s: {err}", flush=True)
        return {"status": "error", "error": err, "elapsed_sec": round(elapsed, 1)}


def _extract_llm_backbone_and_hidden(base_model: Any, cfg: Any) -> tuple[Any, int]:
    backbone = getattr(base_model, "language_model", None) or getattr(base_model, "model", base_model)
    hidden = getattr(cfg, "hidden_size", None) or getattr(
        getattr(cfg, "text_config", None), "hidden_size", None
    )
    if hidden is None:
        raise ValueError(f"cannot resolve hidden_size from config {type(cfg).__name__}")
    return backbone, int(hidden)


def _train_qlora_llm(
    model_id: str,
    hf_repo: str,
    snap: Mapping[str, Any],
    prompts: Sequence[str],
    *,
    seed: int,
    out_dir: Path,
    max_length: int = 256,
    epochs: int = 2,
    batch_size: int = 2,
    grad_accum: int = 16,
    max_fit_rows: int = 4096,
) -> dict[str, Any]:
    """Fine-tune open-source Base LLM backbone with 4-bit QLoRA + numeric regression head."""

    t0 = time.perf_counter()
    _clear_gpu()
    try:
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import AutoConfig, AutoModel, AutoTokenizer, BitsAndBytesConfig

        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        horizons = snap["horizons"]
        n_h = len(horizons)
        fit_rows = snap["fit_rows"][-min(int(max_fit_rows), snap["fit_rows"].size) :]
        val_rows = snap["val_rows"]
        eval_rows = snap["eval_rows"]

        y_raw = np.column_stack([snap["targets"][h] for h in horizons]).astype(np.float64)
        matured_mat = np.column_stack([snap["matured"][h] for h in horizons])
        ov_mat = np.column_stack([snap["overnight"][h] for h in horizons])
        scales = []
        for col in range(n_h):
            ok = fit_rows[matured_mat[fit_rows, col] & np.isfinite(y_raw[fit_rows, col])]
            q75 = float(np.quantile(np.abs(y_raw[ok, col]), 0.75)) if ok.size >= 8 else 25.0
            scales.append(max(q75, 5.0))
        target_scale = np.asarray(scales, dtype=np.float64)
        y_scaled = np.nan_to_num(y_raw / target_scale[None, :], nan=0.0).astype(np.float32)

        print(f"[{model_id}] loading tokenizer & config for {hf_repo}…", flush=True)
        tok = AutoTokenizer.from_pretrained(hf_repo, use_fast=True)
        if tok.pad_token is None:
            tok.pad_token = tok.eos_token
        tok.padding_side = "right"

        cfg = AutoConfig.from_pretrained(hf_repo)
        bnb_cfg = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
        print(f"[{model_id}] loading 4-bit weights onto GPU…", flush=True)
        load_kwargs = dict(
            quantization_config=bnb_cfg,
            device_map={"": 0} if device.type == "cuda" else None,
            dtype=torch.bfloat16,
        )
        try:
            base_full = AutoModel.from_pretrained(
                hf_repo,
                use_kernels=False,
                **load_kwargs,
            )
        except TypeError:
            base_full = AutoModel.from_pretrained(
                hf_repo,
                **load_kwargs,
            )
        print(f"[{model_id}] attaching QLoRA r=8 adapters…", flush=True)
        backbone, hidden_size = _extract_llm_backbone_and_hidden(base_full, cfg)
        backbone = prepare_model_for_kbit_training(backbone, use_gradient_checkpointing=True)
        lora_cfg = LoraConfig(
            r=8,
            lora_alpha=16,
            lora_dropout=0.1,
            target_modules="all-linear",
            bias="none",
        )
        peft_backbone = get_peft_model(backbone, lora_cfg)
        peft_backbone.config.use_cache = False
        reg_head = nn.Linear(hidden_size, 2 * n_h).to(device=device, dtype=torch.bfloat16)

        trainable_params = [
            p for p in peft_backbone.parameters() if p.requires_grad
        ] + list(reg_head.parameters())
        opt = torch.optim.AdamW(
            trainable_params,
            lr=2e-4,
            weight_decay=1e-4,
        )

        # Dry-run OOM check & fallback tuning on first batch
        cur_max_len = int(max_length)
        cur_bs = int(batch_size)
        cur_ga = int(grad_accum)
        for attempt in range(2):
            try:
                peft_backbone.train()
                reg_head.train()
                sample_txt = [prompts[int(i)] for i in fit_rows[:cur_bs]]
                enc = tok(
                    sample_txt,
                    return_tensors="pt",
                    padding=True,
                    truncation=True,
                    max_length=cur_max_len,
                ).to(device)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    out = peft_backbone(**enc, use_cache=False, return_dict=True)
                    hs = out.last_hidden_state
                    last_idx = torch.clamp(enc["attention_mask"].sum(dim=1) - 1, min=0)
                    pooled = hs[torch.arange(hs.shape[0], device=device), last_idx]
                    dry_loss = reg_head(pooled.to(torch.bfloat16)).view(-1, n_h, 2).sum()
                dry_loss.backward()
                opt.zero_grad(set_to_none=True)
                break
            except torch.cuda.OutOfMemoryError:
                _clear_gpu()
                cur_max_len = 192
                cur_bs = 1
                cur_ga = 32
                if attempt == 1:
                    raise

        def _predict_llm(rows: np.ndarray, inf_bs: int = 8) -> np.ndarray:
            peft_backbone.eval()
            reg_head.eval()
            res = np.zeros((rows.size, n_h), dtype=np.float64)
            with torch.no_grad():
                for start in range(0, rows.size, inf_bs):
                    blk = rows[start : start + inf_bs]
                    enc = tok(
                        [prompts[int(i)] for i in blk],
                        return_tensors="pt",
                        padding=True,
                        truncation=True,
                        max_length=cur_max_len,
                    ).to(device)
                    with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                        out = peft_backbone(**enc, use_cache=False, return_dict=True)
                        hs = out.last_hidden_state
                        last_idx = torch.clamp(enc["attention_mask"].sum(dim=1) - 1, min=0)
                        pooled = hs[torch.arange(hs.shape[0], device=device), last_idx]
                        heads = reg_head(pooled.to(torch.bfloat16)).view(-1, n_h, 2)
                    ov_t = torch.from_numpy(ov_mat[blk].astype(np.int64)).to(device).unsqueeze(-1)
                    picked = torch.gather(heads.float(), 2, ov_t).squeeze(-1).cpu().numpy()
                    res[start : start + inf_bs] = picked * target_scale[None, :]
            return res

        best_val_mae = math.inf
        best_val_pred = None
        best_eval_pred = None
        for ep in range(1, int(epochs) + 1):
            peft_backbone.train()
            reg_head.train()
            rng = np.random.default_rng(int(seed) * 50 + ep)
            perm = fit_rows[rng.permutation(fit_rows.size)]
            opt.zero_grad(set_to_none=True)
            ep_loss = 0.0
            step_cnt = 0
            ep_t0 = time.perf_counter()
            for b_idx, start in enumerate(range(0, perm.size, cur_bs)):
                blk = perm[start : start + cur_bs]
                enc = tok(
                    [prompts[int(i)] for i in blk],
                    return_tensors="pt",
                    padding=True,
                    truncation=True,
                    max_length=cur_max_len,
                ).to(device)
                y_t = torch.from_numpy(y_scaled[blk]).to(device)
                m_t = torch.from_numpy(matured_mat[blk] & np.isfinite(y_raw[blk])).to(device)
                ov_t = torch.from_numpy(ov_mat[blk].astype(np.int64)).to(device).unsqueeze(-1)

                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    out = peft_backbone(**enc, use_cache=False, return_dict=True)
                    hs = out.last_hidden_state
                    last_idx = torch.clamp(enc["attention_mask"].sum(dim=1) - 1, min=0)
                    pooled = hs[torch.arange(hs.shape[0], device=device), last_idx]
                    heads = reg_head(pooled.to(torch.bfloat16)).view(-1, n_h, 2)
                    pred = torch.gather(heads.float(), 2, ov_t).squeeze(-1)
                    loss_mat = F.huber_loss(pred, y_t, reduction="none", delta=1.0) * m_t.float()
                    loss = (loss_mat.sum() / torch.clamp(m_t.float().sum(), min=1.0)) / float(cur_ga)
                loss.backward()
                ep_loss += float(loss.detach().cpu()) * float(cur_ga)
                step_cnt += 1
                if (b_idx + 1) % cur_ga == 0 or (start + cur_bs >= perm.size):
                    torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                    opt.step()
                    opt.zero_grad(set_to_none=True)
                if b_idx > 0 and b_idx % 500 == 0:
                    rate = b_idx / max(time.perf_counter() - ep_t0, 1e-6)
                    print(f"[{model_id}] ep={ep}/{epochs} step={b_idx} loss={ep_loss/step_cnt:.4f} ({rate:.1f} batch/s)", flush=True)

            p_val = _predict_llm(val_rows)
            tmp_full = np.zeros((snap["bar_end_epoch"].size, n_h), dtype=np.float64)
            tmp_full[val_rows] = p_val
            val_m = _eval_val_mae_bps(tmp_full, snap["targets"], horizons, val_rows)
            v_mae = float(val_m.get("mean", math.inf))
            print(f"[{model_id}] ep={ep}/{epochs} DONE in {time.perf_counter()-ep_t0:.1f}s | val_mae={v_mae:.3f} bps", flush=True)
            if v_mae < best_val_mae:
                best_val_mae = v_mae
                best_val_pred = p_val
                best_eval_pred = _predict_llm(eval_rows)

        assert best_val_pred is not None and best_eval_pred is not None
        raw_full = np.zeros((snap["bar_end_epoch"].size, n_h), dtype=np.float64)
        raw_full[val_rows] = best_val_pred
        raw_full[eval_rows] = best_eval_pred
        shrunk_full, alphas = _apply_session_shrinkage(
            raw_full, snap["targets"], snap["overnight"], horizons, val_rows
        )
        metrics = _eval_val_mae_bps(shrunk_full, snap["targets"], horizons, val_rows)
        elapsed = time.perf_counter() - t0
        vram = _peak_vram_mib()
        meta = {
            "status": "ok",
            "mode": f"4bit_qlora_r8_fit={fit_rows.size}_len={cur_max_len}",
            "hf_repo": hf_repo,
            "elapsed_sec": round(elapsed, 1),
            "peak_vram_mib": vram,
        }
        _save_model_output(
            out_dir,
            model_id,
            raw_val=best_val_pred,
            raw_eval=best_eval_pred,
            pred_val=shrunk_full[val_rows],
            pred_eval=shrunk_full[eval_rows],
            alphas=alphas,
            metrics=metrics,
            meta=meta,
        )
        del opt, reg_head, peft_backbone, base_full
        _clear_gpu()
        print(f"[{model_id}] DONE in {elapsed:.1f}s | VRAM={vram} MiB | val={metrics}", flush=True)
        return meta
    except Exception as exc:  # noqa: BLE001 - fail-open for sibling models
        elapsed = time.perf_counter() - t0
        err = f"{type(exc).__name__}: {exc}"
        _save_error_output(out_dir, model_id, err, elapsed)
        _clear_gpu()
        print(f"[{model_id}] FAILED cleanly in {elapsed:.1f}s: {err}", flush=True)
        return {"status": "error", "error": err, "elapsed_sec": round(elapsed, 1)}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    snap_path = Path(args.snapshot)
    prompts_path = Path(args.prompts)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    wanted = (
        list(GPU_MODEL_ORDER)
        if args.models.strip().lower() == "all"
        else [m.strip() for m in args.models.split(",") if m.strip()]
    )
    print(f"[gpu-worker] loading snapshot {snap_path} for models={wanted}", flush=True)
    snap = _load_snapshot(snap_path)
    prompts: list[str] | None = None

    summary: dict[str, Any] = {}
    for model_id in wanted:
        target_npz = out_dir / f"{model_id}.npz"
        if target_npz.exists() and not args.force:
            print(f"[{model_id}] skipping existing output {target_npz}", flush=True)
            continue
        if model_id == "rent_neural_v3_gpu":
            summary[model_id] = _train_sequence_ensemble(
                model_id,
                snap,
                mode="rent_v3",
                seeds=tuple(int(args.seed) + i for i in range(5)),
                epochs=18,
                batch_size=128,
                learning_rate=1.5e-3,
                weight_decay=2e-4,
                patience=5,
                out_dir=out_dir,
            )
        elif model_id == "offer_seq_pure_gpu":
            summary[model_id] = _train_sequence_ensemble(
                model_id,
                snap,
                mode="seq_pure",
                seeds=tuple(int(args.seed) + i for i in range(3)),
                epochs=16,
                batch_size=128,
                learning_rate=1.5e-3,
                weight_decay=2e-4,
                patience=5,
                out_dir=out_dir,
            )
        elif model_id == "offer_seq_hybrid_gpu":
            summary[model_id] = _train_sequence_ensemble(
                model_id,
                snap,
                mode="seq_hybrid",
                seeds=tuple(int(args.seed) + i for i in range(3)),
                epochs=16,
                batch_size=128,
                learning_rate=1.5e-3,
                weight_decay=2e-4,
                patience=5,
                out_dir=out_dir,
            )
        elif model_id == "chronos2_gpu":
            summary[model_id] = _train_chronos2(snap, out_dir)
        elif model_id in ("qwen35_08b_qlora_gpu", "qwen3_17b_qlora_gpu"):
            if prompts is None:
                import pyarrow.parquet as pq

                prompts = pq.read_table(prompts_path)["prompt"].to_pylist()
            repo = (
                "Qwen/Qwen3.5-0.8B-Base"
                if model_id == "qwen35_08b_qlora_gpu"
                else "Qwen/Qwen3-1.7B-Base"
            )
            summary[model_id] = _train_qlora_llm(
                model_id,
                repo,
                snap,
                prompts,
                seed=int(args.seed),
                out_dir=out_dir,
            )
        else:
            raise ValueError(f"unknown GPU model id: {model_id}")

    summary_path = out_dir / "gpu_summary.json"
    prev = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    prev.update(summary)
    summary_path.write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[gpu-worker] wrote {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
