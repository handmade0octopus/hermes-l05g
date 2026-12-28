"""Streaming Whisper large-v3-turbo sliding-window encoder KWS detector.

Interface compatible with RealtimeWhisperWake's `raven` (KWS) parameter:
    feed(pcm_bytes: bytes) -> list[str]   # returns [label] on triggered events
    reset() -> None                        # resets cooldown lockout only; audio history kept
    flush() -> None                        # hard reset on session/playback transitions

Numerical parity with offline `kws/whisper_win_kws.py` feature extraction:
  - 80 ms ticks (1280 samples @ 16 kHz), step = 3 ticks (0.24 s);
  - for B-row k, tick j = 3*k, 2.0 s window = samples [(j-21)*1280, (j+4)*1280)
    with zero-padding outside [0, total_received);
  - log-mel via faster_whisper FeatureExtractor with padding=0 -> (128, 200) ->
    encoder -> (100, 1280); B_k = mean(out[84:88], axis=0);
  - B rows are encoded in groups of `encode_bs` (default 8, aligned at multiples of 8)
    matching offline `bs=8` encoding: CTranslate2 int8 kernels depend on batch size
    (B=1 differs slightly from B=8; aligned B=8 groups are bit-identical to offline);
  - probe row r uses concatenated B_{r+off} for off in `offs` with index clipped
    to >= 0 (upper bound is guaranteed by computing B_{r+max_off} before scoring r).
  - trigger when score (raw logit) >= threshold with cooldown_frames (9 rows = 2.16 s).

Modes:
  async_feed=False: synchronous processing inside feed() (exact offline parity).
  async_feed=True:  feed() only enqueues PCM and drains ready hits (<1 ms in the socket
                    reader thread); a background worker runs mel+encoder+ONNX.

Health: consecutive worker errors (e.g. CUDA OOM during encode) are counted and
exposed via `healthy` and `last_error`. After `max_consecutive_errors` consecutive
failures the worker stops and `healthy` becomes False so the HTTP `/healthz`
endpoint can report 503 degraded instead of silently running without a wake word.
"""

from __future__ import annotations

from pathlib import Path
import queue
import threading

import numpy as np

SR = 16000
SAMPLES_PER_TICK = 1280
STEP_TICKS = 3
WIN_SAMPLES = 25 * SAMPLES_PER_TICK  # 32000 samples = 2.0 s at 16 kHz
FEAT_F0, FEAT_F1 = 84, 88
# Default matches the released model hermes_win_linear_dyn.onnx ("mid7").
OFFS = (-4, -3, -2, -1, 0, 1, 2)
COOLDOWN_FRAMES = 9


