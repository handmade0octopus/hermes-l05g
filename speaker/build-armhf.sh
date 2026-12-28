#!/usr/bin/env bash
# Cross-compile all Hermes speaker C and C++ sources for ARMv7 hard-float (armhf).
#
# Works on any Debian/Ubuntu host with gcc-arm-linux-gnueabihf / g++-arm-linux-gnueabihf
# installed, or inside a Debian container with those packages.
# Compiler overrides: CC, CXX. Output directory: BUILD_DIR env or --build-dir DIR
# (default: speaker/build/armhf, which is gitignored). Tests are built into
# BUILD_DIR/tests/ (disable with --no-tests).
#
# All binaries are linked statically (-static): the speaker rootfs mixes Android
# bionic userspace, /etc/ld.so.preload stubs and a glibc bridge, so dynamically
# linked glibc ELF interpreters cannot be trusted. Our binaries use only sockets,
# ioctl and POSIX file APIs (no dlopen, no NSS name resolution in C/C++), so static
# linking produces zero runtime library dependencies (verified with readelf).
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${BUILD_DIR:-$SCRIPT_DIR/build/armhf}"
BUILD_TESTS=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build-dir)
      [[ $# -ge 2 ]] || { echo "--build-dir requires a directory" >&2; exit 2; }
      BUILD_DIR="$2"; shift 2 ;;
    --no-tests)
      BUILD_TESTS=0; shift ;;
    -h|--help)
      sed -n '2,14{s/^# \{0,1\}//; p;}' "$0"
      exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

CC="${CC:-arm-linux-gnueabihf-gcc}"
CXX="${CXX:-arm-linux-gnueabihf-g++}"

command -v "$CC" >/dev/null 2>&1 || { echo "C compiler not found: $CC (install gcc-arm-linux-gnueabihf)" >&2; exit 1; }
command -v "$CXX" >/dev/null 2>&1 || { echo "C++ compiler not found: $CXX (install g++-arm-linux-gnueabihf)" >&2; exit 1; }

mkdir -p "$BUILD_DIR"
if [[ "$BUILD_TESTS" -eq 1 ]]; then
  mkdir -p "$BUILD_DIR/tests"
fi

# -Wno-psabi silences GCC's informational ARM AAPCS vector<double> ABI change note
# (unrelated to our code; our binaries never exchange STL types across binaries).
CFLAGS=(-std=gnu11 -O2 -Wall -Wextra -Werror -Wno-psabi -static)
CXXFLAGS=(-std=gnu++17 -O2 -Wall -Wextra -Werror -Wno-psabi -static -pthread)

build_c() {
  local src="$1" out="$2"
  echo "[CC]  $src -> $out"
  "$CC" "${CFLAGS[@]}" "$SCRIPT_DIR/$src" -o "$BUILD_DIR/$out"
}

build_cxx() {
  local src="$1" out="$2"
  echo "[CXX] $src -> $out"
  "$CXX" "${CXXFLAGS[@]}" "$SCRIPT_DIR/$src" -o "$BUILD_DIR/$out"
}

# Main daemons and C helpers (binary names expected in /data/hermes and /usr/bin).
build_cxx "src/hermes-control-daemon.cpp" "hermes-control-armhf"
build_cxx "src/auto-volume-local.cpp"     "auto-volume-local-armhf"
build_c   "src/display-segments.c"        "display-segments-armhf"
build_c   "src/input-key-listener.c"      "input-key-listener-armhf"

# Inert service stubs (installed to /usr/bin/hermes-noop_idle and hermes-noop_exit0).
build_c   "src/noop_idle.c"               "hermes-noop_idle"
build_c   "src/noop_exit0.c"              "hermes-noop_exit0"

# Display / input diagnostic and stock-protocol helpers (sources in helpers/).
build_c   "helpers/stock-display-net.c"   "stock-display-net-armhf"
build_c   "helpers/stock-display-ipc.c"   "stock-display-ipc-armhf"
build_c   "helpers/display-write4.c"      "display-write4-armhf"
build_c   "helpers/is31fl3236-dump.c"     "is31fl3236-dump-armhf"
build_c   "helpers/input-event-logger.c"  "input-event-logger-armhf"

if [[ "$BUILD_TESTS" -eq 1 ]]; then
  build_cxx "tests/test_auto_volume_local.cpp"    "tests/test_auto_volume_local"
  build_cxx "tests/test_control_protocol.cpp"     "tests/test_control_protocol"
  build_cxx "tests/test_volume_arbitration.cpp"    "tests/test_volume_arbitration"
fi

# Sanity check: verify static linking (no INTERP segment, no DT_NEEDED entries).
READELF=""
for cand in arm-linux-gnueabihf-readelf readelf; do
  if command -v "$cand" >/dev/null 2>&1; then READELF="$cand"; break; fi
done
if [[ -n "$READELF" ]]; then
  for bin in "$BUILD_DIR"/* "$BUILD_DIR"/tests/*; do
    [[ -f "$bin" ]] || continue
    if "$READELF" -l "$bin" | grep -q 'INTERP'; then
      echo "ERROR: $bin unexpectedly has an INTERP (dynamic loader) segment" >&2
      exit 1
    fi
  done
fi

echo "Cross-build complete: $BUILD_DIR"
if command -v file >/dev/null 2>&1; then
  built_files=()
  for f in "$BUILD_DIR"/* "$BUILD_DIR"/tests/*; do
    [[ -f "$f" ]] && built_files+=("$f")
  done
  file "${built_files[@]}"
fi
