import unittest

import numpy as np

from auto_volume import AutoVolumeEstimator


def tone_rms(rms, seconds=4.0):
    n = int(16000 * seconds)
    rng = np.random.default_rng(7)
    noise = rng.standard_normal(n)
    noise *= rms / np.sqrt(np.mean(noise * noise))
    return np.clip(noise, -32767, 32767).astype(np.int16)


class AutoVolumeEstimatorTest(unittest.TestCase):
    def test_quiet_room_maps_to_40_step_multiple_of_10(self):
        est = AutoVolumeEstimator()
        target = est.observe(tone_rms(100, 4.0), now=10.0)
        self.assertEqual(target, 40)
        self.assertEqual(target % 10, 0)

    def test_loud_background_reaches_high_volume_quickly_in_steps(self):
        est = AutoVolumeEstimator(minimum_volume=35)  # min snapped to 40
        self.assertEqual(est.observe(tone_rms(100, 4.0), now=10.0), 40)
        t = 13.0
        targets = []
        while t < 40:
            out = est.observe(tone_rms(1200, 1.0), now=t)
            t += 1.0
            if out is not None:
                targets.append(out)
        # Loud music/noise (~RMS 1200, -28.7 dBFS) reaches 70..80, via <=20 steps.
        self.assertGreaterEqual(est.last_target, 70)
        self.assertLessEqual(est.last_target, 80)
        for a, b in zip([40] + targets, targets):
            self.assertEqual(a % 10, 0)
            self.assertEqual(b % 10, 0)
            self.assertLessEqual(abs(b - a), 20)
        self.assertLess(len(targets), 5)  # settles within a handful of updates

    def test_digital_zero_gate_frames_do_not_drag_volume_to_minimum(self):
        est = AutoVolumeEstimator()
        # Mix of 50% loud noise and 50% exact zeros (VAD gate): target must stay high.
        frames = []
        for i in range(20):
            frames.append(tone_rms(800, 0.2) if i % 2 == 0 else np.zeros(3200, dtype=np.int16))
        target = est.observe(np.concatenate(frames), now=10.0)
        self.assertGreaterEqual(target, 50)
        self.assertEqual(target % 10, 0)

    def test_short_loud_spike_does_not_dominate(self):
        est = AutoVolumeEstimator()
        quiet = tone_rms(100, 0.2)
        # 6s of quiet plus one 0.4s loud clap burst at the end of the window
        seq = [quiet] * 30 + [tone_rms(6000, 0.2), tone_rms(6000, 0.2)]
        target = est.observe(np.concatenate(seq), now=10.0)
        self.assertEqual(target, 40)

    def test_foreground_is_not_recorded(self):
        est = AutoVolumeEstimator()
        self.assertIsNone(est.observe(tone_rms(5000, 4.0), now=10.0, background=False))
        self.assertEqual(len(est.frames), 0)
        self.assertEqual(len(est.gate_ts), 0)

    def test_old_frames_expire_after_window(self):
        est = AutoVolumeEstimator()
        self.assertIsNotNone(est.observe(tone_rms(1500, 4.0), now=10.0))
        self.assertIsNone(est.observe(np.empty(0, dtype=np.int16), now=25.0, background=False))
        self.assertEqual(len(est.frames), 0)
        self.assertEqual(len(est.gate_ts), 0)

    def test_hysteresis_prevents_boundary_flapping_and_no_repeats(self):
        est = AutoVolumeEstimator()
        s40 = tone_rms(100, 4.0)
        self.assertEqual(est.observe(s40, now=10.0), 40)
        # Slight variation near the same noise level emits nothing repeatedly
        self.assertIsNone(est.observe(s40, now=13.0))
        self.assertIsNone(est.observe(s40, now=16.0))

    def test_settle_window_drops_startup_transient(self):
        est = AutoVolumeEstimator()
        est.reset_window(now=100.0)
        self.assertIsNone(est.observe(tone_rms(18000, 4.0), now=101.0))
        self.assertEqual(len(est.frames), 0)
        self.assertEqual(len(est.gate_ts), 0)

    def test_dc_decay_frames_excluded_and_dead_line_emits_nothing(self):
        est = AutoVolumeEstimator()
        self.assertEqual(est.observe(tone_rms(100, 4.0), now=10.0), 40)
        # Simulate stream reconnect: filter high-pass response to stuck PDM bit.
        est.reset_window(now=20.0)
        t = 25.0  # past settle window, but still inside multi-second DC decay
        t_rel = 0.0
        emitted = []
        rng = np.random.default_rng(3)
        dc_fraction_during_decay = 0.0
        while t_rel < 40.0:
            if t_rel < 12.0:
                amp = 18000.0 * np.exp(-t_rel / 2.5)
                tt = np.arange(3200) / 16000.0
                frame = amp * np.exp(-tt / 2.5) + rng.normal(0, 3.0, 3200)
                block = np.clip(frame, -32768, 32767).astype(np.int16)
            else:
                block = np.zeros(3200, dtype=np.int16)
            out = est.observe(block, now=t + t_rel)
            if out is not None:
                emitted.append(out)
            if 6.0 < t_rel < 12.0:
                dc_fraction_during_decay = max(dc_fraction_during_decay, est.dc_fraction)
            t_rel += 0.2
        self.assertEqual(emitted, [])
        self.assertEqual(est.last_target, 40)
        self.assertTrue(est.flatline_suspected)
        self.assertGreater(dc_fraction_during_decay, 0.0)

    def test_reset_window_keeps_hysteresis_from_last_target(self):
        est = AutoVolumeEstimator()
        self.assertEqual(est.observe(tone_rms(100, 4.0), now=10.0), 40)
        est.reset_window(now=20.0)
        t = 25.0
        first_after_reconnect = None
        while t < 30:
            out = est.observe(tone_rms(3000, 1.0), now=t)
            if out is not None and first_after_reconnect is None:
                first_after_reconnect = out
            t += 1.0
        self.assertIsNotNone(first_after_reconnect)
        self.assertLessEqual(first_after_reconnect, 60)


if __name__ == "__main__":
    unittest.main()
