#!/usr/bin/env python3
"""Run Polish ASR benchmark against a local OpenAI-compatible audio-LLM server (e.g. LFM3-Audio-2B).

Pure standard library (`urllib.request` HTTP POST to `<url>/v1/chat/completions`).
Uses explicit system prompt `Perform ASR in Polish.` by default and temperature 0.

Start your own compatible server separately before running this script (the script does
not start, stop, or manage any external server or systemd unit). Default base URL is
`http://127.0.0.1:8090` (override via `--url` or env `HERMES_ASR_EVAL_BASE_URL`).

Example:
  HERMES_ASR_EVAL_BASE_URL=http://127.0.0.1:8090 \
  python kws/asr_eval/run_lfm3_asr.py --data-dir asr_eval_data --tag lfm3_local \
      --out asr_eval_results/lfm3_local.json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import time
import urllib.request


def transcribe_one(url: str, wav_path: str, model: str = "lfm3-audio", system_prompt: str = "Perform ASR in Polish.", timeout: float = 120.0) -> tuple[str, float, dict]:
    b64 = base64.b64encode(Path(wav_path).read_bytes()).decode("ascii")
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 256,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}}
            ]},
        ],
    }
    req = urllib.request.Request(
        url.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    dt = time.time() - t0
    text = (body.get("choices", [{}])[0].get("message", {}) or {}).get("content") or ""
    info = {"usage": body.get("usage", {}), "timings": body.get("timings", {})}
    return text.strip(), dt, info


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run Polish ASR benchmark against an OpenAI-compatible audio endpoint")
    ap.add_argument("--data-dir", type=Path, default=Path(os.environ.get("HERMES_ASR_EVAL_DATA_DIR", "asr_eval_data")), help="Benchmark dir with manifest.json")
    ap.add_argument("--url", default=os.environ.get("HERMES_ASR_EVAL_BASE_URL", "http://127.0.0.1:8090"), help="Server base URL (default: env HERMES_ASR_EVAL_BASE_URL or http://127.0.0.1:8090)")
    ap.add_argument("--model", default="lfm3-audio", help="Model name sent in API request (default: lfm3-audio)")
    ap.add_argument("--system-prompt", default="Perform ASR in Polish.", help="System prompt instructing ASR (default: %(default)s)")
    ap.add_argument("--timeout", type=float, default=120.0, help="Per-request HTTP timeout seconds (default: 120)")
    ap.add_argument("--tag", default="lfm3_eval", help="Run tag recorded in JSON (default: lfm3_eval)")
    ap.add_argument("--groups", default="fleurs_clean,fleurs_far,cmd_clean,cmd_far,noise")
    ap.add_argument("--max-per-group", type=int, default=0, help="Max clips per group (0 = all)")
    ap.add_argument("--out", type=Path, required=True, help="Output JSON path (checkpointed every 10 clips)")
    args = ap.parse_args(argv)

    manifest_path = args.data_dir / "manifest.json"
    if not manifest_path.is_file():
        ap.error(f"Benchmark manifest not found: {manifest_path} (run build_asr_data.py first)")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out_items = []
    args.out.parent.mkdir(parents=True, exist_ok=True)
    for group in [g.strip() for g in args.groups.split(",") if g.strip()]:
        if group not in manifest:
            ap.error(f"Group {group!r} not in {manifest_path}")
        items = manifest[group][: args.max_per_group] if args.max_per_group > 0 else manifest[group]
        t0 = time.time()
        for idx, it in enumerate(items):
            dt = -1.0
            try:
                text, dt, info = transcribe_one(args.url, it["wav"], model=args.model, system_prompt=args.system_prompt, timeout=args.timeout)
                out_items.append({
                    "group": group, "id": it["id"], "ref": it["ref"], "hyp": text,
                    "time_s": round(dt, 3), **info,
                })
            except Exception as exc:
                print(f"[{args.tag}] {group} #{idx} ERROR: {type(exc).__name__}: {exc}", flush=True)
                out_items.append({
                    "group": group, "id": it["id"], "ref": it["ref"], "hyp": "",
                    "time_s": -1.0, "error": f"{type(exc).__name__}: {exc}",
                })
            if (idx + 1) % 20 == 0 or idx + 1 == len(items):
                print(f"[{args.tag}] {group} {idx + 1}/{len(items)} last={dt:.2f}s", flush=True)
            if (idx + 1) % 10 == 0:
                args.out.write_text(json.dumps({"tag": args.tag, "url": args.url, "model": args.model, "items": out_items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[{args.tag}] {group} done in {time.time() - t0:.1f}s", flush=True)
        args.out.write_text(json.dumps({"tag": args.tag, "url": args.url, "model": args.model, "items": out_items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
