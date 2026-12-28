#!/bin/sh
# Offline sandbox tests for music-control.sh, music-voice.sh, music-loop.sh,
# music-stream-run.sh and music-deferred-check.sh.
# Uses stub hermes-control-armhf (file state + flock), stub $HERMES_BUSYBOX (ps/mv from
# real busybox, nc NEVER opens sockets), mock curl (logs only) and mock/fake aplay
# (never touches ALSA). Zero network traffic and zero audio hardware access.
set -eu

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
SB="$(mktemp -d "${TMPDIR:-/tmp}/hermes-music-sb.XXXXXX")"
trap 'rm -rf "$SB"' 0 INT TERM

SB_DIR="$SB" SPEAKER_DIR="$SCRIPT_DIR" PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

SB = Path(os.environ["SB_DIR"])
SP = Path(os.environ["SPEAKER_DIR"])
BASE = SB / "base"
TMPD = SB / "tmp"
MOCKBIN = SB / "mockbin"
for d in (BASE, TMPD, MOCKBIN):
    d.mkdir(parents=True, exist_ok=True)

TOKEN = "sandbox-music-token-123"
(BASE / "token").write_text(TOKEN + "\n")
(BASE / "hermes-speaker.conf").write_text(
    'HERMES_SERVER_IP="127.0.0.1"\n'
    'HERMES_BRIDGE_HTTP_PORT="8765"\n'
    'HERMES_BRIDGE_PCM_PORT="8766"\n'
    'HERMES_CONTROL_PORT="8767"\n'
    'HERMES_CALLBACK_PORT="8768"\n'
    'HERMES_MUSIC_CTRL_PORT="8770"\n'
    'HERMES_MUSIC_STREAM_PORT="8794"\n'
    'HERMES_MUSIC_HTTP_PORT="8795"\n'
    'HERMES_MUSIC_ENABLED="1"\n'
    'HERMES_ALSA_PLAYBACK_DEVICE="hw:0,2"\n'
    f'HERMES_TOKEN_FILE="{BASE}/token"\n'
)
(BASE / "noip.conf").write_text(
    'HERMES_MUSIC_STREAM_PORT="8794"\n'
    'HERMES_MUSIC_HTTP_PORT="8795"\n'
    'HERMES_ALSA_PLAYBACK_DEVICE="hw:0,2"\n'
    f'HERMES_TOKEN_FILE="{BASE}/token"\n'
)

shutil.copy2(SP / "hermes-env.sh", BASE / "hermes-env.sh")
for name in (
    "music-control.sh", "music-voice.sh", "music-loop.sh",
    "music-stream-run.sh", "music-deferred-check.sh",
):
    shutil.copy2(SP / name, BASE / name)
    (BASE / name).chmod(0o755)

STATE = TMPD / "daemon-state.json"
LOCKF = TMPD / "daemon-state.lock"
CMDS = TMPD / "daemon-cmds.log"
SPAWNS = TMPD / "stream-spawns.log"
CURL_LOG = TMPD / "curl-calls.log"
BB_NC_LOG = TMPD / "busybox-nc.log"
APLAY_ARGS_LOG = TMPD / "aplay-args.log"
APLAY_BYTES_LOG = TMPD / "aplay-bytes.log"

# 1. Stub $HERMES_BUSYBOX: real ps/mv/test, stub nc that NEVER opens sockets.
busybox = SB / "busybox"
busybox.write_text(f"""#!/bin/sh
sub="${{1:-}}"
if [ $# -gt 0 ]; then shift; fi
case "$sub" in
  ps) exec /usr/bin/busybox ps "$@" ;;
  mv) exec /usr/bin/busybox mv "$@" ;;
  test) exec /usr/bin/busybox test "$@" ;;
  nc)
    echo "nc $*" >> "{BB_NC_LOG}"
    case " $* " in
      *" -l "*)
        # Listener mode used by music-loop.sh: pretend to serve one client briefly.
        sleep 0.2
        exit 0
        ;;
    esac
    if [ "${{SB_FAKE_NC_STREAM:-0}}" = "1" ]; then
      head -c 32768 /dev/zero
      exit 0
    fi
    # Consume stdin to EOF (callers pass </dev/null) so pipes never block.
    cat >/dev/null 2>&1 || true
    exit 0
    ;;
  "") exit 2 ;;
  *) exec /usr/bin/busybox "$sub" "$@" ;;
esac
""")
busybox.chmod(0o755)