class WhisperWinKwsWake:
    def __init__(
        self,
        onnx_path: str | Path,
        threshold: float,
        whisper_model_path: str,
        device: str = "cuda",
        compute_type: str = "int8",
        cpu_threads: int = 2,
        cooldown_frames: int = COOLDOWN_FRAMES,
        enable_encode: bool = True,
        offs: tuple[int, ...] = OFFS,
        async_feed: bool = False,
        on_event=None,
        encode_bs: int = 8,
        label: str = "hermes",
        session=None,
        max_consecutive_errors: int = 5,
    ):
        self.offs = tuple(int(o) for o in offs)
        self.max_off = max(self.offs)
        self.min_off = min(self.offs)
        self.threshold = float(threshold)
        self.cooldown_frames = int(cooldown_frames)
        self.lock = threading.Lock()
        self.device = device
        self.async_feed = bool(async_feed)
        self.encode_bs = int(encode_bs)
        if self.encode_bs < 1:
            raise ValueError("encode_bs must be >= 1 (8 is required for threshold parity)")
        self.label = label
        self.on_event = on_event  # optional callback(list[str]) fired on non-empty detections
        self.max_consecutive_errors = int(max_consecutive_errors)
        self.last_error: str | None = None
        self.consecutive_errors = 0

        if session is not None:
            self.sess = session
        else:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            self.sess = ort.InferenceSession(
                str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"]
            )
        try:
            self.input_name = self.sess.get_inputs()[0].name
        except AttributeError:
            self.input_name = "features"

        self._model = None
        self._fe = None
        self._ct2_storage = None
        if enable_encode:
            from faster_whisper import WhisperModel
            from faster_whisper.transcribe import get_ctranslate2_storage

            self._ct2_storage = get_ctranslate2_storage
            # Dedicated CT2 model instance so KWS encode never blocks on / corrupts ASR transcribe calls.
            self._model = WhisperModel(
                str(whisper_model_path), device=device, compute_type=compute_type, cpu_threads=cpu_threads
            )
            self._fe = self._model.feature_extractor

        # 16 s ring: a group of encode_bs=8 windows is encoded only once its newest
        # window is in _received (~3.68 s after the group's OLDEST window start).
        # A 4 s ring could overwrite that oldest start before the group was encoded.
        self._ring_cap = WIN_SAMPLES * 8
        self._ring = np.zeros(self._ring_cap, dtype=np.float32)
        self._partial_byte = b""
        self._received = 0
        self._b_hist: list[np.ndarray] = []
        self._b_start = 0
        self._next_b = 0
        self._next_r = 0
        self._last_event_row = -10**9
        self.last_prob = 0.0

        self._q: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._hits_lock = threading.Lock()
        self._ready_hits: list[str] = []
        self._stop_worker = threading.Event()
        self._worker = None
        if self.async_feed:
            self._worker = threading.Thread(target=self._worker_loop, daemon=True, name="whisper-win-kws")
            self._worker.start()

    @property
    def healthy(self) -> bool:
        # Healthy when not permanently stopped due to repeated failures; also False
        # if consecutive errors crossed the threshold (checked by health endpoint).
        return self.consecutive_errors < self.max_consecutive_errors

    @property
    def last_score(self) -> float:
        return self.last_prob

    def _slice_samples(self, start: int, end: int) -> np.ndarray:
        out = np.zeros(end - start, dtype=np.float32)
        a0 = max(0, start)
        a1 = min(self._received, end)
        if a1 > a0:
            idx = np.arange(a0, a1) % self._ring_cap
            out[a0 - start:a1 - start] = self._ring[idx]
        return out

    def _compute_b_group(self, k0: int, n: int) -> list[np.ndarray]:
        mels = []
        for k in range(k0, k0 + n):
            tick_j = STEP_TICKS * k
            w0 = (tick_j - 21) * SAMPLES_PER_TICK
            seg = self._slice_samples(w0, w0 + WIN_SAMPLES)
            mels.append(self._fe(seg, padding=0))
        mel_batch = np.stack(mels, axis=0).astype(np.float32)
        sv = self._ct2_storage(mel_batch)
        enc = np.asarray(self._model.model.encode(sv, to_cpu=True))
        return [enc[i, FEAT_F0:FEAT_F1].mean(axis=0).astype(np.float32) for i in range(n)]

    def _get_b(self, idx: int) -> np.ndarray:
        j = max(0, idx)
        return self._b_hist[j - self._b_start]

    def _process_pcm(self, pcm: bytes) -> list[str]:
        with self.lock:
            return self._process_pcm_locked(pcm)

    def _process_pcm_locked(self, pcm: bytes) -> list[str]:
        if self._partial_byte:
            pcm = self._partial_byte + pcm
            self._partial_byte = b""
        if len(pcm) % 2:
            self._partial_byte = pcm[-1:]
            pcm = pcm[:-1]
        if len(pcm) < 2:
            return []
        x = np.frombuffer(pcm, dtype="<i2")
        xf = x.astype(np.float32) / 32768.0
        n = len(xf)
        if n:
            pos0 = self._received % self._ring_cap
            first = min(n, self._ring_cap - pos0)
            self._ring[pos0:pos0 + first] = xf[:first]
            if n - first > 0:
                if n >= self._ring_cap:
                    self._ring[:] = xf[-self._ring_cap:]
                else:
                    self._ring[: n - first] = xf[first:]
            self._received += n

        hits: list[str] = []
        while True:
            # Encode full aligned groups of encode_bs rows (same batch shape as offline features).
            while self._next_b % self.encode_bs == 0 and self._received >= (
                STEP_TICKS * (self._next_b + self.encode_bs - 1) + 4
            ) * SAMPLES_PER_TICK:
                k0 = self._next_b
                self._b_hist.extend(self._compute_b_group(k0, self.encode_bs))
                self._next_b += self.encode_bs
            if self._next_r + self.max_off >= self._next_b:
                break
            r = self._next_r
            self._next_r += 1
            min_needed = max(0, r + self.min_off)
            drop = min_needed - self._b_start
            if drop > 0:
                del self._b_hist[:drop]
                self._b_start += drop
            vec = np.concatenate([self._get_b(r + off) for off in self.offs], axis=0)[None, :].astype(np.float32)
            prob = float(np.asarray(self.sess.run(None, {self.input_name: vec})[0]).reshape(-1)[0])
            self.last_prob = prob
            if prob >= self.threshold and (r - self._last_event_row) >= self.cooldown_frames:
                self._last_event_row = r
                hits.append(self.label)
        return hits

    def _worker_loop(self) -> None:
        while not self._stop_worker.is_set():
            try:
                pcm = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                new_hits = self._process_pcm(pcm)
                self.consecutive_errors = 0
                if new_hits:
                    with self._hits_lock:
                        self._ready_hits.extend(new_hits)
                    if self.on_event is not None:
                        try:
                            self.on_event(new_hits)
                        except Exception:
                            pass
            except Exception as exc:
                self.consecutive_errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                if self.consecutive_errors == 1 or self.consecutive_errors % 50 == 0:
                    print(
                        f"WhisperWinKws worker error (#{self.consecutive_errors}): {self.last_error}",
                        flush=True,
                    )
                if self.consecutive_errors >= self.max_consecutive_errors:
                    print(
                        f"WhisperWinKws stopping worker after {self.consecutive_errors} consecutive "
                        f"errors; KWS is now UNHEALTHY and /healthz will report degraded. "
                        f"Last error: {self.last_error}",
                        flush=True,
                    )
                    with self._hits_lock:
                        self._ready_hits.clear()
                    return

    def feed(self, pcm: bytes) -> list[str]:
        # Normalize chunk sizes so TCP read sizes never change when groups are encoded.
        max_bytes = 8192  # 4096 samples = 0.256 s at 16 kHz S16
        if self.async_feed:
            pos = 0
            while pos < len(pcm):
                piece = pcm[pos:pos + max_bytes]
                pos += len(piece)
                try:
                    self._q.put_nowait(piece)
                except queue.Full:
                    # Drop oldest queued piece to stay real-time.
                    try:
                        self._q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._q.put_nowait(piece)
                    except queue.Full:
                        pass
            with self._hits_lock:
                out = self._ready_hits[:]
                self._ready_hits.clear()
            return out
        if not self.healthy:
            return []
        hits: list[str] = []
        for pos in range(0, len(pcm), max_bytes):
            hits.extend(self._process_pcm(pcm[pos:pos + max_bytes]))
        return hits

    def reset(self) -> None:
        with self.lock:
            # Preserve continuous audio & encoder history; only clear cooldown lockout.
            self._last_event_row = -10**9

    def flush(self) -> None:
        """Hard reset on session/playback state transitions.

        Drops queued PCM, ready hits and audio history so a wake word from before
        a chime/playback cannot re-trigger after it and pre-playback audio is never
        stitched together with post-playback audio.
        """
        with self.lock:
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            with self._hits_lock:
                self._ready_hits.clear()
            self._ring[:] = 0
            self._partial_byte = b""
            self._received = 0
            self._b_hist.clear()
            self._b_start = 0
            self._next_b = 0
            self._next_r = 0
            self._last_event_row = -10**9
            self.last_prob = 0.0

    def close(self) -> None:
        self._stop_worker.set()
        if self._worker is not None:
            self._worker.join(timeout=2.0)
