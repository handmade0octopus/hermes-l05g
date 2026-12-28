#!/usr/bin/env python3
"""Export and verify the folded linear KWS head as a raw-logit ONNX model.

Interface matches the released `hermes_win_linear_dyn.onnx` exactly:
  - graph: `nn.Linear(8960, 1)` (named attribute `lin` so weights are `lin.weight`,
    `lin.bias`) followed by `.squeeze(-1)` -> ONNX nodes `Gemm` + `Constant` + `Squeeze`
    (NO sigmoid);
  - input tensor: `features`, float32, shape `['batch', 8960]`;
  - output tensor: `score`, float32 raw logit, shape `['batch']`;
  - opset 17, dynamic batch dimension on both input and output, TorchScript (legacy)
    exporter (`dynamo=False`) producing IR version 8 like the released model.

Why a new exporter exists: the staged historical `whisper_win_kws.py` contained an
older export block that exported a sigmoid head with output name `prob`, and the
staged `export_onnx_dynamic.py` belonged to a different MLP distillation student.
Both are replaced by this module so retraining produces a compatible raw-logit ONNX.

Heavy dependencies (`torch`, `onnxruntime`) are imported lazily inside functions.
"""

from __future__ import annotations

import argparse
import inspect
import json
from pathlib import Path
import warnings
from typing import Sequence

import numpy as np

DEFAULT_DIM = 8960


def export_linear_onnx(
    w: np.ndarray,
    b: float,
    out_path: str | Path,
    opset_version: int = 17,
    parity_tol: float = 1e-4,
) -> dict:
    """Export `(w, b)` as raw-logit ONNX `features` -> `score` and verify parity `< 1e-4`."""
    import torch
    import torch.nn as nn
    import onnxruntime as ort

    w = np.asarray(w, dtype=np.float32).reshape(-1)
    in_dim = int(w.size)
    if in_dim == 0:
        raise ValueError("Weight vector w must be non-empty")

    class FoldedLinearLogit(nn.Module):
        def __init__(self, w_np: np.ndarray, b_val: float):
            super().__init__()
            self.lin = nn.Linear(len(w_np), 1)
            with torch.no_grad():
                self.lin.weight.copy_(torch.from_numpy(w_np[None, :].copy()))
                self.lin.bias.fill_(float(b_val))

        def forward(self, x):
            return self.lin(x).squeeze(-1)

    model = FoldedLinearLogit(w, float(b)).eval()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    export_kwargs = dict(
        input_names=["features"],
        output_names=["score"],
        opset_version=opset_version,
        dynamic_axes={"features": {0: "batch"}, "score": {0: "batch"}},
    )
    if "dynamo" in inspect.signature(torch.onnx.export).parameters:
        export_kwargs["dynamo"] = False

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        torch.onnx.export(model, torch.zeros(1, in_dim, dtype=torch.float32), str(out_path), **export_kwargs)

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(out_path), sess_options=opts, providers=["CPUExecutionProvider"])
    sample_x = np.random.default_rng(0).standard_normal((33, in_dim)).astype(np.float32)
    ort_out = sess.run(None, {"features": sample_x})[0]
    np_out = (sample_x @ w + np.float32(float(b))).astype(np.float32)
    if ort_out.shape != (len(sample_x),):
        raise RuntimeError(f"Exported ONNX output shape {ort_out.shape} != ({len(sample_x)},); expected 1-D raw logit 'score'")
    parity = float(np.max(np.abs(ort_out.reshape(-1) - np_out)))
    if not parity < parity_tol:
        raise RuntimeError(f"ONNX export parity failed: max abs diff {parity:.3e} >= {parity_tol}")

    return {
        "onnx": out_path.name,
        "input_names": [i.name for i in sess.get_inputs()],
        "output_names": [o.name for o in sess.get_outputs()],
        "opset_version": int(opset_version),
        "onnx_parity_max_abs": parity,
        "parity_tol": parity_tol,
        "output_shape_sample": list(ort_out.shape),
        "bytes": out_path.stat().st_size,
    }


