"""Online GRU + Continuous Basis Trajectory Neural Network (PyTorch CPU).

True streaming recurrent state-space model:
- During live operation, maintains hidden state ``h_t`` in RAM and steps 15s-by-15s
  (``h_t = GRU(h_{t-1}, x_t)``), updating the ENTIRE smooth 60-point future trajectory
  ``(+15s ... +900s)`` in < 2 ms without ever recomputing history.
- Predicts 6 smooth center basis coefficients (``Phi``) + 3 lower + 3 upper monotone
  uncertainty-cone coefficients (``Psi`` via softplus) ensuring smooth curves and
  strict ``P10 <= P50 <= P90`` ordering at all 60 points.
- Post-calibrated with split-conformal scaling on purged validation residuals.
"""

from __future__ import annotations

import math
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
from ..offer_stream import CALENDAR_FEATURE_NAMES, FEATURE_NAMES


def _trajectory_loss(
    p10: torch.Tensor,
    p50: torch.Tensor,
    p90: torch.Tensor,
    y_true: torch.Tensor,
    c50: torch.Tensor,
    delta_vec: torch.Tensor,
    h_weights: torch.Tensor,
    sample_weights: torch.Tensor | None = None,
) -> torch.Tensor:
    """Scale-adaptive, recency-weighted multi-horizon Huber + Pinball quantile loss."""
    err = y_true - p50
    abs_e = torch.abs(err)
    d = delta_vec.unsqueeze(0)
    huber = torch.where(abs_e <= d, 0.5 * err * err / d, abs_e - 0.5 * d)
    per_row_center = torch.mean(huber * h_weights.unsqueeze(0), dim=1)

    e10 = y_true - p10
    e90 = y_true - p90
    pb10 = torch.maximum(0.10 * e10, -0.90 * e10)
    pb90 = torch.maximum(0.90 * e90, -0.10 * e90)
    pb50 = 0.50 * abs_e
    per_row_q = torch.mean((0.7 * pb10 + 0.3 * pb50 + 0.7 * pb90) * h_weights.unsqueeze(0), dim=1)

    if sample_weights is not None:
        w = sample_weights / torch.clamp(sample_weights.mean(), min=1e-6)
        loss_center = torch.mean(per_row_center * w)
        loss_q = torch.mean(per_row_q * w)
    else:
        loss_center = torch.mean(per_row_center)
        loss_q = torch.mean(per_row_q)

    loss_reg = 1e-3 * torch.mean(c50 * c50)
    return loss_center + 0.55 * loss_q + loss_reg


