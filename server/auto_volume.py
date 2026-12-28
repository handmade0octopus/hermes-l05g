"""Rolling background-noise estimator for bounded L05G automatic volume.

Only raw channel-0 PCM is accepted. The caller must mark foreground voice,
processing and playback as non-background so they never affect the estimate.

Notes on the L05G capture path:
- The mic runs with pdm gain=8 and Audio In Source=VAD (required by KWS).
  Digital near-zero frames (RMS < 5) carry no acoustic background information
  and are ignored when computing the noise floor rather than dragging the
  target to minimum.
- When a PDM microphone line is unpowered/disconnected, its data bit sits at a
  constant 1 (SoC pull-up). The PDM filter's high-pass step response produces
  a decaying DC burst right after capture (re)start (several seconds of large
  positive mean, RMS falling from ~18000 to ~1), then pure digital silence.
  Two guards keep that burst from slamming AUTO to 80 after every reconnect:
  1) a short settle window after creation/reset_window() drops input samples,
  2) frames with a large DC offset relative to RMS (abs(mean) > 0.45 * RMS)
     are excluded as non-acoustic DC/decay frames.
  In addition, reset_window() keeps last_target so reconnect hysteresis still
  applies once real acoustic signal returns.
- Targets are multiples of 10 (snapped inside the estimator), computed on a
  dBFS scale so quiet-room noise (~-50 dBFS) and loud ambient sound/music
  (~-35..-27 dBFS) span the full configured 35..80 range without taking a
  minute to climb.
"""

from collections import deque
import math

import numpy as np


