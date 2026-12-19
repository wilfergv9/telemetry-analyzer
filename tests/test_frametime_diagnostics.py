import contextlib
import io
import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.analyze_session import main
from tools.diagnostics import (
    analyze_session,
    compute_frames_summary,
    compute_overview,
    evaluate_r1,
    evaluate_r2,
    evaluate_r3a,
    evaluate_r3b,
    evaluate_r4,
)
from tools.session_io import FrameSeries, Session


def _make_session(
    timestamps_ms: list[int],
    metrics: dict[str, list[float]],
    frames: FrameSeries | None = None,
    metadata: dict | None = None,
) -> Session:
    return Session(
        session_id="test-frames",
        session_dir=Path("test-frames"),
        samples_path=Path("test-frames/samples.csv"),
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata=metadata,
        events=[],
        frames=frames,
    )


class ComputeFramesSummaryTests(unittest.TestCase):
    def test_none_or_empty_frames_returns_none(self):
        self.assertIsNone(compute_frames_summary(None))
        self.assertIsNone(compute_frames_summary(FrameSeries([], [])))

    def test_fps_avg_is_time_weighted_not_unweighted_mean_fps(self):
        # 9 frames of 10 ms (100 FPS) + 1 spike of 110 ms (~9.09 FPS)
        # Unweighted mean FPS = 90.91 FPS, time-weighted FPS = 1000 * 10 / 200 = 50.0 FPS
        frametimes = [10.0] * 9 + [110.0]
        timestamps = [i * 10 for i in range(10)]
        summary = compute_frames_summary(FrameSeries(timestamps, frametimes))

        assert summary is not None
        self.assertEqual(summary["frame_count"], 10)
        self.assertAlmostEqual(summary["fps_avg"], 50.0)
        self.assertAlmostEqual(summary["frametime_p50"], 10.0)
        self.assertIsNone(summary["frametime_p95"])
        self.assertAlmostEqual(summary["frametime_max"], 110.0)
        self.assertAlmostEqual(summary["stutter_threshold_ms"], 33.33)
        self.assertEqual(summary["stutter_count"], 1)

    def test_sample_thresholds_for_p95_1_low_and_0_1_low(self):
        # 19 frames: p95 is None; 20 frames: p95 is calculated
        s19 = compute_frames_summary(FrameSeries(list(range(19)), [10.0] * 19))
        s20 = compute_frames_summary(FrameSeries(list(range(20)), [10.0] * 20))
        assert s19 is not None and s20 is not None
        self.assertIsNone(s19["frametime_p95"])
        self.assertAlmostEqual(s20["frametime_p95"], 10.0)

        # 99 vs 100 frames for fps_1_low (slowest 1 frame of 100 = 50 ms -> 20.0 FPS)
        ft_99 = [10.0] * 98 + [50.0]
        ft_100 = [10.0] * 99 + [50.0]
        s99 = compute_frames_summary(FrameSeries(list(range(99)), ft_99))
        s100 = compute_frames_summary(FrameSeries(list(range(100)), ft_100))
        assert s99 is not None and s100 is not None
        self.assertIsNone(s99["fps_1_low"])
        self.assertAlmostEqual(s100["fps_1_low"], 20.0)
        self.assertIsNone(s100["fps_0_1_low"])

        # 999 vs 1000 frames for fps_0_1_low (slowest 1 frame of 1000 = 80 ms -> 12.5 FPS)
        ft_999 = [10.0] * 998 + [80.0]
        ft_1000 = [10.0] * 999 + [80.0]
        s999 = compute_frames_summary(FrameSeries(list(range(999)), ft_999))
        s1000 = compute_frames_summary(FrameSeries(list(range(1000)), ft_1000))
        assert s999 is not None and s1000 is not None
        self.assertIsNone(s999["fps_0_1_low"])
        self.assertAlmostEqual(s1000["fps_0_1_low"], 12.5)

    def test_stutter_threshold_uses_max_of_floor_and_double_median(self):
        # Slow game with median 25 ms -> threshold = max(33.33, 50.0) = 50.0 ms
        summary = compute_frames_summary(
            FrameSeries([0, 25, 50, 85, 135], [25.0, 25.0, 25.0, 35.0, 50.0])
        )
        assert summary is not None
        self.assertAlmostEqual(summary["stutter_threshold_ms"], 50.0)
        self.assertEqual(summary["stutter_count"], 1)

    def test_rejects_non_finite_or_non_positive_frametimes(self):
        for bad_ft in (math.nan, math.inf, -math.inf, 0.0, -5.0):
            with self.subTest(bad_ft=bad_ft):
                with self.assertRaises(ValueError):
                    compute_frames_summary(FrameSeries([0, 10], [10.0, bad_ft]))

    def test_sanitizes_extreme_outliers_while_preserving_stutters(self):
        # 98 frames at 10 ms + 2 legitimate stutters (80 ms, 250 ms) + 2 extreme outliers (> 60s)
        frametimes = [10.0] * 98 + [80.0, 250.0, 65_000.0, 500_000.0]
        timestamps = [i * 10 for i in range(len(frametimes))]
        summary = compute_frames_summary(FrameSeries(timestamps, frametimes))

        assert summary is not None
        self.assertEqual(summary["frame_count"], 100)
        self.assertEqual(summary["dropped_anomalous_frames"], 2)
        self.assertAlmostEqual(summary["frametime_max"], 250.0)
        self.assertAlmostEqual(summary["stutter_threshold_ms"], 33.33)
        self.assertEqual(summary["stutter_count"], 2)
        self.assertAlmostEqual(summary["fps_avg"], (1000.0 * 100) / (980.0 + 80.0 + 250.0))
        # Slowest 1% of 100 valid frames is 1 frame (250 ms -> 4.0 FPS), not the 500_000 ms outlier
        self.assertAlmostEqual(summary["fps_1_low"], 4.0)

        self.assertIsNone(compute_frames_summary(FrameSeries([0, 10], [65_000.0, 120_000.0])))


