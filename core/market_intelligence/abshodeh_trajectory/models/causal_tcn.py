"""Multi-Scale Dilated Causal TCN + Continuous Basis Trajectory Head (PyTorch CPU).

Receptive field covers > 15 minutes of fine-grained 15-second offer-flow motifs
using strictly LEFT-ONLY causal padding so zero future information can ever leak
across timestamps. Shares the exact same continuous basis head (Phi, Psi) and
scale-adaptive Huber + Pinball trajectory loss as OnlineGRUTrajectoryModel.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from ..basis import (
    CENTER_BASIS_DIM,
    HORIZON_STEPS,
    PHI_CENTER,
    PSI_BAND,
    WIDTH_BASIS_DIM,
)
from .online_gru import _build_window_starts, _trajectory_loss


class _CausalResBlock(nn.Module):
    def __init__(self, channels: int, kernel_size: int, dilation: int, dropout: float) -> None:
        super().__init__()
        self.pad = (kernel_size - 1) * dilation
        self.conv1 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation)
        # Strict per-timestep channel-only LayerNorm (NEVER GroupNorm over time axis -> zero future leak!)
        self.ln1 = nn.LayerNorm(channels)
        self.conv2 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation)
        self.ln2 = nn.LayerNorm(channels)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # Strict LEFT-ONLY causal padding: output at t depends ONLY on <= t!
        y = F.pad(x, (self.pad, 0))
        y = self.conv1(y)
        y = F.silu(self.ln1(y.transpose(1, 2)).transpose(1, 2))
        y = self.drop(y)
        y = F.pad(y, (self.pad, 0))
        y = self.conv2(y)
        y = F.silu(self.ln2(y.transpose(1, 2)).transpose(1, 2))
        y = self.drop(y)
        return x + y


class _TCNTrajectoryNet(nn.Module):
    def __init__(
        self,
        input_dim: int,
        channels: int = 64,
        dilations: tuple[int, ...] = (1, 2, 4, 8, 16),
        kernel_size: int = 3,
        dropout: float = 0.15,
    ) -> None:
        super().__init__()
        self.stem = nn.Conv1d(input_dim, channels, kernel_size=1)
        self.blocks = nn.Sequential(
            *[_CausalResBlock(channels, kernel_size, d, dropout) for d in dilations]
        )
        self.norm = nn.LayerNorm(channels + input_dim)
        self.head = nn.Sequential(
            nn.Linear(channels + input_dim, 64),
            nn.SiLU(),
            nn.Dropout(dropout),
            nn.Linear(64, CENTER_BASIS_DIM + 2 * WIDTH_BASIS_DIM),
        )
        self.register_buffer("phi", torch.tensor(PHI_CENTER, dtype=torch.float32))
        self.register_buffer("psi", torch.tensor(PSI_BAND, dtype=torch.float32))

    def _decode(self, comb: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        raw = self.head(self.norm(comb))
        c50 = raw[..., :CENTER_BASIS_DIM]
        c_lo = F.softplus(raw[..., CENTER_BASIS_DIM:CENTER_BASIS_DIM + WIDTH_BASIS_DIM] + 0.5)
        c_hi = F.softplus(raw[..., CENTER_BASIS_DIM + WIDTH_BASIS_DIM:] + 0.5)
        p50 = c50 @ self.phi.T
        w_lo = c_lo @ self.psi.T
        w_hi = c_hi @ self.psi.T
        return p50 - w_lo, p50, p50 + w_hi, c50

    def forward(self, x_seq: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        # x_seq: (B, L, F)
        h = self.stem(x_seq.transpose(1, 2))
        h = self.blocks(h)
        last_comb = torch.cat([h[:, :, -1], x_seq[:, -1, :]], dim=-1)
        return self._decode(last_comb)

    def forward_session_all_steps(self, x_seq: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        # x_seq: (1, T_s, F) -> (T_s, 60) strictly causally!
        h = self.stem(x_seq.transpose(1, 2))
        h = self.blocks(h).transpose(1, 2)  # (1, T_s, C)
        comb = torch.cat([h, x_seq], dim=-1)
        p10, p50, p90, _ = self._decode(comb)
        return p10.squeeze(0), p50.squeeze(0), p90.squeeze(0)


class CausalTCNTrajectoryModel:
    """Multi-scale dilated causal 1D-CNN predicting continuous 60-step trajectories."""

    name: str = "CAUSAL_TCN_TRAJECTORY"

    def __init__(
        self,
        *,
        seq_len: int = 60,
        channels: int = 64,
        dilations: tuple[int, ...] = (1, 2, 4, 8, 16),
        dropout: float = 0.15,
        train_stride: int = 4,
        batch_size: int = 512,
        epochs: int = 12,
        early_stop_patience: int = 3,
        lr: float = 1.5e-3,
        seed: int = 1337,
        num_threads: int = 8,
    ) -> None:
        self.seq_len = int(seq_len)
        self.channels = int(channels)
        self.dilations = tuple(int(d) for d in dilations)
        self.dropout = float(dropout)
        self.train_stride = int(train_stride)
        self.batch_size = int(batch_size)
        self.epochs = int(epochs)
        self.early_stop_patience = int(early_stop_patience)
        self.lr = float(lr)
        self.seed = int(seed)
        self.num_threads = int(num_threads)

        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._net: _TCNTrajectoryNet | None = None
        self._conf_scale_lo: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)
        self._conf_scale_hi: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)

    def _standardize(self, X: np.ndarray) -> np.ndarray:
        assert self._mean is not None and self._std is not None
        z = (np.asarray(X, dtype=np.float32) - self._mean) / self._std
        return np.clip(np.nan_to_num(z, nan=0.0, posinf=0.0, neginf=0.0), -6.0, 6.0).astype(np.float32)

    def fit(
        self,
        X_train: np.ndarray,
        Y_train: np.ndarray,
        sess_train: np.ndarray,
        valid_train: np.ndarray,
        X_val: np.ndarray,
        Y_val: np.ndarray,
        sess_val: np.ndarray,
        valid_val: np.ndarray,
        *,
        ts_train: np.ndarray | None = None,
    ) -> dict[str, Any]:
        torch.manual_seed(self.seed)
        np.random.seed(self.seed)
        torch.set_num_threads(self.num_threads)

        tr_valid_all = np.flatnonzero(valid_train)
        self._mean = np.mean(X_train[tr_valid_all], axis=0, dtype=np.float64).astype(np.float32)
        self._std = np.maximum(1e-4, np.std(X_train[tr_valid_all], axis=0, dtype=np.float64)).astype(np.float32)

        Z_tr = self._standardize(X_train)
        Z_va = self._standardize(X_val)

        tr_idx = _build_window_starts(valid_train, sess_train, self.seq_len, self.train_stride)
        va_idx = _build_window_starts(valid_val, sess_val, self.seq_len, max(2, self.train_stride))
        if len(tr_idx) == 0 or len(va_idx) == 0:
            raise ValueError("Insufficient valid contiguous windows for CausalTCNTrajectoryModel")

        f_dim = Z_tr.shape[1]
        net = _TCNTrajectoryNet(f_dim, self.channels, self.dilations, 3, self.dropout)
        opt = torch.optim.AdamW(net.parameters(), lr=self.lr, weight_decay=2e-3)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=self.epochs, eta_min=self.lr * 0.05)

        y_abs_p80 = np.maximum(3.0, np.percentile(np.abs(Y_train[tr_valid_all]), 80, axis=0))
        delta_vec = torch.tensor(y_abs_p80, dtype=torch.float32)
        tau_norm = np.arange(1, HORIZON_STEPS + 1, dtype=np.float32) / float(HORIZON_STEPS)
        h_weights = torch.tensor(0.85 + 0.30 * np.sin(np.pi * np.clip(tau_norm, 0.05, 0.95)), dtype=torch.float32)
        h_weights = h_weights / h_weights.mean()

        offsets = np.arange(-self.seq_len + 1, 1, dtype=np.int64)
        Z_tr_t = torch.from_numpy(Z_tr)
        Y_tr_t = torch.from_numpy(np.asarray(Y_train, dtype=np.float32))
        Z_va_t = torch.from_numpy(Z_va)
        Y_va_t = torch.from_numpy(np.asarray(Y_val, dtype=np.float32))

        best_val = float("inf")
        best_state = {k: v.detach().clone() for k, v in net.state_dict().items()}
        no_improve = 0
        epochs_run = 0
        rng = np.random.default_rng(self.seed)

        for ep in range(self.epochs):
            epochs_run = ep + 1
            net.train()
            perm = rng.permutation(tr_idx)
            for start in range(0, len(perm), self.batch_size):
                b_idx = perm[start:start + self.batch_size]
                win_idx = torch.from_numpy(b_idx[:, None] + offsets[None, :])
                xb = Z_tr_t[win_idx]
                yb = Y_tr_t[torch.from_numpy(b_idx)]
                opt.zero_grad(set_to_none=True)
                p10, p50, p90, c50 = net(xb)
                loss = _trajectory_loss(p10, p50, p90, yb, c50, delta_vec, h_weights)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
            sched.step()

            net.eval()
            val_loss_sum = 0.0
            val_cnt = 0
            with torch.no_grad():
                for start in range(0, len(va_idx), self.batch_size):
                    b_idx = va_idx[start:start + self.batch_size]
                    win_idx = torch.from_numpy(b_idx[:, None] + offsets[None, :])
                    xb = Z_va_t[win_idx]
                    yb = Y_va_t[torch.from_numpy(b_idx)]
                    p10, p50, p90, c50 = net(xb)
                    vl = _trajectory_loss(p10, p50, p90, yb, c50, delta_vec, h_weights)
                    val_loss_sum += float(vl.item()) * len(b_idx)
                    val_cnt += len(b_idx)
            val_loss = val_loss_sum / max(1, val_cnt)
            if val_loss < best_val:
                best_val = val_loss
                best_state = {k: v.detach().clone() for k, v in net.state_dict().items()}
                no_improve = 0
            else:
                no_improve += 1
                if self.early_stop_patience > 0 and no_improve >= self.early_stop_patience:
                    break

        net.load_state_dict(best_state)
        net.eval()
        self._net = net

        p10_v, p50_v, p90_v = self.predict_trajectory_batch(X_val, sess_val)
        va_all = np.flatnonzero(valid_val)
        y_ok = np.asarray(Y_val[va_all], dtype=np.float64)
        raw_lo = np.maximum(0.5, p50_v[va_all] - p10_v[va_all])
        raw_hi = np.maximum(0.5, p90_v[va_all] - p50_v[va_all])
        res_lo = np.maximum(0.0, p50_v[va_all] - y_ok) / raw_lo
        res_hi = np.maximum(0.0, y_ok - p50_v[va_all]) / raw_hi
        self._conf_scale_lo = np.clip(np.quantile(res_lo, 0.90, axis=0), 0.75, 2.5).astype(np.float32)
        self._conf_scale_hi = np.clip(np.quantile(res_hi, 0.90, axis=0), 0.75, 2.5).astype(np.float32)
        return {"best_val_loss": round(best_val, 4), "epochs_run": epochs_run, "train_windows": int(len(tr_idx)), "val_windows": int(len(va_idx))}

    def predict_trajectory_batch(
        self,
        X: np.ndarray,
        sess_ids: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Exact causal per-session dilated convolution (zero cross-session / future leak)."""
        assert self._net is not None
        torch.set_num_threads(self.num_threads)
        Z = self._standardize(X)
        n = len(Z)
        p10_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        p50_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        p90_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        if n == 0:
            return p10_out, p50_out, p90_out

        breaks = np.flatnonzero(sess_ids[1:] != sess_ids[:-1]) + 1
        starts = np.concatenate([[0], breaks])
        ends = np.concatenate([breaks, [n]])
        self._net.eval()
        with torch.no_grad():
            for s, e in zip(starts, ends):
                x_s = torch.from_numpy(Z[s:e]).unsqueeze(0)
                p10_s, p50_s, p90_s = self._net.forward_session_all_steps(x_s)
                p50_np = p50_s.numpy()
                lo_w = np.maximum(0.0, p50_np - p10_s.numpy()) * self._conf_scale_lo[None, :]
                hi_w = np.maximum(0.0, p90_s.numpy() - p50_np) * self._conf_scale_hi[None, :]
                p50_out[s:e] = p50_np
                p10_out[s:e] = p50_np - lo_w
                p90_out[s:e] = p50_np + hi_w
        np.nan_to_num(p50_out, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        p10_out = np.minimum(p50_out, np.nan_to_num(p10_out, nan=0.0, posinf=0.0, neginf=0.0))
        p90_out = np.maximum(p50_out, np.nan_to_num(p90_out, nan=0.0, posinf=0.0, neginf=0.0))
        return p10_out, p50_out, p90_out

    def benchmark_step_latency_ms(self, x_window: np.ndarray, n_iters: int = 100) -> float:
        assert self._net is not None
        if x_window.ndim == 1:
            x_window = np.repeat(x_window[None, :], self.seq_len, axis=0)
        z = self._standardize(x_window[-self.seq_len:])
        xt = torch.from_numpy(z).unsqueeze(0)
        self._net.eval()
        t0 = time.perf_counter()
        with torch.no_grad():
            for _ in range(n_iters):
                _ = self._net(xt)
        return (time.perf_counter() - t0) * 1000.0 / max(1, n_iters)
