import contextlib
import io
import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.analyze_session import main
from tools.diagnostics import _percentile, analyze_session, compute_overview
from tools.session_io import Session


def make_session(
    timestamps_ms: list[int],
    metrics: dict[str, list[float]],
) -> Session:
    return Session(
        session_id="test-overview",
        session_dir=Path("test-overview"),
        samples_path=Path("test-overview/samples.csv"),
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata=None,
        events=[],
    )


class PercentileTests(unittest.TestCase):
    def test_r7_linear_interpolation(self):
        values = [10.0, 20.0, 30.0, 40.0]

        self.assertAlmostEqual(_percentile(values, 0.0), 10.0)
        self.assertAlmostEqual(_percentile(values, 5.0), 11.5)
        self.assertAlmostEqual(_percentile(values, 50.0), 25.0)
        self.assertAlmostEqual(_percentile(values, 95.0), 38.5)
        self.assertAlmostEqual(_percentile(values, 100.0), 40.0)

    def test_single_value_percentile(self):
        self.assertEqual(_percentile([42.0], 50.0), 42.0)

    def test_compute_overview_exact_quantiles_for_twenty_samples(self):
        values = [float(i) for i in range(1, 21)]
        session = make_session(
            list(range(0, 20_000, 1000)),
            {"ram_used_mb": list(reversed(values))},
        )

        overview = compute_overview(session)
        ram = overview["metrics"]["ram_used_mb"]

        self.assertEqual(ram["valid_samples"], 20)
        self.assertAlmostEqual(ram["p5"], 1.95)
        self.assertAlmostEqual(ram["p50"], 10.5)
        self.assertAlmostEqual(ram["p95"], 19.05)
        self.assertEqual(ram["max"], 20.0)