class ConfidencePromotionTests(unittest.TestCase):
    def test_promotes_r1_and_r2_on_window_stutter_and_keeps_others_low(self):
        # Hardware window: [10_000, 20_000]
        sample_ts = [0, 5_000, 10_000, 15_000, 20_000, 25_000]
        frame_ts = [0, 100, 200, 12_000, 13_000, 14_000, 24_000]
        frametimes = [16.0, 16.0, 16.0, 45.0, 40.0, 16.0, 16.0]  # 2 stutters in window (>= 1/min)

        session = _make_session(
            sample_ts,
            {
                "gpu_usage_percent": [50.0, 50.0, 97.0, 97.0, 97.0, 50.0],
                "vram_used_percent": [50.0, 50.0, 92.0, 92.0, 92.0, 50.0],
                "cpu_temp_celsius": [60.0, 60.0, 92.0, 92.0, 92.0, 60.0],
                "gpu_temp_celsius": [60.0, 60.0, 85.0, 85.0, 85.0, 60.0],
            },
            frames=FrameSeries(frame_ts, frametimes),
        )

        r1 = evaluate_r1(session)["findings"][0]
        r2 = evaluate_r2(session)["findings"][0]
        r3a = evaluate_r3a(session)["findings"][0]
        r3b = evaluate_r3b(session)["findings"][0]

        for finding in (r1, r2):
            self.assertEqual(finding["confidence"], "medium")
            self.assertEqual(finding["evidence"]["frames_in_window"], 3)
            self.assertEqual(finding["evidence"]["window_stutters"], 2)
            self.assertGreaterEqual(finding["evidence"]["stutters_per_min"], 1.0)
            self.assertGreaterEqual(finding["evidence"]["stutter_frame_share"], 0.001)
            self.assertGreater(finding["evidence"]["window_fps_avg"], 0.0)
            self.assertGreater(finding["evidence"]["session_fps_avg"], 0.0)
            self.assertAlmostEqual(finding["evidence"]["stutter_threshold_ms"], 33.33)
            self.assertTrue(any("medium" in c for c in finding["caveats"]))

        self.assertEqual(r3a["confidence"], "low")
        self.assertEqual(r3b["confidence"], "low")

    def test_promotes_r1_on_fps_drop_even_without_stutters(self):
        # Baseline ~100 FPS (10 ms), window drops to 50 FPS (20 ms < 33.33 ms, so 0 stutters)
        sample_ts = [0, 10_000, 15_000, 20_000, 30_000]
        frame_ts = [i * 100 for i in range(60)] + [12_000 + i * 20 for i in range(15)]
        frametimes = [10.0] * 60 + [20.0] * 15

        session = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 96.0, 96.0, 96.0, 40.0]},
            frames=FrameSeries(frame_ts, frametimes),
        )

        finding = evaluate_r1(session)["findings"][0]
        self.assertEqual(finding["confidence"], "medium")
        self.assertEqual(finding["evidence"]["frames_in_window"], 15)
        self.assertEqual(finding["evidence"]["window_stutters"], 0)
        self.assertAlmostEqual(finding["evidence"]["window_fps_avg"], 50.0)

    def test_fps_drop_requires_minimum_frames_in_window(self):
        sample_ts = [0, 10_000, 15_000, 20_000, 30_000]
        frame_ts = [i * 100 for i in range(60)] + [12_000 + i * 20 for i in range(14)]
        frametimes = [10.0] * 60 + [20.0] * 14

        session = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 96.0, 96.0, 96.0, 40.0]},
            frames=FrameSeries(frame_ts, frametimes),
        )

        finding = evaluate_r1(session)["findings"][0]
        self.assertEqual(finding["confidence"], "low")

    def test_multiple_windows_in_same_rule_corroborated_independently(self):
        # Two sustained R1 windows: [10_000, 20_000] and [40_000, 50_000]
        sample_ts = [
            0, 10_000, 15_000, 20_000, 25_000, 35_000, 40_000, 45_000, 50_000, 55_000
        ]
        gpu_usage = [40.0, 97.0, 97.0, 97.0, 40.0, 40.0, 97.0, 97.0, 97.0, 40.0]
        # Window 1 has smooth 16 ms frames; window 2 has two 45 ms stutters
        frame_ts = [0, 12_000, 15_000, 18_000, 42_000, 45_000, 46_000, 48_000]
        frametimes = [16.0, 16.0, 16.0, 16.0, 16.0, 45.0, 42.0, 16.0]

        session = _make_session(
            sample_ts,
            {"gpu_usage_percent": gpu_usage},
            frames=FrameSeries(frame_ts, frametimes),
        )

        findings = evaluate_r1(session)["findings"]
        self.assertEqual(len(findings), 2)
        self.assertEqual(findings[0]["confidence"], "low")
        self.assertNotIn("frames_in_window", findings[0]["evidence"])
        self.assertEqual(findings[1]["confidence"], "medium")
        self.assertEqual(findings[1]["evidence"]["window_stutters"], 2)

    def test_single_isolated_stutter_or_sparse_stutters_in_long_window_stay_low(self):
        # Long 3-minute window: 1 stutter stays low
        sample_ts = [0, 10_000, 100_000, 190_000]
        base_frames = [10_000 + i * 50 for i in range(2500)]
        ft_one = [10.0] * len(base_frames)
        ft_one[100] = 50.0  # 1 stutter (< 2 min count)
        s_one = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 97.0, 97.0, 97.0]},
            frames=FrameSeries(base_frames, ft_one),
        )
        self.assertEqual(evaluate_r1(s_one)["findings"][0]["confidence"], "low")

        # 2 stutters across 3 minutes (0.67/min < 1.0/min) and 2500 frames (0.0008 < 0.001) -> stays low
        ft_two_sparse = [10.0] * len(base_frames)
        ft_two_sparse[100] = 50.0
        ft_two_sparse[2000] = 50.0
        s_sparse = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 97.0, 97.0, 97.0]},
            frames=FrameSeries(base_frames, ft_two_sparse),
        )
        self.assertEqual(evaluate_r1(s_sparse)["findings"][0]["confidence"], "low")

        # 3 stutters across 3 minutes (1.0/min and 0.0012 share) -> promotes to medium
        ft_three = list(ft_two_sparse)
        ft_three[1000] = 50.0
        s_promoted = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 97.0, 97.0, 97.0]},
            frames=FrameSeries(base_frames, ft_three),
        )
        promoted = evaluate_r1(s_promoted)["findings"][0]
        self.assertEqual(promoted["confidence"], "medium")
        self.assertAlmostEqual(promoted["evidence"]["stutters_per_min"], 1.0)
        self.assertAlmostEqual(promoted["evidence"]["stutter_frame_share"], 3 / 2500)

    def test_no_promotion_when_stutter_outside_window_or_no_frames(self):
        # Hardware window: [10_000, 20_000]; stutter at 5_000 (outside +-250 ms margin)
        sample_ts = [0, 5_000, 10_000, 15_000, 20_000]
        session_outside = _make_session(
            sample_ts,
            {
                "gpu_usage_percent": [40.0, 40.0, 97.0, 97.0, 97.0],
                "vram_used_percent": [40.0, 40.0, 92.0, 92.0, 92.0],
            },
            frames=FrameSeries(
                [5_000, 12_000, 15_000, 18_000],
                [50.0, 16.0, 16.0, 16.0],
            ),
        )
        session_no_frames = _make_session(
            sample_ts,
            {"gpu_usage_percent": [40.0, 40.0, 97.0, 97.0, 97.0]},
            frames=None,
        )

        self.assertEqual(evaluate_r1(session_outside)["findings"][0]["confidence"], "low")
        self.assertEqual(evaluate_r2(session_outside)["findings"][0]["confidence"], "low")
        self.assertEqual(evaluate_r1(session_no_frames)["findings"][0]["confidence"], "low")

        # R4 stays low even if frames.csv has stutters
        r4_ts = list(range(0, 60_001, 10_000))
        r4_session = _make_session(
            r4_ts,
            {"process_rss_mb": [100.0 + i * 2.5 for i in range(7)]},
            frames=FrameSeries([10_000, 20_000], [50.0, 50.0]),
            metadata={"target_process": {"pid": 42}},
        )
        self.assertEqual(evaluate_r4(r4_session)["findings"][0]["confidence"], "low")


