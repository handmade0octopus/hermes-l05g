#!/usr/bin/env python3
"""Verify a downloaded (or self-trained) Hermes Polish KWS model directory.

Checks performed:
  1. `hermes_win_linear_dyn.onnx` exists, has expected byte size and SHA-256 (unless
     skipped with `--skip-size` / `--skip-sha256` for your own retrained weights).
  2. `weights_folded.npz` (if present) has `w` of shape `(8960,)` float32, scalar float32
     `b`, and `offs` matching expected offsets.
  3. `deploy_config.json` (if present) references the ONNX file (relative paths resolved
     against the config directory) and is consistent with `offs`, logit `score_type`,
     `encode_bs == 8` and `cooldown_frames == 9`.
  4. Using `onnxruntime` CPUExecutionProvider: input name `features` with last dim 8960
     and float32 type, output name `score` with 1-D shape `['batch']` and float32 type,
     dummy `(2, 8960)` inference returning finite `(2,)` logits, linearity check (proving
     NO sigmoid), and `ONNX` vs `X @ w + b` weight parity from `weights_folded.npz`.

By default only `numpy` and `onnxruntime` are needed (`onnxruntime` is imported lazily).
For a self-trained model exported by `export_win_onnx.py`, run:
  python kws/verify_model.py --model-dir out/model --skip-sha256 --skip-size
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Sequence

import numpy as np

from export_win_onnx import verify_linear_onnx

RELEASED_ONNX_SHA256 = "b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2"
RELEASED_ONNX_BYTES = 36245
RELEASED_THRESHOLD = 12.79725170135498
DEFAULT_OFFS = [-4, -3, -2, -1, 0, 1, 2]


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_model_dir(
    model_dir: str | Path,
    expected_sha256: str = RELEASED_ONNX_SHA256,
    expected_size: int | None = RELEASED_ONNX_BYTES,
    check_sha256: bool = True,
    run_onnx_checks: bool = True,
    expected_threshold: float = RELEASED_THRESHOLD,
) -> dict:
    """Run all verification checks on `model_dir`; returns a report dict (raises on failure)."""
    model_dir = Path(model_dir)
    onnx_path = model_dir / "hermes_win_linear_dyn.onnx"
    errors: list[str] = []
    report: dict = {"model_dir": str(model_dir), "checks": {}, "errors": errors}

    if not onnx_path.is_file():
        raise FileNotFoundError(f"ONNX model not found: {onnx_path}")

    size_bytes = onnx_path.stat().st_size
    sha = sha256_file(onnx_path)
    report["onnx_bytes"] = size_bytes
    report["onnx_sha256"] = sha

    if expected_size is not None and size_bytes != expected_size:
        errors.append(f"ONNX size {size_bytes} != expected {expected_size}")
    else:
        report["checks"]["size"] = True if expected_size is not None else "skipped"

    if check_sha256:
        if sha.lower() != expected_sha256.lower():
            errors.append(f"ONNX SHA-256 {sha} != expected {expected_sha256}")
        else:
            report["checks"]["sha256"] = True
    else:
        report["checks"]["sha256"] = "skipped"

    # weights_folded.npz
    npz_path = model_dir / "weights_folded.npz"
    w = b_val = None
    if npz_path.is_file():
        z = np.load(npz_path)
        keys = sorted(z.files)
        report["npz_keys"] = keys
        if not {"w", "b", "offs"}.issubset(set(keys)):
            errors.append(f"weights_folded.npz missing expected keys w/b/offs; has {keys}")
        else:
            w = z["w"].astype(np.float32).reshape(-1)
            b_val = float(np.asarray(z["b"]).reshape(-1)[0])
            offs_npz = [int(x) for x in z["offs"]]
            report["weights_offs"] = offs_npz
            report["weights_bias"] = b_val
            if w.shape != (8960,) or z["w"].dtype != np.float32:
                errors.append(f"weights_folded w shape/dtype unexpected: {z['w'].shape} {z['w'].dtype}")
            if np.asarray(z["b"]).shape != ():
                errors.append(f"weights_folded b is not scalar: shape {np.asarray(z['b']).shape}")
            if offs_npz != DEFAULT_OFFS:
                errors.append(f"weights_folded offs {offs_npz} != {DEFAULT_OFFS}")
            report["checks"]["weights_npz"] = not errors
    else:
        report["weights_npz_present"] = False

    # deploy_config.json
    cfg_path = model_dir / "deploy_config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        report["deploy_config_present"] = True
        cfg_onnx = cfg.get("onnx")
        if cfg_onnx:
            p = Path(cfg_onnx)
            resolved = p.resolve() if p.is_absolute() else (cfg_path.parent / p).resolve()
            report["deploy_config_onnx_resolved_name"] = resolved.name
            if resolved != onnx_path.resolve():
                # Also allow explicit alternate ONNX names if they exist and match this file's content
                if not (resolved.is_file() and sha256_file(resolved) == sha):
                    errors.append(f"deploy_config onnx ({cfg_onnx}) resolves to {resolved}, not the verified {onnx_path}")
        if "threshold" in cfg:
            th = float(cfg["threshold"])
            report["deploy_config_threshold"] = th
            # Threshold consistency: when verifying released weights (sha matches), threshold must match released default.
            if check_sha256 and sha.lower() == expected_sha256.lower() and abs(th - expected_threshold) > 1e-9:
                errors.append(f"deploy_config threshold {th} != expected {expected_threshold}")
        if "offs" in cfg:
            cfg_offs = [int(x) for x in cfg["offs"]]
            if cfg_offs != DEFAULT_OFFS:
                errors.append(f"deploy_config offs {cfg_offs} != {DEFAULT_OFFS}")
        if cfg.get("score_type", "logit") != "logit":
            errors.append(f"deploy_config score_type {cfg.get('score_type')!r} != 'logit'")
        if "cooldown_frames" in cfg and int(cfg["cooldown_frames"]) != 9:
            errors.append(f"deploy_config cooldown_frames {cfg['cooldown_frames']} != 9")
        if "encode_bs" in cfg and int(cfg["encode_bs"]) != 8:
            errors.append(f"deploy_config encode_bs {cfg['encode_bs']} != 8")
        report["checks"]["deploy_config"] = True
    else:
        report["deploy_config_present"] = False
        report["checks"]["deploy_config"] = "skipped (deploy_config.json not present)"

    # onnxruntime interface & parity checks
    if run_onnx_checks:
        onnx_rep = verify_linear_onnx(onnx_path, w=w, b=b_val, expected_dim=8960, tol=1e-3)
        report["onnx_runtime"] = onnx_rep
        report["checks"]["onnx_interface_linearity_parity"] = True

    report["ok"] = not errors
    return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model-dir", type=Path, default=Path("."), help="Directory containing hermes_win_linear_dyn.onnx, weights_folded.npz, deploy_config.json")
    ap.add_argument("--expected-sha256", default=RELEASED_ONNX_SHA256, help="Expected ONNX SHA-256 hex digest")
    ap.add_argument("--skip-sha256", action="store_true", help="Skip SHA-256 check (for your own retrained model)")
    ap.add_argument("--skip-size", action="store_true", help="Skip exact byte-size check (for your own retrained model)")
    ap.add_argument("--skip-onnx-runtime", action="store_true", help="Only check file hashes/npz/config (no onnxruntime needed)")
    args = ap.parse_args(argv)

    try:
        report = verify_model_dir(
            args.model_dir,
            expected_sha256=args.expected_sha256,
            expected_size=None if args.skip_size else RELEASED_ONNX_BYTES,
            check_sha256=not args.skip_sha256,
            run_onnx_checks=not args.skip_onnx_runtime,
        )
    except Exception as exc:
        print(f"[FAIL] Model verification raised {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    if not report["ok"]:
        for err in report["errors"]:
            print(f"[FAIL] {err}", file=sys.stderr)
        return 1
    print("MODEL VERIFICATION PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
