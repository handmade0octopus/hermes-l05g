"""CPU TFLite wake-word backend via pyopen-wakeword (e.g. bundled hey_hermes.tflite).

Implements the same KWS interface used by RealtimeWhisperWake (`feed`, `reset`,
optional `flush`, `last_score`/`last_prob`). Uses pyopen-wakeword's bundled shared
melspectrogram and embedding models — no runtime model download.

Default model `hey_hermes.tflite` is Nous Research's English "Hey Hermes" model
(from NousResearch/hermes-agent, MIT; trained with the openWakeWord pipeline).
It is not trained by this project. Polish "hermes" detection uses the project's
own WhisperWinKws model by default; this backend suits English "hey hermes" or
custom openWakeWord-compatible `.tflite` models on CPU without a GPU.
"""

from __future__ import annotations

from pathlib import Path
import threading

import numpy as np

SAMPLE_RATE = 16000
# 80 ms feature step (1280 samples at 16 kHz) — pyopen-wakeword consumes frames incrementally.
DEFAULT_FRAME_SAMPLES = 1280


class PyOpenWakeKws:
    def __init__(
        self,
        model_path: str | Path | None = None,
        threshold: float = 0.6,
        confirmation_frames: int = 3,
        label: str = "hermes",
        frame_samples: int = DEFAULT_FRAME_SAMPLES,
        features=None,
        model=None,
    ):
        if confirmation_frames < 1:
            raise ValueError("confirmation_frames must be >= 1")
        if not (0.0 <= float(threshold) <= 1.0):
            raise ValueError("threshold for pyopen-wakeword is a probability in [0, 1]")
        self.threshold = float(threshold)
        self.confirmation_frames = int(confirmation_frames)
        self.label = label
        self.frame_samples = int(frame_samples)
        self.frame_bytes = self.frame_samples * 2
        self.lock = threading.Lock()
        self._pending = bytearray()
        self._streak = 0
        self.last_prob = 0.0
        self._last_frame_had_window = False

        if features is None or model is None:
            from pyopen_wakeword import OpenWakeWord, OpenWakeWordFeatures
            if features is None:
                features = OpenWakeWordFeatures.from_builtin()
            if model is None:
                if not model_path:
                    raise ValueError("model_path is required for pyopen_wakeword backend")
                model = OpenWakeWord.from_model(str(model_path))
        self._features = features
        self._model = model

    @property
    def healthy(self) -> bool:
        return True

    @property
    def last_score(self) -> float:
        return self.last_prob

    def _process_frame(self, frame_bytes: bytes) -> bool:
        over = False
        max_score = None
        for emb in self._features.process_streaming(frame_bytes):
            for score in self._model.process_streaming(emb):
                s = float(score)
                max_score = s if max_score is None else max(max_score, s)
                if s >= self.threshold:
                    over = True
        if max_score is not None:
            self.last_prob = max_score
        return over

    def feed(self, pcm: bytes) -> list[str]:
        if not pcm:
            return []
        hits: list[str] = []
        with self.lock:
            # Keep whole sample stream byte-exact even if a caller passes odd byte lengths.
            self._pending.extend(pcm)
            # Only consume whole 16-bit samples; keep any trailing odd byte for next call.
            usable = len(self._pending) - (len(self._pending) % 2)
            while usable >= self.frame_bytes:
                frame = bytes(self._pending[: self.frame_bytes])
                usable -= self.frame_bytes
                del self._pending[: self.frame_bytes]
                over = self._process_frame(frame)
                if over:
                    self._streak += 1
                    if self._streak >= self.confirmation_frames:
                        self._streak = 0
                        hits.append(self.label)
                else:
                    self._streak = 0
        return hits

    def reset(self) -> None:
        # Soft reset: keep rolling audio/feature history, clear only trigger streak.
        with self.lock:
            self._streak = 0

    def flush(self) -> None:
        # Hard reset on session/playback transitions: clear feature & prediction
        # rolling buffers so pre-chime audio cannot re-fire after resume.
        with self.lock:
            self._streak = 0
            self._pending.clear()
            for obj in (self._features, self._model):
                reset = getattr(obj, "reset", None)
                if callable(reset):
                    try:
                        reset()
                    except Exception:
                        pass

    def close(self) -> None:
        self.flush()
        for obj in (self._features, self._model):
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def feed_samples(self, samples: np.ndarray) -> list[str]:
        return self.feed(np.asarray(samples, dtype="<i2").tobytes())
