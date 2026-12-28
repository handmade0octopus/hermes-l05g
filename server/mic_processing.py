"""Stateful 10 ms WebRTC microphone preprocessing for the live PCM receiver.

Optional diagnostic feature (HERMES_MIC_PROCESSING=1). Off by default in
production: on some clear recordings high-pass + noise suppression + AGC
attenuated speech. pywebrtc-audio is imported lazily on first construction.
"""

from __future__ import annotations

import numpy as np


class WebRTCMicProcessor:
    def __init__(self, sample_rate=16000, ns_level=1, agc_max_gain_db=24):
        from pywebrtc_audio import AudioProcessor

        self.sample_rate = sample_rate
        self.frame_size = sample_rate // 100
        self.pending = np.empty(0, dtype="<i2")
        self.processor = AudioProcessor(
            sample_rate=sample_rate,
            noise_suppression=True,
            high_pass_filter=True,
            auto_gain_control=True,
            ns_level=ns_level,
            agc_max_gain_db=agc_max_gain_db,
        )

    def process(self, mono: np.ndarray) -> np.ndarray:
        if not len(mono):
            return np.empty(0, dtype="<i2")
        combined = np.concatenate((self.pending, mono.astype("<i2", copy=False)))
        usable = len(combined) - (len(combined) % self.frame_size)
        self.pending = combined[usable:].copy()
        if not usable:
            return np.empty(0, dtype="<i2")
        return self.processor.process(combined[:usable]).astype("<i2", copy=False)

    def reset(self):
        self.pending = np.empty(0, dtype="<i2")
        self.processor.reset()