def verify_linear_onnx(
    onnx_path: str | Path,
    w: np.ndarray | None = None,
    b: float | None = None,
    expected_dim: int = DEFAULT_DIM,
    tol: float = 1e-3,
) -> dict:
    """Verify an existing ONNX head's interface, linearity (no sigmoid), and weight parity.

    Requires only `onnxruntime` and `numpy` (no `torch`). If `w` is None, checks interface,
    shape, finiteness and linearity only.
    """
    import onnxruntime as ort

    onnx_path = Path(onnx_path)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])

    inputs = sess.get_inputs()
    outputs = sess.get_outputs()
    if len(inputs) != 1 or inputs[0].name != "features":
        raise AssertionError(f"Expected single input named 'features', got {[(i.name, i.shape) for i in inputs]}")
    if len(outputs) != 1 or outputs[0].name != "score":
        raise AssertionError(f"Expected single output named 'score', got {[(o.name, o.shape) for o in outputs]}")

    in_shape = list(inputs[0].shape)
    out_shape = list(outputs[0].shape)
    if in_shape[-1] != expected_dim or inputs[0].type != "tensor(float)":
        raise AssertionError(f"Unexpected input shape/type: {in_shape} ({inputs[0].type}), expected last dim {expected_dim} float32")
    if len(out_shape) != 1 or outputs[0].type != "tensor(float)":
        raise AssertionError(f"Unexpected output shape/type: {out_shape} ({outputs[0].type}), expected 1-D float32 ['batch']")

    dummy2 = np.zeros((2, expected_dim), dtype=np.float32)
    y_dummy = sess.run(None, {"features": dummy2})[0]
    if y_dummy.shape != (2,) or not np.all(np.isfinite(y_dummy)):
        raise AssertionError(f"Dummy inference output invalid: shape {y_dummy.shape}, finite={np.all(np.isfinite(y_dummy))}")

    rng = np.random.default_rng(12345)
    x1 = rng.standard_normal((4, expected_dim)).astype(np.float32)
    y1 = sess.run(None, {"features": x1})[0].reshape(-1)
    y0 = sess.run(None, {"features": np.zeros((1, expected_dim), dtype=np.float32)})[0].reshape(-1)[0]
    y3 = sess.run(None, {"features": (3.0 * x1).astype(np.float32)})[0].reshape(-1)
    # For y = c*x + b0: y(3x) - y0 must equal 3 * (y(x) - y0). Sigmoid would fail badly.
    lin_resid = float(np.max(np.abs((y3 - y0) - 3.0 * (y1 - y0))))
    if not lin_resid < tol:
        raise AssertionError(f"Output is not linear (sigmoid suspected?): linearity residual {lin_resid:.4e} >= {tol}")

    report = {
        "input_names": [i.name for i in inputs],
        "input_shape": in_shape,
        "output_names": [o.name for o in outputs],
        "output_shape": out_shape,
        "dummy_output_shape": list(y_dummy.shape),
        "linearity_residual": lin_resid,
        "f0": float(y0),
        "weights_max_abs_diff": None,
    }

    if w is not None and b is not None:
        w = np.asarray(w, dtype=np.float32).reshape(-1)
        if w.shape[0] != expected_dim:
            raise ValueError(f"w length {w.shape[0]} != expected_dim {expected_dim}")
        rng_p = np.random.default_rng(0)
        X = rng_p.standard_normal((512, expected_dim)).astype(np.float32)
        y_ort = sess.run(None, {"features": X})[0].reshape(-1)
        y_np = (X @ w + np.float32(float(b))).astype(np.float32)
        w_diff = float(np.max(np.abs(y_ort - y_np)))
        report["weights_max_abs_diff"] = w_diff
        if not w_diff < tol:
            raise AssertionError(f"ONNX weights parity failed: max|onnx - (X@w+b)| = {w_diff:.3e} >= {tol}")
        report["bias"] = float(b)
        if abs(float(y0) - float(b)) > tol:
            raise AssertionError(f"ONNX f(0)={y0} differs from bias b={b} by more than {tol}")

    return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export or verify raw-logit linear KWS ONNX model")
    ap.add_argument("--weights", type=Path, required=True, help="weights_folded.npz containing w, b (and offs)")
    ap.add_argument("--out", type=Path, default=None, help="Output .onnx path (required unless --verify-only)")
    ap.add_argument("--verify-only", action="store_true", help="Only verify an existing ONNX file (--onnx) without exporting (no torch needed)")
    ap.add_argument("--onnx", type=Path, default=None, help="Existing ONNX path to verify when --verify-only is set")
    ap.add_argument("--opset", type=int, default=17, help="ONNX opset version (default: 17)")
    args = ap.parse_args(argv)

    z = np.load(args.weights)
    w = z["w"].astype(np.float32).reshape(-1)
    b = float(np.asarray(z["b"]).reshape(-1)[0])

    if args.verify_only:
        target = args.onnx or args.out
        if target is None:
            ap.error("--verify-only requires --onnx (or --out)")
        rep = verify_linear_onnx(target, w=w, b=b, expected_dim=len(w))
        print(json.dumps(rep, indent=2))
        return 0

    if args.out is None:
        ap.error("--out is required when exporting")
    rep = export_linear_onnx(w, b, args.out, opset_version=args.opset)
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
