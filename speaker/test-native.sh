#!/usr/bin/env bash
# Build and run native x86_64 unit/integration tests for speaker code and scripts.
# Uses a temporary build directory outside the repository (auto-cleaned on exit),
# so running this script never leaves binaries or .o files inside speaker/.
#
# Optional environment:
#   HOST_CXX (default g++), HOST_CC (default gcc)
#   BUILD_DIR: if set to a directory containing ARM cross-compiled binaries,
#              also runs the full fake-ssh deploy.sh E2E test against them.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CXX="${HOST_CXX:-g++}"
CC="${HOST_CC:-gcc}"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/hermes-speaker-native.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT INT TERM

echo "== Native build directory: $WORK =="
CXXFLAGS=(-std=gnu++17 -O2 -Wall -Wextra -Werror -pthread)
CFLAGS=(-std=gnu11 -O2 -Wall -Wextra -Werror)

echo "== [1/9] C++ estimator and audio-source gate unit tests =="
"$CXX" "${CXXFLAGS[@]}" "$SCRIPT_DIR/tests/test_auto_volume_local.cpp" -o "$WORK/test_auto_volume_local"
"$WORK/test_auto_volume_local"

echo "== [2/9] C++ control protocol parser tests =="
"$CXX" "${CXXFLAGS[@]}" "$SCRIPT_DIR/tests/test_control_protocol.cpp" -o "$WORK/test_control_protocol"
"$WORK/test_control_protocol"

echo "== [3/9] C++ volume arbitration tests (/tmp sandbox) =="
"$CXX" "${CXXFLAGS[@]}" "$SCRIPT_DIR/tests/test_volume_arbitration.cpp" -o "$WORK/test_volume_arbitration"
"$WORK/test_volume_arbitration"

echo "== [4/9] Stream passthrough + EOF + audio-source gate e2e on real auto-volume-local binary =="
"$CXX" "${CXXFLAGS[@]}" "$SCRIPT_DIR/src/auto-volume-local.cpp" -o "$WORK/auto-volume-local"
python3 - "$WORK/auto-volume-local" <<'PY'
import os
import subprocess
import sys

binary = sys.argv[1]
# Deterministic awkward byte stream: 3200*3 + 777 stereo frames plus 5 odd trailing bytes.
total_frames = 3200 * 3 + 777
buf = bytearray()
state = 12345
for i in range(total_frames):
    for ch in (0, 1):
        state = (1103515245 * state + 12345) & 0x7fffffff
        val = (state % 200000) - 100000
        buf += int(val * 65536 // 16).to_bytes(4, "little", signed=True)
buf += b"\x01\x02\x03\x04\x05"

# Write to stdin in irregular fragment sizes, read stdout concurrently via communicate
# on chunked input through a thread so pipe buffers never deadlock.
import threading

env = dict(os.environ)
for k in ("HERMES_BASE_DIR", "HERMES_TMP_DIR", "HERMES_CONTROL_SOCKET"):
    env.pop(k, None)
import tempfile
sandbox = tempfile.mkdtemp(prefix="avl-eof-")
p = subprocess.Popen(
    [binary, "--base-dir", sandbox, "--tmp-dir", sandbox, "--sock", os.path.join(sandbox, "d.sock")],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
)
chunks = []
pos = 0
pattern = [1, 3, 7, 13, 8191, 25603, 65537, 5, 4096]
idx = 0
while pos < len(buf):
    n = pattern[idx % len(pattern)]
    chunks.append(bytes(buf[pos:pos + n]))
    pos += n
    idx += 1

def writer():
    try:
        for c in chunks:
            p.stdin.write(c)
            p.stdin.flush()
        p.stdin.close()
    except BrokenPipeError:
        pass

t = threading.Thread(target=writer)
t.start()
out = p.stdout.read()
err = p.stderr.read()
rc = p.wait(timeout=10)
t.join(timeout=5)
assert rc == 0, f"unexpected exit code {rc}: {err!r}"
assert out == bytes(buf), f"passthrough mismatch: {len(out)} vs {len(buf)} bytes"
import shutil
shutil.rmtree(sandbox, ignore_errors=True)
print(f"passthrough byte-identical ({len(out)} bytes fed in {len(chunks)} fragments), clean EOF exit=0 (OK)")
PY
AUTO_VOLUME_TEST_BIN="$WORK/auto-volume-local" "$WORK/test_auto_volume_local"

echo "== [5/9] no-op stub behavior tests (native) =="
"$CC" "${CFLAGS[@]}" "$SCRIPT_DIR/src/noop_exit0.c" -o "$WORK/noop_exit0"
"$CC" "${CFLAGS[@]}" "$SCRIPT_DIR/src/noop_idle.c" -o "$WORK/noop_idle"
"$WORK/noop_exit0"
python3 - "$WORK/noop_idle" <<'PY'
import signal, subprocess, sys, time
p = subprocess.Popen([sys.argv[1]])
time.sleep(0.2)
assert p.poll() is None, "noop_idle exited early"
p.send_signal(signal.SIGTERM)
time.sleep(0.2)
assert p.poll() is None, "noop_idle should ignore SIGTERM"
p.send_signal(signal.SIGKILL)
p.wait(timeout=5)
print("noop_exit0 returns 0; noop_idle stays alive, ignores SIGTERM, exits on SIGKILL (OK)")
PY

echo "== [6/9] night-guard.sh policy shell tests =="
sh "$SCRIPT_DIR/tests/test_night_guard.sh"
bash "$SCRIPT_DIR/tests/test_night_guard.sh"

echo "== [7/9] control-command.sh TCP wire tests (mocked audio/net) =="
sh "$SCRIPT_DIR/tests/test_control_command.sh"

echo "== [8/9] music scripts deferred-start and arbitration sandbox tests =="
sh "$SCRIPT_DIR/tests/test_music_scripts.sh"

echo "== [9/9] deploy.sh / deploy-remote.sh tests =="
BUILD_DIR="${BUILD_DIR:-}" bash "$SCRIPT_DIR/tests/test_deploy.sh"

echo "ALL NATIVE SPEAKER TESTS PASSED"
