#!/usr/bin/env python3
"""Reference offline scorer for the Hermes Polish Whisper-window KWS model.

Scores a 16 kHz mono 16-bit PCM WAV file with the released linear temporal probe on
frozen `faster-whisper-large-v3-turbo` encoder embeddings and reports triggered events.

Calibration-critical defaults (matching `deploy_config.json`):
  - audio: 16 kHz mono float32 (`int16 / 32768.0`);
  - 80 ms ticks (1280 samples), probe row step = 3 ticks = 0.24 s (3840 samples);
  - for row `r`, tick `j = 3*r`: 2.0 s window = samples `[(j-21)*1280, (j+4)*1280)`
    (zero-padded outside the file), which contains 0.24 s of right context after tick `j`;
  - `B_r = mean(encoder_out[84:88], axis=0)` (1280 floats from the 100 x 1280 encoder output);
  - probe feature vector for row `r` = concatenation of `B_{r+off}` for
    `offs = (-4, -3, -2, -1, 0, 1, 2)` with indices clipped to `[0, n_rows - 1]`
    (7 * 1280 = 8960 float32 features);
  - head output is a RAW LOGIT (`score`, no sigmoid). Default threshold
    `12.79725170135498` with cooldown of `9` rows (2.16 s) using exact `event_count`
    semantics (next event counted when `row - last_event_row >= cooldown`).

Batch-size parity rule (`encode_bs=8`):
  CTranslate2 `int8` GEMM kernels depend on batch size. Aligned groups of 8 windows
  (`k0 % 8 == 0`) encoded with batch size 8 are bit-identical to offline `bs=8`
  encoding (max abs diff 0.0), whereas encoding windows one by one (`B=1`) is NOT
  (cosine similarity ~0.97-0.996, max feature difference ~0.9). This script therefore
  encodes aligned complete groups of `encode_bs` windows, and processes a final
  incomplete tail of `< encode_bs` rows in ONE padded batch of shape `encode_bs`
  (repeating the last row to fill the batch and discarding the padded outputs).
  Bit-identical parity with offline encoding is guaranteed ONLY for complete aligned
  groups of `encode_bs` rows; the final partial tail is scored at the `encode_bs`
  batch shape, whereas the historical offline loop ran an unpadded smaller batch on
  that tail. Changing `encode_bs` away from 8 invalidates the calibrated threshold.

CPU / non-int8 warning:
  The released threshold `12.79725170135498` was calibrated on CUDA `int8` encoder
  features with `encode_bs=8`. CPU features (int8 on CPU or float32) and GPU float32 /
  float16 features are NOT bit-identical to CUDA int8 and will shift false-alarm and
  recall rates.

Heavy dependencies (`faster_whisper`, `onnxruntime`) are imported lazily inside
`main()` so this module can be imported and its pure functions tested with only
numpy installed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import wave
from typing import Callable, Iterator, Sequence

import numpy as np

SR = 16000
SAMPLES_PER_TICK = 1280                      # 80 ms
STEP_TICKS = 3                               # 0.24 s row step
STEP_S = STEP_TICKS * SAMPLES_PER_TICK / SR  # 0.24
WIN_TICKS = 25                               # 2.0 s window
WIN_SAMPLES = WIN_TICKS * SAMPLES_PER_TICK   # 32000
FEAT_TICK_OFF = 21                           # window-relative tick offset of row tick j
FEAT_F0, FEAT_F1 = 4 * FEAT_TICK_OFF, 4 * (FEAT_TICK_OFF + 1)  # 84, 88
DIM = 1280

DEFAULT_THRESHOLD = 12.79725170135498
DEFAULT_OFFS: tuple[int, ...] = (-4, -3, -2, -1, 0, 1, 2)
DEFAULT_WHISPER_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
DEFAULT_ENCODE_BS = 8
DEFAULT_COOLDOWN = 9

WAV_FORMAT_HINT = (
    "Convert your audio with: ffmpeg -i input.wav -ac 1 -ar 16000 -c:a pcm_s16le output_16k.wav"
)


def read_wav_mono_16k(path: str | Path) -> np.ndarray:
    """Read a strict 16 kHz mono 16-bit PCM WAV into float32 in [-1.0, ~1.0].

    Raises ValueError with a clear conversion hint if the format differs.
    """
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"WAV file not found: {path}")
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            rate = wf.getframerate()
            width = wf.getsampwidth()
            comptype = wf.getcomptype()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except wave.Error as exc:
        raise ValueError(f"Not a readable PCM WAV file: {path} ({exc}). {WAV_FORMAT_HINT}") from exc

    if channels != 1 or rate != SR or width != 2 or comptype != "NONE":
        raise ValueError(
            f"Expected 16 kHz mono 16-bit PCM WAV, got {rate} Hz, {channels} channel(s), "
            f"{width * 8}-bit, compression={comptype!r}: {path}. {WAV_FORMAT_HINT}"
        )
    pcm = np.frombuffer(raw, dtype="<i2")
    return (pcm.astype(np.float32) / np.float32(32768.0)).copy()


def n_ticks_for(n_samples: int) -> int:
    """Number of 80 ms ticks spanned by `n_samples` audio samples (rounded up)."""
    if n_samples <= 0:
        return 0
    return (n_samples + SAMPLES_PER_TICK - 1) // SAMPLES_PER_TICK


def n_rows_for(n_samples: int) -> int:
    """Number of 0.24 s probe rows for an audio length in samples."""
    n_ticks = n_ticks_for(n_samples)
    return (n_ticks + STEP_TICKS - 1) // STEP_TICKS


def compute_window_bounds(row_index: int) -> tuple[int, int]:
    """Return `[start_sample, end_sample)` of row `row_index`'s 2.0 s window.

    `start_sample` is `(3*row_index - 21) * 1280` and may be negative near stream
    start (samples before 0 are zero-padded by `extract_window`).
    """
    if row_index < 0:
        raise ValueError(f"row_index must be >= 0, got {row_index}")
    tick_j = STEP_TICKS * row_index
    start = (tick_j - FEAT_TICK_OFF) * SAMPLES_PER_TICK
    return start, start + WIN_SAMPLES


def extract_window(audio: np.ndarray, row_index: int) -> np.ndarray:
    """Extract the zero-padded 2.0 s float32 window for `row_index`."""
    start, end = compute_window_bounds(row_index)
    seg = np.zeros(WIN_SAMPLES, dtype=np.float32)
    a0, a1 = max(0, start), min(len(audio), end)
    if a1 > a0:
        seg[a0 - start:a1 - start] = audio[a0:a1]
    return seg


def window_label_time(row_index: int) -> float:
    """Nominal label timestamp of row `r`: `(3*r + 1) * 0.08` seconds."""
    return (STEP_TICKS * row_index + 1) * (SAMPLES_PER_TICK / SR)


def stack_offsets(B: np.ndarray, offs: Sequence[int]) -> np.ndarray:
    """Build `(n_rows, len(offs)*dim)` temporal features with lower/upper index clipping.

    Matches offline `window_features`: `jgrid = clip(arange(n) + offs, 0, n - 1)`.
    In online streaming, upper clipping at `n - 1` is not used because the runtime
    computes `B` up to `r + max(offs)` before scoring row `r`.
    """
    B = np.asarray(B, dtype=np.float32)
    offs_arr = np.asarray(list(offs), dtype=np.int64)
    if offs_arr.ndim != 1 or offs_arr.size == 0:
        raise ValueError("offs must be a non-empty sequence of integers")
    if B.ndim != 2:
        raise ValueError(f"B must be 2-D (n_rows, dim), got shape {B.shape}")
    n = B.shape[0]
    if n == 0:
        return np.zeros((0, offs_arr.size * B.shape[1]), dtype=np.float32)
    jgrid = np.clip(np.arange(n)[:, None] + offs_arr[None, :], 0, n - 1)
    return B[jgrid].reshape(n, -1).astype(np.float32, copy=False)


def iter_aligned_batches(n_rows: int, encode_bs: int) -> Iterator[tuple[list[int], int]]:
    """Yield `(batch_row_indices, n_real_rows)` for aligned groups of `encode_bs`.

    Every yielded `batch_row_indices` list has length exactly `encode_bs`. For
    complete groups all `encode_bs` entries are distinct consecutive indices
    `[start, start + 1, ..., start + encode_bs - 1]` with `n_real_rows == encode_bs`.
    For a final incomplete group of `n_real_rows < encode_bs` rows, the real indices
    `[start, ..., n_rows - 1]` come first and are followed by `(encode_bs - n_real_rows)`
    repetitions of the last row index `n_rows - 1` (to be discarded by the caller).
    """
    if n_rows < 0:
        raise ValueError(f"n_rows must be >= 0, got {n_rows}")
    if encode_bs < 1:
        raise ValueError(f"encode_bs must be >= 1, got {encode_bs}")
    for start in range(0, n_rows, encode_bs):
        end = min(start + encode_bs, n_rows)
        n_real = end - start
        indices = list(range(start, end))
        if n_real < encode_bs:
            indices.extend([n_rows - 1] * (encode_bs - n_real))
        yield indices, n_real


def compute_b_matrix(
    audio: np.ndarray,
    mel_fn: Callable[[np.ndarray], np.ndarray],
    encode_mel_fn: Callable[[np.ndarray], np.ndarray],
    encode_bs: int = DEFAULT_ENCODE_BS,
    dim: int = DIM,
) -> np.ndarray:
    """Compute the `(n_rows, dim)` matrix of `B_k` vectors using aligned batches.

    `mel_fn(segment_f32_32000)` computes log-mel features for one 2.0 s window.
    `encode_mel_fn(mel_batch)` encodes a `(encode_bs, ...)` mel batch and returns
    `(encode_bs, dim)` pooled encoder vectors.
    """
    n_rows = n_rows_for(len(audio))
    out = np.empty((n_rows, dim), dtype=np.float32)
    p0 = 0
    for indices, n_real in iter_aligned_batches(n_rows, encode_bs):
        mels = np.stack(
            [np.asarray(mel_fn(extract_window(audio, idx)), dtype=np.float32) for idx in indices],
            axis=0,
        ).astype(np.float32)
        bvecs = np.asarray(encode_mel_fn(mels), dtype=np.float32)
        if bvecs.ndim != 2 or bvecs.shape[0] != encode_bs or bvecs.shape[1] != dim:
            raise RuntimeError(
                f"encode_mel_fn returned shape {bvecs.shape}, expected ({encode_bs}, {dim})"
            )
        out[p0:p0 + n_real] = bvecs[:n_real]
        p0 += n_real
    return out


def onnx_score(sess, X: np.ndarray, bs: int = 1024) -> np.ndarray:
    """Run an ONNX session over feature rows and return `(n,)` float32 outputs."""
    X = np.asarray(X, dtype=np.float32)
    if len(X) == 0:
        return np.empty(0, dtype=np.float32)
    input_name = sess.get_inputs()[0].name
    out = np.empty(len(X), dtype=np.float32)
    for i in range(0, len(X), bs):
        chunk = X[i:i + bs]
        pred = np.asarray(sess.run(None, {input_name: chunk})[0]).reshape(-1)
        if pred.shape[0] != len(chunk):
            raise RuntimeError(f"ONNX output length {pred.shape[0]} != input batch {len(chunk)}")
        out[i:i + len(chunk)] = pred
    return out


def score_b_matrix(
    B: np.ndarray,
    sess,
    offs: Sequence[int] = DEFAULT_OFFS,
    onnx_bs: int = 1024,
) -> np.ndarray:
    """Compute stacked temporal features and ONNX raw logits for each row."""
    X = stack_offsets(B, offs)
    return onnx_score(sess, X, bs=onnx_bs)


def event_indices(sc: np.ndarray, threshold: float, cooldown: int = DEFAULT_COOLDOWN) -> list[int]:
    """Return row indices of counted events under exact `event_count` semantics.

    Scores `>= threshold` qualify. The first qualifying row is an event; a later
    qualifying row `i` is a new event iff `i - last_event_row >= cooldown` (note:
    `last_event_row` is the last COUNTED event row, not the previous above-threshold row).
    """
    if cooldown < 1:
        raise ValueError(f"cooldown must be >= 1 row, got {cooldown}")
    ix = np.flatnonzero(np.asarray(sc) >= threshold)
    if len(ix) == 0:
        return []
    events = [int(ix[0])]
    last = int(ix[0])
    for i in ix[1:]:
        i = int(i)
        if i - last >= cooldown:
            events.append(i)
            last = i
    return events


def event_count(sc: np.ndarray, threshold: float, cooldown: int = DEFAULT_COOLDOWN) -> int:
    """Count events with cooldown in rows (9 rows = 2.16 s)."""
    return len(event_indices(sc, threshold, cooldown))


def event_times(sc: np.ndarray, threshold: float, cooldown: int = DEFAULT_COOLDOWN) -> list[float]:
    """Return label times `(3*r + 1) * 0.08` (seconds) of counted event start rows."""
    return [round(window_label_time(r), 6) for r in event_indices(sc, threshold, cooldown)]


def score_audio(
    audio: np.ndarray,
    mel_fn: Callable[[np.ndarray], np.ndarray],
    encode_mel_fn: Callable[[np.ndarray], np.ndarray],
    sess,
    threshold: float = DEFAULT_THRESHOLD,
    offs: Sequence[int] = DEFAULT_OFFS,
    encode_bs: int = DEFAULT_ENCODE_BS,
    cooldown: int = DEFAULT_COOLDOWN,
    dim: int = DIM,
) -> tuple[np.ndarray, dict]:
    """Score `audio` (16 kHz mono float32) and build a JSON-serializable summary dict."""
    audio = np.asarray(audio, dtype=np.float32)
    offs_list = [int(o) for o in offs]
    B = compute_b_matrix(audio, mel_fn, encode_mel_fn, encode_bs=encode_bs, dim=dim)
    scores = score_b_matrix(B, sess, offs=offs_list)
    ev_rows = event_indices(scores, threshold, cooldown=cooldown)
    events = []
    for r in ev_rows:
        w0, w1 = compute_window_bounds(r)
        events.append({
            "row": r,
            "tick_start_s": round(r * STEP_S, 6),
            "label_time_s": round(window_label_time(r), 6),
            "window_start_s": round(w0 / SR, 6),
            "window_end_s": round(w1 / SR, 6),
            "score": float(scores[r]),
        })
    summary = {
        "threshold": float(threshold),
        "score_type": "logit",
        "offs": offs_list,
        "encode_bs": int(encode_bs),
        "cooldown_frames": int(cooldown),
        "cooldown_s": round(cooldown * STEP_S, 6),
        "duration_s": round(len(audio) / SR, 6),
        "n_samples": int(len(audio)),
        "n_rows": int(len(scores)),
        "n_events": len(events),
        "max_score": round(float(scores.max()), 6) if len(scores) else None,
        "events": events,
    }
    return scores, summary


def parse_offs(values: Sequence[str]) -> list[int]:
    """Parse `--offs` values supporting space-separated or comma-separated integers."""
    out: list[int] = []
    for item in values:
        for part in str(item).split(","):
            part = part.strip()
            if part:
                out.append(int(part))
    if not out:
        raise ValueError("--offs must contain at least one integer offset")
    return out


def _resolve_onnx_path(onnx_arg: str | None, cfg: dict, cfg_dir: Path, script_dir: Path) -> Path:
    if onnx_arg:
        return Path(onnx_arg).expanduser()
    cfg_onnx = cfg.get("onnx")
    if cfg_onnx:
        p = Path(cfg_onnx).expanduser()
        # Relative `onnx` in deploy_config.json is resolved against the config directory.
        return p if p.is_absolute() else (cfg_dir / p)
    return script_dir / "hermes_win_linear_dyn.onnx"


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python score_wav.py --wav sample_16k.wav\n"
            "  python score_wav.py --wav sample_16k.wav --onnx model.onnx --threshold 12.79725170135498 --json out.json\n"
            "  python score_wav.py --wav sample_16k.wav --config deploy_config.json --offs -4 -3 -2 -1 0 1 2\n"
        ),
    )
    ap.add_argument("--wav", required=True, help="Input 16 kHz mono 16-bit PCM WAV file (strictly validated).")
    ap.add_argument("--onnx", default=None, help="Path to hermes_win_linear_dyn.onnx (default: from --config or beside this script).")
    ap.add_argument("--config", default=None, help="Optional deploy_config.json path (defaults to deploy_config.json beside this script if present).")
    ap.add_argument("--threshold", type=float, default=None, help=f"Raw logit threshold (default: config or {DEFAULT_THRESHOLD}).")
    ap.add_argument("--offs", type=str, nargs="+", default=None, help="Temporal offsets, e.g. --offs -4 -3 -2 -1 0 1 2 (default: config or -4..2).")
    ap.add_argument("--whisper-model", default=None, help=f"faster-whisper model path or HF repo id (default: {DEFAULT_WHISPER_MODEL}).")
    ap.add_argument("--device", choices=("cuda", "cpu"), default="cuda", help="Encoder device (default: cuda). WARNING: cpu is NOT calibrated for the default threshold.")
    ap.add_argument("--compute-type", default=None, help="CTranslate2 compute type (default: int8). WARNING: non-int8 changes features.")
    ap.add_argument("--encode-bs", type=int, default=None, help=f"Encoder batch size (default: 8). WARNING: values != 8 invalidate threshold parity.")
    ap.add_argument("--cooldown", type=int, default=None, help=f"Cooldown in 0.24 s rows (default: 9 = 2.16 s).")
    ap.add_argument("--json", default=None, help="Optional path to write full summary and event list as JSON.")
    ap.add_argument("--save-scores", default=None, help="Optional path to save per-row raw logit scores as a .npy float32 array.")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    script_dir = Path(__file__).resolve().parent

    cfg: dict = {}
    cfg_path: Path | None = None
    if args.config is not None:
        cfg_path = Path(args.config).expanduser()
        if not cfg_path.is_file():
            parser.error(f"--config file not found: {cfg_path}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    else:
        default_cfg = script_dir / "deploy_config.json"
        if default_cfg.is_file():
            cfg_path = default_cfg
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_dir = cfg_path.resolve().parent if cfg_path is not None else script_dir

    try:
        # Validate WAV strictly BEFORE importing faster_whisper / onnxruntime.
        audio = read_wav_mono_16k(args.wav)
        offs = parse_offs(args.offs) if args.offs is not None else [int(o) for o in cfg.get("offs", DEFAULT_OFFS)]
    except ValueError as exc:
        parser.error(str(exc))
        return 2

    onnx_path = _resolve_onnx_path(args.onnx, cfg, cfg_dir, script_dir).resolve()
    if not onnx_path.is_file():
        parser.error(
            f"ONNX model file not found: {onnx_path}. Pass --onnx /path/to/hermes_win_linear_dyn.onnx "
            "or download hermes_win_linear_dyn.onnx from the model's Hugging Face repository."
        )
        return 2

    threshold = float(args.threshold) if args.threshold is not None else float(cfg.get("threshold", DEFAULT_THRESHOLD))
    whisper_model = str(args.whisper_model or cfg.get("whisper_model_path") or DEFAULT_WHISPER_MODEL)
    encode_bs = int(args.encode_bs) if args.encode_bs is not None else int(cfg.get("encode_bs", DEFAULT_ENCODE_BS))
    cooldown = int(args.cooldown) if args.cooldown is not None else int(cfg.get("cooldown_frames", DEFAULT_COOLDOWN))
    compute_type = str(args.compute_type or cfg.get("compute_type") or "int8")

    if encode_bs < 1:
        parser.error(f"--encode-bs must be >= 1, got {encode_bs}")
    if cooldown < 1:
        parser.error(f"--cooldown must be >= 1, got {cooldown}")

    if encode_bs != 8:
        print(
            f"WARNING: --encode-bs={encode_bs} differs from calibrated encode_bs=8. CTranslate2 int8 "
            "GEMM kernels depend on batch size; threshold parity with the released calibration is NOT guaranteed.",
            file=sys.stderr,
        )
    if args.device != "cuda" or compute_type != "int8":
        print(
            f"WARNING: scoring with device={args.device!r}, compute_type={compute_type!r} while the default "
            f"threshold {threshold} was calibrated on CUDA int8 features at encode_bs=8. CPU / float32 features "
            "are NOT bit-identical to CUDA int8; expect shifted false-alarm and recall rates.",
            file=sys.stderr,
        )

    import onnxruntime as ort
    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import get_ctranslate2_storage

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])

    # Dedicated WhisperModel instance used ONLY for encoder feature extraction.
    model = WhisperModel(whisper_model, device=args.device, compute_type=compute_type)
    fe = model.feature_extractor

    def mel_fn(seg: np.ndarray) -> np.ndarray:
        return np.asarray(fe(seg, padding=0), dtype=np.float32)

    def encode_mel_fn(mel_batch: np.ndarray) -> np.ndarray:
        sv = get_ctranslate2_storage(mel_batch)
        enc = np.asarray(model.model.encode(sv, to_cpu=True))
        return enc[:, FEAT_F0:FEAT_F1, :].mean(axis=1).astype(np.float32)

    scores, summary = score_audio(
        audio,
        mel_fn,
        encode_mel_fn,
        sess,
        threshold=threshold,
        offs=offs,
        encode_bs=encode_bs,
        cooldown=cooldown,
    )
    summary.update({
        "wav": str(Path(args.wav).resolve()),
        "onnx": str(onnx_path),
        "whisper_model": whisper_model,
        "device": args.device,
        "compute_type": compute_type,
    })

    print(f"Audio: {summary['duration_s']:.3f} s ({summary['n_samples']} samples) -> {summary['n_rows']} probe rows (0.24 s step)")
    print(f"Model: {onnx_path.name} (ONNX CPU), encoder {whisper_model} ({args.device}, {compute_type}, encode_bs={encode_bs})")
    print(f"Threshold: {threshold} raw logit, cooldown: {cooldown} rows ({summary['cooldown_s']:.2f} s), offs={offs}")
    print(f"Max score: {summary['max_score']}, events: {summary['n_events']}")
    for ev in summary["events"]:
        print(f"  event at row {ev['row']}: label_time={ev['label_time_s']:.2f} s, tick_start={ev['tick_start_s']:.2f} s, score={ev['score']:.3f}")

    if args.save_scores:
        sp = Path(args.save_scores).expanduser()
        sp.parent.mkdir(parents=True, exist_ok=True)
        np.save(str(sp), scores.astype(np.float32))
        print(f"Saved per-row scores to {sp}")

    if args.json:
        jp = Path(args.json).expanduser()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote JSON summary to {jp}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