# 2. Mock curl: logs arguments only; optional failure flag or concurrent START race.
curl_mock = MOCKBIN / "curl"
curl_mock.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{CURL_LOG}"
if [ -f "{TMPD}/fail-curl" ]; then
  exit 22
fi
case " $* " in
  */api/voice/resume*)
    if [ -f "{TMPD}/curl-triggers-start" ]; then
      ( printf '%s START\\n' "{TOKEN}" | sh "{BASE}/music-control.sh" >/dev/null 2>&1 || true ) </dev/null >/dev/null 2>&1 &
    fi
    ;;
esac
exit 0
""")
curl_mock.chmod(0o755)

# 3. Mock aplay in PATH (for real music-stream-run.sh test): counts stdin bytes only.
aplay_mock = MOCKBIN / "aplay"
aplay_mock.write_text(f"""#!/bin/sh
echo "$*" >> "{APLAY_ARGS_LOG}"
wc -c >> "{APLAY_BYTES_LOG}"
exit 0
""")
aplay_mock.chmod(0o755)

# 4. Stub hermes-control-armhf (flock-protected state + command log).
client_py = SB / "stub_client.py"
client_py.write_text(f"""#!/usr/bin/env python3
import fcntl, json, os, sys
from pathlib import Path

STATE = Path({str(STATE)!r})
LOCKF = Path({str(LOCKF)!r})
CMDS = Path({str(CMDS)!r})
TMPD = Path({str(TMPD)!r})

