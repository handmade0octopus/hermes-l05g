#!/usr/bin/env python3
"""Linear temporal probe fitting and scoring utilities (extracted from the probe trainer).

Only the probe model definition and training/scoring helpers used by `whisper_win_kws.py`
are included here. This module requires `torch` (import it lazily from training commands).

CRITICAL NORMALIZATION CONTRACT:
  `fit_probe` trains on standardized features `(X - mu) / sd` computed OUTSIDE `model(x)`.
  The returned `model` has `model.mu` and `model.sd` attached, and `model.forward(x)`
  expects ALREADY-NORMALIZED input `(x - mu) / sd`.
  To score RAW features `X`, always call `score_features(model, X, ...)` (or fold
  `mu` and `sd` into linear weights `(w, b)` via `w_raw = w_n / sd`,
  `b_raw = b_n - sum(mu * w_n / sd)` and evaluate `X @ w_raw + b_raw`).
"""

from __future__ import annotations

import math
import numpy as np
import torch
import torch.nn as nn


class TemporalProbe(nn.Module):
    """Linear or small MLP probe head producing 1 logit per feature row (no sigmoid)."""

    def __init__(self, in_dim: int, kind: str = "linear", hidden: int = 128):
        super().__init__()
        self.kind = kind
        if kind == "linear":
            self.net = nn.Sequential(nn.Linear(in_dim, 1))
        elif kind == "mlp":
            self.net = nn.Sequential(nn.Linear(in_dim, hidden), nn.ReLU(), nn.Dropout(0.2), nn.Linear(hidden, 1))
        else:
            raise ValueError(f"Unsupported probe kind: {kind!r}")

    def forward(self, x):
        # Expects input ALREADY normalized as (x - mu) / sd.
        return self.net(x).squeeze(-1)


def fit_probe(
    X: np.ndarray,
    y: np.ndarray,
    kind: str = "linear",
    wd: float = 0.01,
    lr: float = 0.005,
    epochs: int = 10,
    pw_mode: str = "sqrt",
    seed: int = 0,
    dev: str = "cuda",
) -> TemporalProbe:
    """Fit a probe with AdamW and per-sample positive loss weighting.

    Exact training recipe:
      - mu = X.mean(axis=0); sd = max(X.std(axis=0), 0.03) (float32 tensors on `dev`).
      - Mini-batches of 1024 rows sampled uniformly WITH replacement via torch.randint.
      - Total optimizer steps = max(250, int(epochs * n / 1024)).
      - Positive loss multiplier `pw`: 1.0 for pw_mode == "none", else sqrt(neg_n / max(1, pos_n)).
        Applied through binary_cross_entropy_with_logits `weight` (per-sample loss weights),
        with weight = pw where y > 0.5 and 1.0 elsewhere.
      - Returns model in eval() mode with `.mu` and `.sd` attributes attached.
    """
    torch.manual_seed(seed)
    X = np.asarray(X, dtype=np.float32)
    y = np.asarray(y, dtype=np.float32)
    mu = torch.from_numpy(X.mean(axis=0)).to(dev)
    sd_np = np.maximum(X.std(axis=0), 0.03)
    sd = torch.from_numpy(sd_np.astype(np.float32)).to(dev)
    Xc = torch.from_numpy(X)
    yc = torch.from_numpy(y.astype(np.float32))
    model = TemporalProbe(X.shape[1], kind).to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=wd)
    n = len(Xc)
    if n == 0:
        raise ValueError("Cannot fit probe on empty X")
    bs = 1024
    steps = max(250, int(epochs * n / bs))
    pos_n = float(yc.sum().item())
    neg_n = float(n - pos_n)
    pw = 1.0 if pw_mode == "none" else math.sqrt(neg_n / max(1.0, pos_n))
    for _ in range(steps):
        ix = torch.randint(0, n, (bs,))
        xb = (Xc[ix].to(dev) - mu) / sd
        yb = yc[ix].to(dev)
        logits = model(xb)
        loss = nn.functional.binary_cross_entropy_with_logits(
            logits, yb, weight=torch.where(yb > 0.5, pw, 1.0)
        )
        opt.zero_grad()
        loss.backward()
        opt.step()
    model.eval()
    model.mu = mu
    model.sd = sd
    return model


@torch.no_grad()
def score_features(model: TemporalProbe, X: np.ndarray, dev: str = "cuda", bs: int = 2048) -> np.ndarray:
    """Score RAW feature matrix `X` by normalizing with `model.mu` and `model.sd` first."""
    out = []
    for i in range(0, len(X), bs):
        xb = (torch.from_numpy(X[i:i + bs]).to(dev) - model.mu) / model.sd
        out.append(model(xb).cpu().numpy())
    if not out:
        return np.empty(0, dtype=np.float32)
    return np.concatenate(out).astype(np.float32)
