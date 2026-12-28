#!/usr/bin/env bash
# Upload the Polish wake-word model mirror (hf/hermes-wake-pl/) to Hugging Face.
#
# Prerequisites:
#   pip install huggingface_hub   (provides the `hf` CLI)
#   hf auth login                (log in to your own Hugging Face account)
#
# Usage:
#   ./tools/upload_hf.sh <hf_user_or_org>/<repo_name> [--private]
#
# Tip: pass --private on your first upload to inspect the model card and files on
# Hugging Face privately before flipping repository visibility to Public in the
# Hugging Face repo settings. (--private only applies when creating a new repo.)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$HERE/hf/hermes-wake-pl"
REPO_ID="${1:-}"
if [ -z "$REPO_ID" ]; then
    sed -n '2,20p' "$0" >&2
    exit 2
fi
shift

EXTRA_ARGS=()
for arg in "$@"; do
    case "$arg" in
        --private) EXTRA_ARGS+=("--private") ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

if ! command -v hf >/dev/null 2>&1; then
    echo "ERROR: 'hf' CLI not found on PATH. Install with: pip install huggingface_hub" >&2
    exit 1
fi
if [ ! -f "$SRC/README.md" ] || [ ! -f "$SRC/hermes_win_linear_dyn.onnx" ]; then
    echo "ERROR: expected model card and ONNX in $SRC" >&2
    exit 1
fi

# Verify exact ONNX SHA-256 before uploading (prevents truncated/corrupted model uploads).
python3 - "$SRC/hermes_win_linear_dyn.onnx" <<'PYEOF'
import hashlib, sys
expected = "b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2"
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(65536), b""):
        h.update(chunk)
got = h.hexdigest()
if got != expected:
    raise SystemExit(f"ONNX SHA-256 mismatch! got {got}, expected {expected}")
print(f"ONNX SHA-256 verified: {got}")
PYEOF

if [ ${#EXTRA_ARGS[@]} -gt 0 ]; then
    exec hf upload "$REPO_ID" "$SRC" . --commit-message "Upload Polish Hermes wake-word model (MIT)" "${EXTRA_ARGS[@]}"
else
    exec hf upload "$REPO_ID" "$SRC" . --commit-message "Upload Polish Hermes wake-word model (MIT)"
fi