def snap10(v):
    return max(0, min(100, ((v + 5) // 10) * 10))

with open(LOCKF, "w") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    if STATE.exists():
        st = json.loads(STATE.read_text())
    else:
        st = {{
            "voice": 0, "voice_gen": 0, "voice_dac": None,
            "music_active": 0, "music_volume": 20,
            "volume_state": "60", "manual_volume": 60, "auto_target": 50, "muted": 0,
        }}
    args = sys.argv[1:]
    with open(CMDS, "a") as cf:
        cf.write(" ".join(args) + "\\n")

    def auto_mode():
        return st["volume_state"] == "AUTO"

    def voice_vol():
        return st["auto_target"] if auto_mode() else st["manual_volume"]

    def source():
        if st["voice"]:
            return "VOICE"
        if st["music_active"]:
            return "MUSIC"
        return "IDLE"

    def recompute_dac():
        if st["voice"]:
            if st.get("voice_dac") is None:
                st["voice_dac"] = voice_vol()
            dac = st["voice_dac"]
        else:
            st["voice_dac"] = None
            dac = st["music_volume"] if st["music_active"] else voice_vol()
        (TMPD / "hermes-audio-source").write_text(source() + "\\n")
        marker = TMPD / "hermes-music-active"
        if st["music_active"]:
            marker.write_text("1\\n")
        elif marker.exists():
            marker.unlink()
        return dac

    def status():
        ma = st["music_active"]
        v = st["voice"]
        mv = st["music_volume"]
        vv = voice_vol()
        man = st["manual_volume"]
        mode = "AUTO" if auto_mode() else str(man)
        vmode = "AUTO" if auto_mode() else "MANUAL"
        dac = st.get("dac", vv)
        return (
            f"OK muted={{st['muted']}} mode={{mode}} auto_target={{st['auto_target']}} "
            f"inputs=1 display=CLOCK generation=1 source={{source()}} music_active={{ma}} "
            f"voice={{v}} music_volume={{mv}} voice_volume={{vv}} manual_volume={{man}} "
            f"voice_mode={{vmode}} voice_gen={{st['voice_gen']}} dac={{dac}}"
        )

    out = None
    code = 0
    if not args or args[0] == "STATUS" or (args[0] == "VOLUME" and (len(args) == 1 or args[1] in ("GET", "STATUS"))):
        recompute_dac()
        st["dac"] = st.get("dac", voice_vol())
        out = status()
    elif args[0] == "PING":
        out = "OK pong"
    elif args[0] == "VOLUME":
        sub = args[1] if len(args) > 1 else "GET"
        if sub == "SET" and len(args) >= 3:
            if args[2] == "AUTO":
                st["volume_state"] = "AUTO"
            else:
                try:
                    n = int(args[2])
                    assert 0 <= n <= 100
                except Exception:
                    print("ERR volume value")
                    sys.exit(2)
                s = snap10(n)
                st["manual_volume"] = s
                st["volume_state"] = str(s)
            st["voice_dac"] = voice_vol()
            st["dac"] = recompute_dac()
            out = status()
        elif sub in ("CANDIDATE", "AUTO") and len(args) >= 3:
            try:
                n = int(args[2])
                assert 0 <= n <= 100
            except Exception:
                print("ERR volume target")
                sys.exit(2)
            st["auto_target"] = snap10(n)
            if auto_mode() and not st["voice"] and not st["music_active"]:
                st["dac"] = recompute_dac()
            out = status()
        elif sub == "UP":
            if st["music_active"] and not st["voice"]:
                st["music_volume"] = min(100, st["music_volume"] + 10)
            elif not auto_mode():
                st["manual_volume"] = min(100, st["manual_volume"] + 10)
                st["volume_state"] = str(st["manual_volume"])
                st["voice_dac"] = voice_vol()
            st["dac"] = recompute_dac()
            out = status()
        elif sub == "DOWN":
            if st["music_active"] and not st["voice"]:
                st["music_volume"] = max(0, st["music_volume"] - 10)
            else:
                st["manual_volume"] = max(0, (100 if auto_mode() else st["manual_volume"]) - 10)
                st["volume_state"] = str(st["manual_volume"])
                st["voice_dac"] = voice_vol()
            st["dac"] = recompute_dac()
            out = status()
        else:
            out = status()
    elif args[0] == "MUSIC":
        sub = args[1] if len(args) > 1 else "STATUS"
        if sub in ("STATUS", "GET"):
            out = status()
        elif sub == "START":
            if len(args) >= 3:
                try:
                    n = int(args[2])
                    assert 0 <= n <= 100
                except Exception:
                    print("ERR music volume value")
                    sys.exit(2)
                st["music_volume"] = n
            st["music_active"] = 1
            st["dac"] = recompute_dac()
            out = status()
        elif sub in ("STOP", "OFF"):
            st["music_active"] = 0
            st["dac"] = recompute_dac()
            out = status()
        elif sub == "SET" and len(args) >= 3:
            try:
                n = int(args[2])
                assert 0 <= n <= 100
            except Exception:
                print("ERR music volume value")
                sys.exit(2)
            st["music_volume"] = n
            st["dac"] = recompute_dac()
            out = status()
        elif sub == "UP":
            st["music_volume"] = min(100, st["music_volume"] + 10)
            st["dac"] = recompute_dac()
            out = status()
        elif sub == "DOWN":
            st["music_volume"] = max(0, st["music_volume"] - 10)
            st["dac"] = recompute_dac()
            out = status()
        else:
            print("ERR music syntax")
            sys.exit(2)
    elif args[0] == "VOICE":
        sub = args[1] if len(args) > 1 else "STATUS"
        if sub in ("START", "BEGIN"):
            st["voice"] = 1
            st["voice_gen"] += 1
            st["dac"] = recompute_dac()
        elif sub in ("END", "STOP"):
            if len(args) >= 3:
                try:
                    g = int(args[2])
                    assert g >= 0
                except Exception:
                    print("ERR voice gen")
                    sys.exit(2)
                if g != st["voice_gen"]:
                    print(status())
                    sys.exit(0)
            st["voice"] = 0
            st["dac"] = recompute_dac()
        st["dac"] = st.get("dac", voice_vol())
        out = status()
    else:
        print("ERR unknown command")
        sys.exit(2)

    tmp_out = STATE.with_name(f"daemon-state.{{os.getpid()}}.json")
    tmp_out.write_text(json.dumps(st))
    os.replace(tmp_out, STATE)
print(out)
sys.exit(code)
""")
client_py.chmod(0o755)
shutil.copy2(client_py, BASE / "hermes-control-armhf")
(BASE / "hermes-control-armhf").chmod(0o755)

# 5. Real music-stream-run.sh test (mock nc emits 32 KiB, mock aplay counts bytes, no ALSA).
env_base = dict(os.environ)
env_base.update({
    "HERMES_BASE_DIR": str(BASE),
    "HERMES_TMP_DIR": str(TMPD),
    "HERMES_BUSYBOX": str(busybox),
    "PATH": str(MOCKBIN) + ":/usr/bin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
})

def run_proc(argv, env=None, inp=None, timeout=10, check=True):
    p = subprocess.run(
        argv, input=inp, capture_output=True, env=env or env_base,
        timeout=timeout, cwd=str(SB),
    )
    if check and p.returncode != 0:
        raise AssertionError(
            f"command {argv} failed rc={p.returncode}\nstdout={p.stdout!r}\nstderr={p.stderr!r}"
        )
    return p

# Real music-stream-run.sh with empty HERMES_SERVER_IP fails cleanly.
e_noip = dict(env_base, HERMES_SERVER_IP="", HERMES_CONF=str(BASE / "noip.conf"))
p = run_proc(["sh", str(BASE / "music-stream-run.sh")], env=e_noip, check=False)
assert p.returncode != 0, "music-stream-run.sh succeeded without HERMES_SERVER_IP"
assert b"HERMES_SERVER_IP" in p.stderr, f"missing English error on stderr: {p.stderr!r}"

# Real music-stream-run.sh with stub nc stream + mock aplay consumes exact PCM format.
e_stream = dict(env_base, SB_FAKE_NC_STREAM="1")
p = run_proc(["sh", str(BASE / "music-stream-run.sh")], env=e_stream)
assert p.returncode == 0
nc_lines = BB_NC_LOG.read_text().splitlines()
assert f"nc 127.0.0.1 8794" in nc_lines[-1], f"unexpected nc args: {nc_lines[-1]}"
ap_args = APLAY_ARGS_LOG.read_text().splitlines()[-1]
assert ap_args == "-q -D hw:0,2 -t raw -f S16_LE -r 48000 -c 2", f"unexpected aplay args: {ap_args}"
ap_bytes = int(APLAY_BYTES_LOG.read_text().splitlines()[-1].strip())
assert ap_bytes == 32768, f"expected 32768 PCM bytes through aplay, got {ap_bytes}"
print("real music-stream-run.sh PCM format + clean missing-IP failure OK")

# 6. Replace $BASE/music-stream-run.sh with fake long-running session for lifecycle tests:
#    spawns a child with argv[0] = exact production raw aplay string (running sleep 300).
fake_stream_py = SB / "fake_stream.py"
fake_stream_py.write_text(f"""import os, time
from pathlib import Path
pid = os.getpid()
pgid = os.getpgrp()
with open({str(SPAWNS)!r}, "a") as f:
    f.write(f"{{pid}} {{pgid}}\\n")
    f.flush()
cpid = os.fork()
if cpid == 0:
    os.execv("/bin/sleep", ["aplay -q -D hw:0,2 -t raw -f S16_LE -r 48000 -c 2", "300"])
while True:
    time.sleep(5)
""")
(BASE / "music-stream-run.sh").write_text(
    "#!/bin/sh\n"
    f'exec python3 "{fake_stream_py}"\n'
)
(BASE / "music-stream-run.sh").chmod(0o755)

# Track all created process groups so finally cleanup is 100% guaranteed.
known_pgids = set()
dummies = []

def spawn_sleep_dummy(argv0):
    p = subprocess.Popen([argv0, "300"], executable="/bin/sleep")
    dummies.append(p)
    return p

# Innocent processes that must NEVER be killed by music scripts:
d_arecord = spawn_sleep_dummy("arecord -q -D hw:0,3 -f S32_LE -r 16000 -c 2 -t raw")
d_ctrlloop = spawn_sleep_dummy("/bin/sh /data/hermes/control-loop.sh")
d_chime = spawn_sleep_dummy("aplay -q -D hw:0,2 /data/hermes/chime-armed.wav")
d_ttswav = spawn_sleep_dummy("aplay -q -D hw:0,2 /tmp/hermes-reply-999.wav")
d_micnc = spawn_sleep_dummy("nc 127.0.0.1 8766")
# Music nc process on HERMES_MUSIC_STREAM_PORT (SHOULD be killed by music stop):
d_musicnc = spawn_sleep_dummy("nc 127.0.0.1 8794")

def read_state():
    with open(LOCKF, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        if not STATE.exists():
            fcntl.flock(lf, fcntl.LOCK_UN)
            run_proc([str(BASE / "hermes-control-armhf"), "STATUS"])
            with open(LOCKF, "a+") as lf2:
                fcntl.flock(lf2, fcntl.LOCK_EX)
                return json.loads(STATE.read_text())
        return json.loads(STATE.read_text())

def write_state(**kw):
    st = read_state()
    st.update(kw)
    # Recompute dac/voice_dac via daemon STATUS after direct state reset.
    tmp = STATE.with_name(f"seed-{os.getpid()}.json")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, STATE)
    if "voice_dac" not in kw:
        st2 = read_state()
        st2["voice_dac"] = None
        tmp.write_text(json.dumps(st2))
        os.replace(tmp, STATE)
    run_proc([str(BASE / "hermes-control-armhf"), "STATUS"])
    return read_state()

def run_client(*args):
    return run_proc([str(BASE / "hermes-control-armhf"), *args])

def run_ctrl(cmdline, check=True, timeout=10, env=None, token=TOKEN):
    return run_proc(["sh", str(BASE / "music-control.sh")], env=env,
                    inp=f"{token} {cmdline}\n".encode(), check=check, timeout=timeout)

def run_voice_script(*args, env=None):
    p = subprocess.run(["sh", str(BASE / "music-voice.sh"), *args],
                       capture_output=True, env=env or env_base, timeout=10, cwd=str(SB))
    assert p.returncode == 0, f"music-voice.sh {args} exited {p.returncode}: {p.stderr!r}"
    return p.stdout.decode().strip()

def run_deferred_check():
    return run_proc(["sh", str(BASE / "music-deferred-check.sh")], check=False)

def music_aplay_pids():
    out = []
    needle = "aplay -q -D hw:0,2 -t raw -f S16_LE -r 48000 -c 2"
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
        except OSError:
            continue
        cmd = raw.replace(b"\x00", b" ").decode(errors="replace")
        if cmd.startswith(needle):
            out.append(int(entry))
    return out

def spawn_lines():
    if not SPAWNS.exists():
        return []
    lines = [ln for ln in SPAWNS.read_text().splitlines() if ln.strip()]
    for ln in lines:
        parts = ln.split()
        if len(parts) == 2 and parts[1].isdigit():
            known_pgids.add(int(parts[1]))
    return lines

def wait_until(pred, timeout_s=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if pred():
            return True
        time.sleep(0.05)
    return bool(pred())

def cmds_since(n):
    if not CMDS.exists():
        return []
    lines = CMDS.read_text().splitlines()
    return lines[n:]

def cmd_count():
    return len(CMDS.read_text().splitlines()) if CMDS.exists() else 0

def field(s, k):
    for tok in s.split():
        if tok.startswith(k + "="):
            return tok.split("=", 1)[1]
    return ""

try:
    # Initialize daemon state file cleanly.
    write_state(voice=0, voice_gen=1, voice_dac=None, music_active=0, music_volume=20,
                volume_state="40", manual_volume=40, auto_target=50)

    # --- A. Auth & MVOL/VVOL validation ---
    n0 = cmd_count()
    p = run_ctrl("MVOL SET 30", check=False, token="wrong-token")
    assert p.returncode != 0, "wrong token accepted on port music ctrl"
    assert cmd_count() == n0, "wrong token reached daemon"

    run_ctrl("MVOL SET 35")
    st = read_state()
    assert st["music_volume"] == 35, f"MVOL SET 35 gave music_volume={st['music_volume']}"
    assert st["volume_state"] == "40" and st["manual_volume"] == 40, "music command touched voice state"

    for bad in ("MVOL SET -1", "MVOL SET 101", "MVOL SET abc", "MVOL SET", "MVOL SET 20 30", "MVOL FOO 10"):
        n0 = cmd_count()
        p = run_ctrl(bad, check=False)
        assert p.returncode != 0, f"{bad} unexpectedly succeeded: {p.stdout!r}"
        new_c = cmds_since(n0)
        assert all(not c.startswith("MUSIC ") for c in new_c), f"{bad} reached daemon: {new_c}"

    mv_before = read_state()["music_volume"]
    run_ctrl("MVOL UP")
    assert read_state()["music_volume"] == min(100, mv_before + 10)
    run_ctrl("MVOL DOWN")
    assert read_state()["music_volume"] == mv_before
    p = run_ctrl("MVOL GET")
    assert p.stdout.decode().startswith("OK "), f"MVOL GET output: {p.stdout!r}"

    run_ctrl("VVOL SET 45")
    assert read_state()["manual_volume"] == 50 and read_state()["music_volume"] == mv_before
    for bad in ("VVOL SET 101", "VVOL SET -5", "VVOL SET abc", "VVOL SET", "VVOL FOO"):
        n0 = cmd_count()
        p = run_ctrl(bad, check=False)
        assert p.returncode != 0, f"{bad} unexpectedly succeeded"
        new_c = cmds_since(n0)
        assert all(not c.startswith("VOLUME ") for c in new_c), f"{bad} reached daemon: {new_c}"

    run_ctrl("VVOL AUTO")
    assert read_state()["volume_state"] == "AUTO"
    run_ctrl("VVOL SET 40")
    run_ctrl("VVOL UP")
    run_ctrl("VVOL DOWN")
    p = run_ctrl("VVOL GET")
    assert p.stdout.decode().startswith("OK ")
    p = run_ctrl("VOLSTATUS")
    assert p.stdout.decode().startswith("OK ") and "music_volume=" in p.stdout.decode()
    print("A. MVOL/VVOL/VOLSTATUS validation and voice/music isolation OK")

    # --- B. START while voice=1 creates deferred marker without starting stream; STATUS read-only ---
    run_ctrl("STOP")
    write_state(voice=1, voice_gen=10, voice_dac=None, music_active=0, music_volume=20,
                volume_state="40", manual_volume=40)
    if SPAWNS.exists():
        SPAWNS.unlink()
    p = run_ctrl("START")
    out = p.stdout.decode().strip()
    assert out.startswith("ok deferred voice=1"), f"expected ok deferred, got {out!r}"
    defer_file = TMPD / "hermes-music-deferred"
    assert defer_file.exists(), "deferred marker missing after START at voice=1"
    assert read_state()["music_active"] == 1
    assert len(spawn_lines()) == 0 and len(music_aplay_pids()) == 0

    p = run_ctrl("VOICE_STOP")
    assert p.stdout.decode().strip() == "ok voice-stopped"
    assert defer_file.exists(), "VOICE_STOP wrongly cleared deferred marker"
    run_deferred_check()
    assert defer_file.exists() and len(spawn_lines()) == 0

    # STATUS is strictly read-only: only daemon STATUS queries, no marker/pgid/state changes.
    defer_before = defer_file.read_bytes()
    n0 = cmd_count()
    p1 = run_ctrl("STATUS").stdout.decode().strip()
    p2 = run_ctrl("STATUS").stdout.decode().strip()
    for key in ("aplay_alive=0", "pcm_state=", "source=VOICE", "music_volume=20", "voice=1", "deferred=1"):
        assert key in p1, f"STATUS missing '{key}': {p1}"
    assert p1 == p2, f"STATUS changed between calls: {p1} vs {p2}"
    assert defer_file.exists() and defer_file.read_bytes() == defer_before
    new_c = cmds_since(n0)
    assert all(c == "STATUS" for c in new_c), f"STATUS issued non-STATUS daemon commands: {new_c}"
    st = read_state()
    assert st["music_active"] == 1 and st["voice"] == 1 and st["music_volume"] == 20
    print("B. deferred START, VOICE_STOP marker retention and read-only STATUS OK")

    # --- C. Deferred start exactly once under concurrent calls + HTTP START race ---
    (TMPD / "curl-triggers-start").touch()  # mock HTTP /api/voice/resume spawns racing START
    run_client("VOICE", "END")  # voice -> 0 in daemon, music_active stays 1
    assert read_state()["voice"] == 0 and read_state()["music_active"] == 1

    tasks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for _ in range(4):
            tasks.append(ex.submit(run_deferred_check))
            tasks.append(ex.submit(lambda: run_voice_script("resume")))
        for _ in range(4):
            tasks.append(ex.submit(lambda: run_ctrl("DEFER_START")))
        for t in tasks:
            t.result(timeout=10)

    assert wait_until(lambda: len(spawn_lines()) == 1 and len(music_aplay_pids()) == 1, 5.0), \
        f"deferred resume did not start stream: spawns={spawn_lines()} aplay={music_aplay_pids()}"
    time.sleep(0.8)  # allow racing HTTP curl STARTs to settle
    assert len(spawn_lines()) == 1, f"expected exactly 1 stream spawn, got {len(spawn_lines())}"
    assert len(music_aplay_pids()) == 1, f"expected exactly 1 music aplay, got {music_aplay_pids()}"
    assert not defer_file.exists(), "deferred marker not cleared after start"

    st_line = run_ctrl("STATUS").stdout.decode().strip()
    assert "aplay_alive=1" in st_line and "deferred=0" in st_line and "source=MUSIC" in st_line
    # Music volume stayed at remembered 20 (DEFER_START never re-sends MUSIC START).
    assert field(st_line, "music_volume") == "20"

    # Idempotent START when already running does not restart stream.
    p = run_ctrl("START")
    assert p.stdout.decode().startswith("ok already running"), p.stdout
    assert len(spawn_lines()) == 1 and len(music_aplay_pids()) == 1

    # VOICE_STOP kills music aplay and music nc, never touches innocent processes.
    run_ctrl("VOICE_STOP")
    assert wait_until(lambda: len(music_aplay_pids()) == 0, 3.0), "music aplay survived VOICE_STOP"
    assert wait_until(lambda: d_musicnc.poll() is not None, 3.0), "music nc (port 8794) not killed"
    assert all(d.poll() is None for d in (d_arecord, d_ctrlloop, d_chime, d_ttswav, d_micnc)), \
        "stop_music killed an innocent process (arecord/control-loop/chime/tts/mic nc)!"
    assert read_state()["music_active"] == 1, "VOICE_STOP wrongly cleared music_active"
    assert read_state()["manual_volume"] == 40 and read_state()["volume_state"] == "40"
    print("C. concurrent deferred resume + racing HTTP START starts exactly once; stop precision OK")

    # --- D. Background watcher starts deferred stream even when voice ends via raw VOICE END ---
    run_ctrl("STOP")
    time.sleep(0.3)
    if SPAWNS.exists():
        SPAWNS.unlink()
    (TMPD / "curl-triggers-start").unlink(missing_ok=True)
    write_state(voice=1, voice_gen=30, voice_dac=None, music_active=0, music_volume=25)
    run_ctrl("START")
    assert defer_file.exists() and len(spawn_lines()) == 0
    run_client("VOICE", "END")  # direct daemon VOICE END, no script hook
    assert wait_until(lambda: len(spawn_lines()) == 1 and not defer_file.exists(), 6.0), \
        "background watcher did not start deferred stream"
    assert wait_until(lambda: len(music_aplay_pids()) == 1, 2.0)
    time.sleep(1.2)
    assert len(spawn_lines()) == 1 and len(music_aplay_pids()) == 1, "watcher started duplicate streams"
    print("D. singleton background watcher starts deferred stream exactly once on raw VOICE END OK")

    # --- E. STOP before voice ends prevents any later start (no resurrection) ---
    run_ctrl("STOP")
    time.sleep(0.3)
    if SPAWNS.exists():
        SPAWNS.unlink()
    (TMPD / "curl-triggers-start").touch()
    write_state(voice=1, voice_gen=50, voice_dac=None, music_active=0, music_volume=20)
    run_ctrl("START")
    assert defer_file.exists()
    # User STOP on server too (server music state -> stopped; like .50 test line 541).
    (TMPD / "curl-triggers-start").unlink(missing_ok=True)
    run_ctrl("STOP")
    assert not defer_file.exists(), "STOP did not clear deferred marker"
    assert read_state()["music_active"] == 0
    run_client("VOICE", "END")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        tasks = [
            ex.submit(run_deferred_check),
            ex.submit(lambda: run_voice_script("resume")),
            ex.submit(lambda: run_ctrl("DEFER_START")),
        ] * 2
        for t in tasks:
            t.result(timeout=10)
    time.sleep(2.0)
    assert len(spawn_lines()) == 0 and len(music_aplay_pids()) == 0, "STOPped deferred music resurrected!"
    print("E. user STOP clears deferred marker and prevents later start OK")

    # --- F. Concurrent START storm (voice=0) starts exactly one stream ---
    run_ctrl("STOP")
    (TMPD / "curl-triggers-start").unlink(missing_ok=True)
    time.sleep(0.3)
    if SPAWNS.exists():
        SPAWNS.unlink()
    write_state(voice=0, voice_gen=60, voice_dac=None, music_active=0, music_volume=20)
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
        for _ in range(8):
            jobs.append(ex.submit(run_ctrl, "START"))
            jobs.append(ex.submit(run_ctrl, "START 30"))
        for _ in range(4):
            jobs.append(ex.submit(lambda: run_voice_script("resume")))
            jobs.append(ex.submit(run_deferred_check))
        for j in jobs:
            j.result(timeout=15)
    assert wait_until(lambda: len(music_aplay_pids()) == 1, 3.0)
    time.sleep(0.5)
    assert len(spawn_lines()) == 1, f"concurrent START storm spawned {len(spawn_lines())} streams"
    assert len(music_aplay_pids()) == 1
    print("F. concurrent START storm (8 START + 8 START 30 + hooks) spawns exactly 1 stream OK")

    # --- G. music-voice.sh resilience: empty IP and failing curl still exit 0 & arbitrate locally ---
    run_ctrl("STOP")
    write_state(voice=1, voice_gen=70, voice_dac=None, music_active=0)
    e_novoice = dict(env_base, HERMES_SERVER_IP="", HERMES_CONF=str(BASE / "noip.conf"))
    ncurl = len(CURL_LOG.read_text().splitlines()) if CURL_LOG.exists() else 0
    out = run_voice_script("pause", env=e_novoice)
    assert out.startswith("voice_gen=") and out.split("=", 1)[1].isdigit(), f"pause stdout: {out!r}"
    assert read_state()["voice"] == 1
    out = run_voice_script("resume", env=e_novoice)
    assert read_state()["voice"] == 0, "resume with empty HERMES_SERVER_IP failed to end local voice"
    ncurl_after = len(CURL_LOG.read_text().splitlines()) if CURL_LOG.exists() else 0
    assert ncurl_after == ncurl, "curl invoked despite empty HERMES_SERVER_IP"

    (TMPD / "fail-curl").touch()
    write_state(voice=1, voice_gen=80, voice_dac=None, music_active=0)
    out = run_voice_script("pause")
    assert out.startswith("voice_gen=")
    t0 = time.monotonic()
    run_voice_script("resume")
    assert time.monotonic() - t0 < 4.0, "music-voice.sh resume hung on failing HTTP"
    assert read_state()["voice"] == 0
    # Stale resume gen never ends newer voice:
    st_before = run_client("VOICE", "START").stdout.decode()
    g_cur = int(field(st_before, "voice_gen"))
    run_voice_script("resume", str(g_cur - 1))
    assert read_state()["voice"] == 1, "stale resume ended newer voice phase!"
    run_voice_script("resume", str(g_cur))
    assert read_state()["voice"] == 0
    (TMPD / "fail-curl").unlink(missing_ok=True)
    print("G. music-voice.sh non-fatal HTTP, empty-IP and stale-gen safety OK")

    # --- H. music-loop.sh port validation and singleton supervisor lock ---
    for bad_port in ("abc", "0", "70000", "-5", "12x"):
        bad_conf = BASE / f"badport-{bad_port.replace('-', 'm')}.conf"
        bad_conf.write_text(f'HERMES_MUSIC_CTRL_PORT="{bad_port}"\n')
        env_lp = dict(env_base, HERMES_CONF=str(bad_conf))
        p = run_proc(["sh", str(BASE / "music-loop.sh")], env=env_lp, check=False, timeout=5)
        assert p.returncode == 2 and b"HERMES_MUSIC_CTRL_PORT" in p.stderr, \
            f"music-loop.sh accepted bad port {bad_port!r}: rc={p.returncode} err={p.stderr!r}"

    procs = []
    try:
        for _ in range(2):
            p = subprocess.Popen(["sh", str(BASE / "music-loop.sh")], env=env_base,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, cwd=str(SB))
            procs.append(p)
            time.sleep(0.15)
        wlock = TMPD / "hermes-music-loop-watch.lock"
        assert wlock.is_dir(), "music-loop.sh supervisor lock not created"
        owner1 = (wlock / "owner").read_text().strip()
        time.sleep(0.5)
        owner2 = (wlock / "owner").read_text().strip()
        assert owner1 == owner2 and owner1.isdigit(), "second music-loop.sh replaced supervisor lock"
        # Exactly one supervisor owner alive.
        assert (Path(f"/proc/{owner1}").exists()), "supervisor owner process not running"
        # Stub nc -l invoked on configured music port (never real socket).
        assert wait_until(lambda: BB_NC_LOG.exists() and
                          any("nc -l -p 8770 -e" in ln for ln in BB_NC_LOG.read_text().splitlines()), 3.0), \
            "music-loop.sh did not invoke busybox nc listener on HERMES_MUSIC_CTRL_PORT"
    finally:
        for p in procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                p.wait(timeout=5)
            except Exception:
                pass
    print("H. music-loop.sh port validation and singleton supervisor OK")

    # Innocent processes survived the entire test suite.
    assert all(d.poll() is None for d in (d_arecord, d_ctrlloop, d_chime, d_ttswav, d_micnc)), \
        "an innocent dummy process was killed during tests!"
    print("ALL MUSIC SCRIPT SANDBOX TESTS PASSED")
finally:
    # Clean up every spawned process group and dummy process (never leave sleeps behind).
    for pgid in list(known_pgids):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    # Also scan stream-spawns.log one final time for any late spawns.
    for ln in spawn_lines():
        parts = ln.split()
        if len(parts) == 2 and parts[1].isdigit():
            try:
                os.killpg(int(parts[1]), signal.SIGKILL)
            except OSError:
                pass
    for d in dummies:
        if d.poll() is None:
            try:
                d.kill()
            except OSError:
                pass
    for d in dummies:
        try:
            d.wait(timeout=5)
        except Exception:
            pass
PY
