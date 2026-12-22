import unittest

import numpy as np
from clock_fit import (
    ClockMap,
    drift_ppm,
    filter_by_rtt,
    resolve_clock_times,
    smooth_offsets,
)


class ClockFitTests(unittest.TestCase):
    def test_theil_sen_recovers_drift_with_noisy_short_steps_and_endpoint_outliers(self):
        rng = np.random.default_rng(7)
        times = np.arange(0, 3600, 10.0)
        true_drift = 35e-6  # 35 ppm
        true_offsets = 120.0 + true_drift * times
        noisy = true_offsets + rng.normal(0, 0.002, len(times))
        # Inject big spikes right at the start and end (worst case for OLS polyfit).
        noisy[0] += 0.06
        noisy[-1] -= 0.08
        noisy[100] += 0.05
        self.assertAlmostEqual(drift_ppm(times, noisy), 35.0, delta=2.0)
        smoothed = smooth_offsets(times, noisy)
        # Interior points should track true offset closely despite spikes and noise.
        self.assertLess(np.median(np.abs(smoothed - true_offsets)), 0.0015)

    def test_rtt_filtering_rejects_asymmetric_wifi_spikes(self):
        times = np.arange(0, 200, 10.0)
        true_drift = 25e-6
        true_offsets = 50.0 + true_drift * times
        offsets = true_offsets.copy()
        rtts = np.full(len(times), 0.003)
        # Three consecutive congested Wi-Fi probes with +35 ms asymmetric error
        # (would fool a plain 5-point median if RTT were ignored).
        offsets[8:11] += 0.035
        rtts[8:11] = 0.085
        keep, dropped = filter_by_rtt(times, offsets, rtts)
        self.assertEqual(dropped, 3)
        self.assertFalse(np.any(keep[8:11]))
        cmap = ClockMap.from_measurements(times + offsets, offsets, axis="target", round_trips=rtts)
        self.assertEqual(cmap.rtt_filtered, 3)
        err = np.abs(cmap(times) - (times + true_offsets))
        self.assertLess(err.max(), 0.001)

    def test_linear_extrapolation_tracks_drift_outside_measured_span(self):
        # Measured for 30 minutes, then 20-minute Wi-Fi outage at 40 ppm (48 ms drift).
        source = np.arange(0, 1800, 30.0)
        true_drift = 40e-6
        offsets = 1000.0 + true_drift * source
        cmap = ClockMap.from_measurements(source, offsets, axis="source")
        future = np.array([1800.0 + 1200.0])  # 20 minutes after last check
        expected = future + (1000.0 + true_drift * future)
        self.assertLess(abs(float(cmap(future)[0] - expected[0])), 0.0005)

    def test_resolve_clock_times_handles_standard_sender_and_legacy_local(self):
        sender_stamps = np.array([10.0, 20.0, 30.0])
        offsets = np.array([5000.0, 5000.001, 5000.002])
        # Standard XDF: collection_time is already on sender clock.
        np.testing.assert_allclose(resolve_clock_times(sender_stamps, offsets, sender_stamps), sender_stamps)
        # Legacy recorder: collection_time was on PC clock (sender + offset).
        legacy = sender_stamps + offsets
        np.testing.assert_allclose(resolve_clock_times(legacy, offsets, sender_stamps), sender_stamps)


if __name__ == "__main__":
    unittest.main()
