import math
import unittest

from tools.diagnostics import find_sustained_windows


class FindSustainedWindowsTests(unittest.TestCase):
    def test_merges_valid_gaps_before_filtering_minimum_duration(self):
        windows = find_sustained_windows(
            [0, 50, 100, 200],
            [1.0, 0.0, 1.0, 1.0],
            lambda value: value > 0,
            min_duration_ms=200,
            max_gap_ms=100,
        )

        self.assertEqual(windows, [(0, 3)])

    def test_nan_breaks_window_merging(self):
        windows = find_sustained_windows(
            [0, 100, 200, 300],
            [1.0, math.nan, 1.0, 1.0],
            lambda value: value > 0,
            min_duration_ms=200,
            max_gap_ms=500,
        )

        self.assertEqual(windows, [])

    def test_zero_max_gap_does_not_merge_repeated_timestamps(self):
        windows = find_sustained_windows(
            [1000, 1000, 1000],
            [99.0, 10.0, 99.0],
            lambda value: value >= 95,
            min_duration_ms=0,
            max_gap_ms=0,
        )

        self.assertEqual(windows, [(0, 0), (2, 2)])

    def test_closes_final_window_and_measures_timestamp_duration(self):
        windows = find_sustained_windows(
            [0, 1000, 2500],
            [1.0, 1.0, 1.0],
            lambda value: value > 0,
            min_duration_ms=2500,
        )

        self.assertEqual(windows, [(0, 2)])

    def test_rejects_mismatched_input_lengths(self):
        with self.assertRaises(ValueError):
            find_sustained_windows([0], [], bool, min_duration_ms=0)


if __name__ == "__main__":
    unittest.main()