class _GRUTrajectoryNet(nn.Module):
    def __init__(self, input_dim: int, hidden_dim: int = 96, num_layers: int = 2, dropout: float = 0.15) -> None:
        super().__init__()
        self.input_proj = nn.Sequential(
            nn.Linear(input_dim, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.SiLU(),
        )
        self.gru = nn.GRU(
            input_size=hidden_dim,
            hidden_size=hidden_dim,
            num_layers=num_layers,
            batch_first=True,
            dropout=dropout if num_layers > 1 else 0.0,
        )
        self.out_norm = nn.LayerNorm(hidden_dim + input_dim)
        self.head = nn.Sequential(
            nn.Linear(hidden_dim + input_dim, 64),
            nn.SiLU(),
            nn.Dropout(dropout),
            nn.Linear(64, CENTER_BASIS_DIM + 2 * WIDTH_BASIS_DIM),
        )
        self.register_buffer("phi", torch.tensor(PHI_CENTER, dtype=torch.float32))  # (60, 6)
        self.register_buffer("psi", torch.tensor(PSI_BAND, dtype=torch.float32))    # (60, 3)

    def _decode(self, z_comb: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        raw = self.head(self.out_norm(z_comb))
        c50 = raw[..., :CENTER_BASIS_DIM]
        c_lo = F.softplus(raw[..., CENTER_BASIS_DIM:CENTER_BASIS_DIM + WIDTH_BASIS_DIM] + 0.5)
        c_hi = F.softplus(raw[..., CENTER_BASIS_DIM + WIDTH_BASIS_DIM:] + 0.5)
        p50 = c50 @ self.phi.T
        w_lo = c_lo @ self.psi.T
        w_hi = c_hi @ self.psi.T
        return p50 - w_lo, p50, p50 + w_hi, c50

    def forward(self, x_seq: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """Forward on ``(B, L, F)`` returning trajectories at the LAST step ``(B, 60)``."""
        h_in = self.input_proj(x_seq)
        out, _ = self.gru(h_in)
        last_comb = torch.cat([out[:, -1, :], x_seq[:, -1, :]], dim=-1)
        return self._decode(last_comb)

    def forward_session_all_steps(
        self,
        x_seq: torch.Tensor,
        h0: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """Online/full-session rollout ``(1, T, F)`` -> ``(T, 60)`` trajectories + final ``h``."""
        h_in = self.input_proj(x_seq)
        out, h_n = self.gru(h_in, h0)
        comb = torch.cat([out, x_seq], dim=-1)
        p10, p50, p90, _ = self._decode(comb)
        return p10.squeeze(0), p50.squeeze(0), p90.squeeze(0), h_n


def _build_window_starts(valid_mask: np.ndarray, sess_ids: np.ndarray, seq_len: int, stride: int) -> np.ndarray:
    """Return target indices ``i`` where ``[i-seq_len+1 .. i]`` stays inside ONE session."""
    cand = np.flatnonzero(valid_mask)
    if len(cand) == 0:
        return np.empty(0, dtype=np.int64)
    # Require contiguous session & index >= seq_len-1
    ok = (cand >= seq_len - 1) & (sess_ids[cand] == sess_ids[cand - (seq_len - 1)])
    kept = cand[ok]
    if stride > 1 and len(kept) > 0:
        kept = kept[::stride]
    return kept


class OnlineGRUTrajectoryModel:
    """Online 2-layer GRU predicting continuous 60-step trajectories (PyTorch CPU)."""

    name: str = "ONLINE_GRU_TRAJECTORY"

    def __init__(
        self,
        *,
        seq_len: int = 60,         # 60 * 15s = 15 minutes continuous history window
        hidden_dim: int = 96,
        num_layers: int = 2,
        dropout: float = 0.15,
        train_stride: int = 4,     # every 60s across ALL 4.4 months
        batch_size: int = 512,
        epochs: int = 12,
        early_stop_patience: int = 3,
        lr: float = 1.5e-3,
        seed: int = 42,
        num_threads: int = 8,
        exclude_calendar: bool = False,
        exclude_features: tuple[str, ...] = (),
        half_life_days: float = 45.0,
        horizon_normalize: bool = True,
    ) -> None:
        self.seq_len = int(seq_len)
        self.hidden_dim = int(hidden_dim)
        self.num_layers = int(num_layers)
        self.dropout = float(dropout)
        self.train_stride = int(train_stride)
        self.batch_size = int(batch_size)
        self.epochs = int(epochs)
        self.early_stop_patience = int(early_stop_patience)
        self.lr = float(lr)
        self.seed = int(seed)
        self.num_threads = int(num_threads)
        self.exclude_calendar = bool(exclude_calendar)
        self.exclude_features = tuple(exclude_features)
        self.half_life_days = float(half_life_days)
        self.horizon_normalize = bool(horizon_normalize)

        excl = set(self.exclude_features)
        if self.exclude_calendar:
            excl.update(CALENDAR_FEATURE_NAMES)
        self._keep_mask: np.ndarray = np.asarray([n not in excl for n in FEATURE_NAMES], dtype=bool)

        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._net: _GRUTrajectoryNet | None = None
        self._conf_scale_lo: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)
        self._conf_scale_hi: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)

    def _standardize(self, X: np.ndarray) -> np.ndarray:
        assert self._mean is not None and self._std is not None
        x_arr = np.asarray(X, dtype=np.float32)
        if x_arr.shape[-1] == len(self._keep_mask):
            x_arr = x_arr[..., self._keep_mask]
        z = (x_arr - self._mean) / self._std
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
        x_tr_kept = np.asarray(X_train[tr_valid_all], dtype=np.float32)
        if x_tr_kept.shape[-1] == len(self._keep_mask):
            x_tr_kept = x_tr_kept[:, self._keep_mask]
        self._mean = np.mean(x_tr_kept, axis=0, dtype=np.float64).astype(np.float32)
        self._std = np.maximum(1e-4, np.std(x_tr_kept, axis=0, dtype=np.float64)).astype(np.float32)

        Z_tr = self._standardize(X_train)
        Z_va = self._standardize(X_val)

        tr_idx = _build_window_starts(valid_train, sess_train, self.seq_len, self.train_stride)
        va_idx = _build_window_starts(valid_val, sess_val, self.seq_len, max(2, self.train_stride))
        if len(tr_idx) == 0 or len(va_idx) == 0:
            raise ValueError("Insufficient valid contiguous windows for OnlineGRUTrajectoryModel")

        f_dim = Z_tr.shape[1]
        net = _GRUTrajectoryNet(f_dim, self.hidden_dim, self.num_layers, self.dropout)
        opt = torch.optim.AdamW(net.parameters(), lr=self.lr, weight_decay=2e-3)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=self.epochs, eta_min=self.lr * 0.05)

        # Scale-adaptive Huber delta matched to bps magnitude at each 15s step
        y_abs_p80 = np.maximum(3.0, np.percentile(np.abs(Y_train[tr_valid_all]), 80, axis=0))
        delta_vec = torch.tensor(y_abs_p80, dtype=torch.float32)
        if self.horizon_normalize:
            y_std_h = np.maximum(1.5, np.std(Y_train[tr_valid_all].astype(np.float64), axis=0))
            inv_s = 1.0 / y_std_h
            h_weights = torch.tensor(inv_s / np.mean(inv_s), dtype=torch.float32)
        else:
            tau_norm = np.arange(1, HORIZON_STEPS + 1, dtype=np.float32) / float(HORIZON_STEPS)
            hw_np = 0.85 + 0.30 * np.sin(np.pi * np.clip(tau_norm, 0.05, 0.95))
            h_weights = torch.tensor(hw_np / np.mean(hw_np), dtype=torch.float32)

        # Exponential recency sample weights matching Hawkes half-life
        if ts_train is not None and len(ts_train) == len(X_train) and self.half_life_days > 0:
            t_all = ts_train.astype(np.float64)
            t_max = float(np.max(t_all[tr_valid_all]))
            hl_sec = max(14.0, self.half_life_days) * 86_400.0
            sw_all_np = np.power(0.5, np.maximum(0.0, t_max - t_all) / hl_sec)
            sw_all_np = sw_all_np / max(1e-8, float(np.mean(sw_all_np[tr_idx])))
        else:
            sw_all_np = np.ones(len(X_train), dtype=np.float64)
        sw_tr_t = torch.tensor(sw_all_np, dtype=torch.float32)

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
                wb = sw_tr_t[torch.from_numpy(b_idx)]
                loss = _trajectory_loss(p10, p50, p90, yb, c50, delta_vec, h_weights, sample_weights=wb)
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

        # Split-conformal calibration on purged validation split for exact ~80% coverage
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
        """Exact online streaming session rollout (zero future leak, matches live step-by-step!)."""
        assert self._net is not None
        torch.set_num_threads(self.num_threads)
        Z = self._standardize(X)
        n = len(Z)
        p10_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        p50_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        p90_out = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
        if n == 0:
            return p10_out, p50_out, p90_out

        # Split strictly by session_id so hidden state resets identically to live overnight close
        breaks = np.flatnonzero(sess_ids[1:] != sess_ids[:-1]) + 1
        starts = np.concatenate([[0], breaks])
        ends = np.concatenate([breaks, [n]])
        self._net.eval()
        with torch.no_grad():
            for s, e in zip(starts, ends):
                x_s = torch.from_numpy(Z[s:e]).unsqueeze(0)  # (1, T_s, F)
                p10_s, p50_s, p90_s, _ = self._net.forward_session_all_steps(x_s, None)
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

    def step_online(
        self,
        x_step: np.ndarray,
        h_prev: torch.Tensor | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, torch.Tensor]:
        """Single live 15-second online step (returns P10, P50, P90 shape (60,) + new h)."""
        assert self._net is not None
        z = self._standardize(np.asarray(x_step, dtype=np.float32).reshape(1, -1))
        xt = torch.from_numpy(z).unsqueeze(0)  # (1, 1, F)
        with torch.no_grad():
            p10_s, p50_s, p90_s, h_new = self._net.forward_session_all_steps(xt, h_prev)
            p50_np = np.nan_to_num(p50_s.numpy()[0], nan=0.0, posinf=0.0, neginf=0.0)
            p10_raw = np.nan_to_num(p10_s.numpy()[0], nan=0.0, posinf=0.0, neginf=0.0)
            p90_raw = np.nan_to_num(p90_s.numpy()[0], nan=0.0, posinf=0.0, neginf=0.0)
            p10_np = np.minimum(p50_np, p50_np - np.maximum(0.0, p50_np - p10_raw) * self._conf_scale_lo)
            p90_np = np.maximum(p50_np, p50_np + np.maximum(0.0, p90_raw - p50_np) * self._conf_scale_hi)
        return p10_np.astype(np.float32), p50_np.astype(np.float32), p90_np.astype(np.float32), h_new

    def export_state_dict(self) -> dict[str, Any]:
        assert self._net is not None and self._mean is not None and self._std is not None
        return {
            "input_dim": int(self._mean.shape[0]),
            "seq_len": int(self.seq_len),
            "hidden_dim": int(self.hidden_dim),
            "num_layers": int(self.num_layers),
            "dropout": float(self.dropout),
            "exclude_calendar": bool(self.exclude_calendar),
            "exclude_features": list(self.exclude_features),
            "half_life_days": float(self.half_life_days),
            "horizon_normalize": bool(self.horizon_normalize),
            "keep_mask": self._keep_mask.copy(),
            "mean": self._mean.astype(np.float32).copy(),
            "std": self._std.astype(np.float32).copy(),
            "conf_scale_lo": self._conf_scale_lo.astype(np.float32).copy(),
            "conf_scale_hi": self._conf_scale_hi.astype(np.float32).copy(),
            "net_state_dict": {k: v.detach().cpu().clone() for k, v in self._net.state_dict().items()},
        }

    @classmethod
    def from_state_dict(cls, payload: dict[str, Any]) -> OnlineGRUTrajectoryModel:
        model = cls(
            seq_len=int(payload["seq_len"]),
            hidden_dim=int(payload["hidden_dim"]),
            num_layers=int(payload["num_layers"]),
            dropout=float(payload["dropout"]),
            num_threads=1,
            exclude_calendar=bool(payload.get("exclude_calendar", False)),
            exclude_features=tuple(payload.get("exclude_features", ())),
            half_life_days=float(payload.get("half_life_days", 0.0)),
            horizon_normalize=bool(payload.get("horizon_normalize", False)),
        )
        if "keep_mask" in payload:
            model._keep_mask = np.asarray(payload["keep_mask"], dtype=bool).copy()
        model._mean = np.asarray(payload["mean"], dtype=np.float32).copy()
        model._std = np.asarray(payload["std"], dtype=np.float32).copy()
        model._conf_scale_lo = np.asarray(payload["conf_scale_lo"], dtype=np.float32).copy()
        model._conf_scale_hi = np.asarray(payload["conf_scale_hi"], dtype=np.float32).copy()
        net = _GRUTrajectoryNet(
            input_dim=int(payload["input_dim"]),
            hidden_dim=model.hidden_dim,
            num_layers=model.num_layers,
            dropout=model.dropout,
        )
        net.load_state_dict(payload["net_state_dict"])
        net.eval()
        model._net = net
        return model

    def benchmark_step_latency_ms(self, x_step: np.ndarray, n_iters: int = 200) -> float:
        h = None
        t0 = time.perf_counter()
        for _ in range(n_iters):
            _, _, _, h = self.step_online(x_step, h)
        return (time.perf_counter() - t0) * 1000.0 / max(1, n_iters)
