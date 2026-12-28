from __future__ import annotations

import fcntl
import os
from pathlib import Path
import socket
import struct
import sys

import pytest

SERVER_DIR = str(Path(__file__).resolve().parents[1])
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)


def _ensure_loopback_up() -> None:
    """Bring loopback up inside fresh `unshare -rn` namespaces where `lo` is DOWN."""
    SIOCGIFFLAGS = 0x8913
    SIOCSIFFLAGS = 0x8914
    IFF_UP = 0x1
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifr = struct.pack("16sH", b"lo", 0)
        res = fcntl.ioctl(s.fileno(), SIOCGIFFLAGS, ifr)
        flags = struct.unpack("H", res[16:18])[0]
        if not (flags & IFF_UP):
            ifr_up = struct.pack("16sH", b"lo", flags | IFF_UP)
            fcntl.ioctl(s.fileno(), SIOCSIFFLAGS, ifr_up)
    except OSError:
        pass
    finally:
        s.close()


_ensure_loopback_up()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Isolate env-driven settings, tokens and state dirs for every test."""
    for key in list(os.environ.keys()):
        if key.startswith(("HERMES_SPEAKER_", "HERMES_AUTO_VOLUME_", "HERMES_MIC_", "HERMES_MUSIC_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("API_SERVER_KEY", raising=False)
    monkeypatch.setenv("HERMES_SPEAKER_STATE_DIR", str(tmp_path / "state"))
    yield


@pytest.fixture(autouse=True)
def reset_bridge_module_state():
    """Prevent mutable bridge globals (epoch, queues, run refs) leaking between tests."""
    import speaker_audio_server as srv

    saved_epoch = srv.VOICE_EPOCH
    saved_exec = srv.CURRENT_EXEC["item"]
    saved_run = srv.ACTIVE_RUN_REF.get("run_id")
    saved_q = srv.COMMAND_QUEUE
    saved_language = srv.LANGUAGE
    saved_asr_language = srv.ASR_LANGUAGE
    saved_dedup = srv.DEDUP_SECONDS
    saved_max_words = srv.MAX_COMMAND_WORDS
    saved_gw_title = srv.GW_SESSION_TITLE
    saved_gw_url = srv.GATEWAY_URL
    saved_worker_threads = list(srv._WORKER_THREADS)
    yield
    # Stop any queue worker threads started during this test (fixture or ensure_worker_threads).
    current_workers = list(srv._WORKER_THREADS)
    for t, ev in current_workers:
        if (t, ev) not in saved_worker_threads:
            ev.set()
    for t, ev in current_workers:
        if (t, ev) not in saved_worker_threads and t.is_alive():
            t.join(timeout=2.0)
    with srv.TURN_LOCK:
        srv.VOICE_EPOCH = saved_epoch
        srv.CURRENT_EXEC["item"] = saved_exec
        srv.ACTIVE_RUN_REF["run_id"] = saved_run
    with srv.COMMAND_META_LOCK:
        srv.RECENT_ACCEPTED.clear()
        srv.COMMAND_QUEUE = saved_q
    srv.LANGUAGE = saved_language
    srv.ASR_LANGUAGE = saved_asr_language
    srv.DEDUP_SECONDS = saved_dedup
    srv.MAX_COMMAND_WORDS = saved_max_words
    srv.GW_SESSION_TITLE = saved_gw_title
    srv.GATEWAY_URL = saved_gw_url
    srv._WORKER_THREADS[:] = saved_worker_threads