class ComputeOverviewTests(unittest.TestCase):
    def test_tail_percentiles_require_at_least_twenty_valid_samples(self):
        values_19 = [float(i) for i in range(1, 20)]
        values_20 = [float(i) for i in range(1, 21)]

        s19 = make_session(list(range(19)), {"ram_used_mb": values_19})
        s20 = make_session(list(range(20)), {"ram_used_mb": values_20})

        m19 = compute_overview(s19)["metrics"]["ram_used_mb"]
        m20 = compute_overview(s20)["metrics"]["ram_used_mb"]

        self.assertEqual(m19["valid_samples"], 19)
        self.assertIsNone(m19["p5"])
        self.assertEqual(m19["p50"], 10.0)
        self.assertIsNone(m19["p95"])
        self.assertEqual(m19["max"], 19.0)

        self.assertEqual(m20["valid_samples"], 20)
        self.assertIsNotNone(m20["p5"])
        self.assertIsNotNone(m20["p95"])

    def test_ignores_nan_values_and_omits_all_nan_columns(self):
        session = make_session(
            [0, 1000, 2000, 3000, 4000],
            {
                "gpu_usage_percent": [math.nan, 80.0, 90.0, math.nan, 95.0],
                "cpu_temp_celsius": [math.nan] * 5,
                "ram_used_mb": [1000.0, 2000.0, math.nan, 3000.0, 4000.0],
            },
        )

        overview = compute_overview(session)
        metrics = overview["metrics"]

        self.assertEqual(list(metrics.keys()), ["gpu_usage_percent", "ram_used_mb"])
        self.assertEqual(metrics["gpu_usage_percent"]["valid_samples"], 3)
        self.assertAlmostEqual(metrics["gpu_usage_percent"]["p50"], 90.0)
        self.assertAlmostEqual(metrics["gpu_usage_percent"]["max"], 95.0)
        self.assertAlmostEqual(metrics["gpu_usage_percent"]["pct_above"]["80"], 100.0)
        self.assertAlmostEqual(metrics["gpu_usage_percent"]["pct_above"]["90"], 200.0 / 3.0)
        self.assertAlmostEqual(metrics["gpu_usage_percent"]["pct_above"]["95"], 100.0 / 3.0)

    def test_pct_above_only_computed_for_configured_metrics(self):
        session = make_session(
            [0, 1000, 2000, 3000],
            {
                "gpu_usage_percent": [79.9, 80.0, 90.0, 95.0],
                "vram_used_percent": [70.0, 80.0, 89.9, 90.0],
                "cpu_temp_celsius": [75.0, 80.0, 85.0, 90.0],
                "gpu_temp_celsius": [70.0, 75.0, 82.9, 83.0],
                "ram_used_mb": [4000.0, 5000.0, 6000.0, 7000.0],
                "process_rss_mb": [100.0, 110.0, 120.0, 130.0],
            },
        )

        metrics = compute_overview(session)["metrics"]

        self.assertEqual(
            metrics["gpu_usage_percent"]["pct_above"],
            {"80": 75.0, "90": 50.0, "95": 25.0},
        )
        self.assertEqual(
            metrics["vram_used_percent"]["pct_above"],
            {"80": 75.0, "90": 25.0},
        )
        self.assertEqual(
            metrics["cpu_temp_celsius"]["pct_above"],
            {"80": 75.0, "90": 25.0},
        )
        self.assertEqual(
            metrics["gpu_temp_celsius"]["pct_above"],
            {"75": 75.0, "83": 25.0},
        )
        self.assertNotIn("pct_above", metrics["ram_used_mb"])
        self.assertNotIn("pct_above", metrics["process_rss_mb"])

    def test_empty_single_sample_and_short_session_boundary(self):
        empty = compute_overview(make_session([], {}))
        single = compute_overview(make_session([5000], {"ram_used_mb": [100.0]}))
        just_under = compute_overview(make_session([1000, 300_999], {"ram_used_mb": [100.0, 200.0]}))
        exact_five_min = compute_overview(make_session([1000, 301_000], {"ram_used_mb": [100.0, 200.0]}))

        self.assertEqual(
            empty,
            {"duration_ms": 0, "sample_count": 0, "is_short": True, "metrics": {}, "frames": None},
        )
        self.assertEqual(single["duration_ms"], 0)
        self.assertEqual(single["sample_count"], 1)
        self.assertTrue(single["is_short"])

        self.assertEqual(just_under["duration_ms"], 299_999)
        self.assertTrue(just_under["is_short"])
        self.assertEqual(exact_five_min["duration_ms"], 300_000)
        self.assertFalse(exact_five_min["is_short"])

    def test_rejects_decreasing_timestamps(self):
        with self.assertRaises(ValueError):
            compute_overview(make_session([1000, 500], {"ram_used_mb": [100.0, 100.0]}))


class OverviewIntegrationTests(unittest.TestCase):
    def test_analyze_session_and_cli_include_overview_without_nan_json(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_overview"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent,gpu_usage_percent\n"
                "0,,85.0\n"
                "1000,20.0,95.0\n"
                "2000,40.0,\n",
                encoding="utf-8",
            )

            with patch("sys.argv", ["analyze_session", str(session_dir)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            raw_json = (session_dir / "analysis.json").read_text(encoding="utf-8")
            report = json.loads(raw_json)
            markdown = (session_dir / "analysis.md").read_text(encoding="utf-8")

        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["overview"]["duration_ms"], 2000)
        self.assertEqual(report["overview"]["sample_count"], 3)
        self.assertTrue(report["overview"]["is_short"])
        self.assertIsNone(report["overview"]["metrics"]["cpu_usage_percent"]["p5"])
        self.assertEqual(report["overview"]["metrics"]["gpu_usage_percent"]["pct_above"]["80"], 100.0)
        self.assertEqual(report["overview"]["metrics"]["gpu_usage_percent"]["pct_above"]["95"], 50.0)

        # Confirm strict JSON serialization (no NaN) and Markdown overview rendering
        json.dumps(analyze_session(make_session([0, 1000], {"ram_used_mb": [math.nan, 10.0]})), allow_nan=False)
        self.assertIn("## Overview", markdown)
        self.assertIn("short session (< 5 min)", markdown)
        self.assertIn("| `gpu_usage_percent` | N/D | 90.00 | N/D | 95.00 | 2 |", markdown)
        self.assertIn("`>=80`: 100.0%", markdown)


if __name__ == "__main__":
    unittest.main()