class FrametimeIntegrationTests(unittest.TestCase):
    def test_analyze_session_and_markdown_include_frames_and_medium_confidence(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_frames"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,gpu_usage_percent\n"
                "0,50.0\n"
                "10000,97.0\n"
                "15000,97.0\n"
                "20000,97.0\n",
                encoding="utf-8",
            )
            (session_dir / "frames.csv").write_text(
                "timestamp_ms,frametime_ms\n"
                "0,16.0\n"
                "5000,16.0\n"
                "12000,45.0\n"
                "14000,40.0\n"
                "15000,16.0\n",
                encoding="utf-8",
            )

            with patch("sys.argv", ["analyze_session", str(session_dir)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            raw_json = (session_dir / "analysis.json").read_text(encoding="utf-8")
            report = json.loads(raw_json)
            json.dumps(report, allow_nan=False)
            markdown = (session_dir / "analysis.md").read_text(encoding="utf-8")

        frames = report["overview"]["frames"]
        self.assertEqual(frames["frame_count"], 5)
        self.assertEqual(frames["stutter_count"], 2)
        self.assertIsNone(frames["fps_1_low"])
        self.assertIsNone(frames["fps_0_1_low"])
        self.assertEqual(report["findings"][0]["confidence"], "medium")

        self.assertIn("### Frametime summary", markdown)
        self.assertIn("1% low `N/D`, 0.1% low `N/D`", markdown)
        self.assertIn("Stutters (`>= 33.33 ms`): `2`", markdown)
        self.assertIn("- Confidence: `medium`", markdown)


class SessionWindowAlignmentTests(unittest.TestCase):
    def test_excludes_pre_and_post_session_frames_using_metadata_bounds(self):
        # Metadata session window: [10_000, 20_000]; R1 starts right at 10_000.
        # Out-of-window stutters at 9_900 (inside 250ms margin before R1!) and 20_100
        # must be ignored by both overview.frames and R1 corroboration.
        session = _make_session(
            [10_000, 15_000, 20_000],
            {"gpu_usage_percent": [97.0, 97.0, 97.0]},
            frames=FrameSeries(
                [5_000, 9_900, 10_000, 12_000, 15_000, 20_000, 20_100],
                [90.0, 80.0, 10.0, 10.0, 10.0, 10.0, 120.0],
            ),
            metadata={"started_at_ms": 10_000, "ended_at_ms": 20_000},
        )

        report = analyze_session(session)
        frames = report["overview"]["frames"]
        assert frames is not None
        self.assertEqual(frames["frame_count"], 4)
        self.assertEqual(frames["stutter_count"], 0)
        self.assertAlmostEqual(frames["frametime_max"], 10.0)
        self.assertAlmostEqual(frames["fps_avg"], 100.0)

        r1 = next(f for f in report["findings"] if f["rule"] == "R1")
        self.assertEqual(r1["confidence"], "low")
        self.assertNotIn("frames_in_window", r1["evidence"])

    def test_falls_back_to_samples_csv_bounds_without_metadata(self):
        # No metadata.json; samples.csv spans [10_000, 20_000].
        session = _make_session(
            [10_000, 15_000, 20_000],
            {"gpu_usage_percent": [97.0, 97.0, 97.0]},
            frames=FrameSeries(
                [8_000, 10_000, 15_000, 20_000, 22_000],
                [100.0, 10.0, 20.0, 10.0, 100.0],
            ),
            metadata=None,
        )

        overview = compute_overview(session)
        frames = overview["frames"]
        assert frames is not None
        self.assertEqual(frames["frame_count"], 3)
        self.assertEqual(frames["stutter_count"], 0)
        self.assertAlmostEqual(frames["frametime_max"], 20.0)

    def test_all_frames_outside_window_yields_none_and_keeps_r1_low(self):
        session = _make_session(
            [10_000, 15_000, 20_000],
            {"gpu_usage_percent": [97.0, 97.0, 97.0]},
            frames=FrameSeries(
                [1_000, 5_000, 25_000],
                [80.0, 90.0, 100.0],
            ),
            metadata={"started_at_ms": 10_000, "ended_at_ms": 20_000},
        )

        report = analyze_session(session)
        self.assertIsNone(report["overview"]["frames"])
        r1 = next(f for f in report["findings"] if f["rule"] == "R1")
        self.assertEqual(r1["confidence"], "low")

    def test_sanitizes_session_outliers_and_surfaces_drop_count_in_report(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_outliers"
            session_dir.mkdir()
            # 10 s session -> upper bound is 10_000 ms
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,gpu_usage_percent\n"
                "0,97.0\n"
                "5000,97.0\n"
                "10000,97.0\n",
                encoding="utf-8",
            )
            # Only extreme outliers (15_000 ms > 10s session duration, 120_000 ms > 60s cap) plus smooth 10 ms frames
            (session_dir / "frames.csv").write_text(
                "timestamp_ms,frametime_ms\n"
                "1000,10.0\n"
                "2000,15000.0\n"
                "3000,10.0\n"
                "4000,120000.0\n"
                "5000,10.0\n",
                encoding="utf-8",
            )

            with patch("sys.argv", ["analyze_session", str(session_dir)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            report = json.loads((session_dir / "analysis.json").read_text(encoding="utf-8"))
            json.dumps(report, allow_nan=False)
            markdown = (session_dir / "analysis.md").read_text(encoding="utf-8")

        frames = report["overview"]["frames"]
        self.assertEqual(frames["frame_count"], 3)
        self.assertEqual(frames["dropped_anomalous_frames"], 2)
        self.assertEqual(frames["stutter_count"], 0)
        self.assertAlmostEqual(frames["frametime_max"], 10.0)
        self.assertAlmostEqual(frames["fps_avg"], 100.0)
        # Outliers must not falsely promote R1
        r1 = next(f for f in report["findings"] if f["rule"] == "R1")
        self.assertEqual(r1["confidence"], "low")
        self.assertIn("- Sanitized anomalous frames dropped: `2`", markdown)

    def test_legitimate_stutters_are_preserved_and_still_promote_r1(self):
        session = _make_session(
            [0, 5_000, 10_000],
            {"gpu_usage_percent": [97.0, 97.0, 97.0]},
            frames=FrameSeries(
                [1_000, 2_000, 3_000, 4_000, 5_000, 6_000],
                [10.0, 10.0, 45.0, 180.0, 15_000.0, 10.0],
            ),
            metadata={"started_at_ms": 0, "ended_at_ms": 10_000},
        )
        report = analyze_session(session)
        frames = report["overview"]["frames"]
        self.assertEqual(frames["frame_count"], 5)
        self.assertEqual(frames["dropped_anomalous_frames"], 1)
        self.assertEqual(frames["stutter_count"], 2)
        self.assertAlmostEqual(frames["frametime_max"], 180.0)
        r1 = next(f for f in report["findings"] if f["rule"] == "R1")
        self.assertEqual(r1["confidence"], "medium")

    def test_fast_frame_warning_flags_menu_bursts_without_dropping_frames(self):
        from tools.analyze_session import _render_markdown
        from tools.comparison import compare_groups

        # Clean session: 3 fast frames (< 5 ms) out of 200 -> no warning
        clean_fts = [1.5, 3.0, 4.2] + [12.0] * 197
        clean_ts = [i * 12 for i in range(len(clean_fts))]
        clean_session = _make_session(
            [0, clean_ts[-1]],
            {"gpu_usage_percent": [80.0, 80.0]},
            frames=FrameSeries(clean_ts, clean_fts),
            metadata={"started_at_ms": 0, "ended_at_ms": clean_ts[-1]},
        )
        clean_report = analyze_session(clean_session)
        clean_frames = clean_report["overview"]["frames"]
        self.assertEqual(clean_frames["frame_count"], 200)
        self.assertEqual(clean_frames["fast_frame_count"], 3)
        self.assertEqual(clean_frames["ultra_fast_frame_count"], 1)
        self.assertFalse(clean_frames["fast_frame_warning"])
        self.assertNotIn("fast frames (< 5 ms", _render_markdown(clean_report))

        # Burst session: 20 frames < 2 ms + 40 frames in [2, 5) ms + 140 normal frames
        burst_fts = [1.0] * 20 + [3.5] * 40 + [12.0] * 140
        burst_ts = [i * 12 for i in range(len(burst_fts))]
        burst_session = Session(
            session_id="burst-session",
            session_dir=Path("burst-session"),
            samples_path=Path("burst-session/samples.csv"),
            timestamps_ms=[0, burst_ts[-1]],
            metrics={"gpu_usage_percent": [80.0, 80.0]},
            metadata={
                "started_at_ms": 0,
                "ended_at_ms": burst_ts[-1],
                "target_process": {"pid": 1, "name": "Game.exe"},
            },
            events=[],
            frames=FrameSeries(burst_ts, burst_fts),
        )
        clean_session_cmp = Session(
            session_id="clean-session",
            session_dir=Path("clean-session"),
            samples_path=Path("clean-session/samples.csv"),
            timestamps_ms=[0, clean_ts[-1]],
            metrics={"gpu_usage_percent": [80.0, 80.0]},
            metadata={
                "started_at_ms": 0,
                "ended_at_ms": clean_ts[-1],
                "target_process": {"pid": 1, "name": "Game.exe"},
            },
            events=[],
            frames=FrameSeries(clean_ts, clean_fts),
        )
        burst_report = analyze_session(burst_session)
        burst_frames = burst_report["overview"]["frames"]
        self.assertEqual(burst_frames["frame_count"], 200)
        self.assertEqual(burst_frames["fast_frame_count"], 60)
        self.assertEqual(burst_frames["ultra_fast_frame_count"], 20)
        self.assertAlmostEqual(burst_frames["fast_frame_share_pct"], 30.0)
        self.assertTrue(burst_frames["fast_frame_warning"])
        self.assertIn("60 fast frames (< 5 ms, 30.0% of frames; 20 < 2 ms)", _render_markdown(burst_report))

        cmp_report = compare_groups([clean_session_cmp], [burst_session], mode="pair")
        self.assertTrue(
            any("fast-frame burst (< 5 ms)" in line.lower() for line in cmp_report["limits"])
        )


if __name__ == "__main__":
    unittest.main()