class AutoVolumeEstimator:
    def __init__(
        self,
        sample_rate=16000,
        window_seconds=8.0,
        frame_seconds=0.2,
        update_interval=2.5,
        minimum_background_seconds=1.5,
        minimum_volume=35,
        maximum_volume=80,
        floor_db=-52.0,
        ceil_db=-25.0,
        minimum_settle_seconds=4.0,
    ):
        self.sample_rate = sample_rate
        self.window_seconds = window_seconds
        self.frame_samples = int(sample_rate * frame_seconds)
        self.frame_seconds = frame_seconds
        self.update_interval = update_interval
        self.minimum_frames = int(minimum_background_seconds / frame_seconds)
        self.minimum_settle_seconds = float(minimum_settle_seconds)
        # All hardware volume levels must be multiples of 10 (35 -> 40).
        self.minimum_volume = int(math.floor(minimum_volume / 10.0 + 0.5)) * 10
        self.maximum_volume = int(math.floor(maximum_volume / 10.0 + 0.5)) * 10
        self.floor_db = float(floor_db)
        self.ceil_db = float(ceil_db)
        self.frames = deque()  # (timestamp, dbfs) for acoustic noise frames
        self.gate_ts = deque()  # timestamps of digital near-zero (RMS < 5) frames
        self.dc_ts = deque()  # timestamps of DC-offset / decay frames
        self.pending = np.empty(0, dtype=np.int16)
        self.settle_start = 0.0
        self.last_update = 0.0
        self.last_target = None
        self.last_noise_rms = None
        self.last_db = None
        self.gate_fraction = 0.0
        self.dc_fraction = 0.0
        self.flatline_suspected = False

    def reset_window(self, now=None):
        """Drop stale window samples on stream (re)connect, keep last_target."""
        if now is None:
            import time
            now = time.monotonic()
        self.frames.clear()
        self.gate_ts.clear()
        self.dc_ts.clear()
        self.pending = np.empty(0, dtype=np.int16)
        self.settle_start = now
        self.last_update = 0.0
        self.gate_fraction = 0.0
        self.dc_fraction = 0.0
        self.flatline_suspected = False

    def _raw_target_for_db(self, db):
        span = max(1e-6, self.ceil_db - self.floor_db)
        fraction = min(max((db - self.floor_db) / span, 0.0), 1.0)
        return self.minimum_volume + fraction * (self.maximum_volume - self.minimum_volume)

    def target_for_noise_db(self, db):
        raw = self._raw_target_for_db(db)
        step = int(math.floor(raw / 10.0 + 0.5)) * 10
        return int(min(self.maximum_volume, max(self.minimum_volume, step)))

    def target_for_noise(self, noise_rms):
        rms = max(1.0, float(noise_rms))
        return self.target_for_noise_db(20.0 * math.log10(rms / 32768.0))

    def _prune(self, now):
        oldest = now - self.window_seconds
        while self.frames and self.frames[0][0] < oldest:
            self.frames.popleft()
        while self.gate_ts and self.gate_ts[0] < oldest:
            self.gate_ts.popleft()
        while self.dc_ts and self.dc_ts[0] < oldest:
            self.dc_ts.popleft()

    def observe(self, samples, now=None, background=True):
        """Return a new multiple-of-10 target when it changes, otherwise None."""
        if now is None:
            import time
            now = time.monotonic()
        if self.minimum_settle_seconds > 0 and now - self.settle_start < self.minimum_settle_seconds:
            self.pending = np.empty(0, dtype=np.int16)
            return None
        self._prune(now)
        if not background:
            self.pending = np.empty(0, dtype=np.int16)
            return None

        raw = np.asarray(samples, dtype=np.int16).reshape(-1)
        if len(raw):
            self.pending = np.concatenate((self.pending, raw))
        count = len(self.pending) // self.frame_samples
        if count:
            complete = self.pending[:count * self.frame_samples]
            self.pending = self.pending[count * self.frame_samples:].copy()
            framed = complete.reshape(count, self.frame_samples).astype(np.float64)
            levels = np.sqrt(np.mean(framed * framed, axis=1))
            means = np.abs(np.mean(framed, axis=1))
            for index in range(count):
                timestamp = now - (count - index - 1) * self.frame_seconds
                if timestamp < now - self.window_seconds:
                    continue
                if levels[index] < 5.0:  # digital near-zero, not room acoustics
                    self.gate_ts.append(timestamp)
                elif means[index] > 0.45 * levels[index]:  # DC bias / filter step decay
                    self.dc_ts.append(timestamp)
                else:
                    self.frames.append((timestamp, 20.0 * math.log10(levels[index] / 32768.0)))
        self._prune(now)

        total_in_window = len(self.frames) + len(self.gate_ts) + len(self.dc_ts)
        self.gate_fraction = len(self.gate_ts) / total_in_window if total_in_window else 0.0
        self.dc_fraction = len(self.dc_ts) / total_in_window if total_in_window else 0.0
        self.flatline_suspected = (
            total_in_window >= int(3.0 / self.frame_seconds) and len(self.frames) == 0
        )

        if len(self.frames) < self.minimum_frames:
            return None
        # If the window has no acoustic body (all zero or DC-dominated), hold
        # the current level rather than chasing filter bursts.
        if total_in_window >= 15 and (self.gate_fraction + self.dc_fraction) > 0.85:
            return None
        if now - self.last_update < self.update_interval:
            return None
        self.last_update = now

        # 40th percentile of non-gate frame levels: robust to brief clicks/speech
        # transients while still tracking sustained ambient sound within a window.
        ordered = sorted(db for _, db in self.frames)
        idx = min(len(ordered) - 1, max(0, int(math.floor(len(ordered) * 0.4))))
        self.last_db = float(ordered[idx])
        self.last_noise_rms = 32768.0 * (10.0 ** (self.last_db / 20.0))
        cur_raw = self._raw_target_for_db(self.last_db)
        desired_step = self.target_for_noise_db(self.last_db)

        if self.last_target is None:
            target = desired_step
        elif abs(cur_raw - self.last_target) <= 7.0:
            target = self.last_target  # hysteresis deadband prevents boundary flapping
        else:
            delta = max(-20, min(20, desired_step - self.last_target))
            # Snap back to a multiple of 10 (min/max are configured as multiples of 10).
            target = self.last_target + int(round(delta / 10.0)) * 10
            target = int(min(self.maximum_volume, max(self.minimum_volume, target)))

        if target == self.last_target:
            return None
        self.last_target = target
        return target
