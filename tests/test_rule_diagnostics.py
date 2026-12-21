import contextlib
import io
import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from tools.analyze_session import _render_markdown, main
from tools.comparison import compare_groups
from tools.diagnostics import (
    RULES_VERSION,
    _linear_regression_slope_mb_per_min,
    analyze_session,
    compute_overview,
    evaluate_r1,
    evaluate_r3b,
    evaluate_r4,
    evaluate_r5,
    evaluate_r6,
    evaluate_r7,
)
from tools.session_io import FrameSeries, Session, SessionEvent, load_session


def make_session(
    timestamps_ms: list[int],
    metrics: dict[str, list[float]],
    metadata: dict[str, Any] | None = None,
    events: list[SessionEvent] | None = None,
) -> Session:
    return Session(
        session_id="test-session",
        session_dir=Path("test-session"),
        samples_path=Path("test-session/samples.csv"),
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata=metadata,
        events=events or [],
    )


class ThresholdRuleTests(unittest.TestCase):
    def test_analyze_session_evaluates_threshold_rules_and_marks_process_rules_not_applicable(self):
        timestamps = list(range(0, 12_501, 250))
        session = make_session(
            timestamps,
            {
                "gpu_usage_percent": [96.0] * len(timestamps),
                "vram_used_percent": [91.0] * len(timestamps),
                "cpu_temp_celsius": [91.0] * len(timestamps),
                "gpu_temp_celsius": [84.0] * len(timestamps),
            },
        )

        report = analyze_session(session)

        self.assertEqual(report["rules_version"], RULES_VERSION)
        self.assertEqual(
            [finding["rule"] for finding in report["findings"]],
            ["R1", "R2", "R3a", "R3b"],
        )
        self.assertEqual(
            [status["status"] for status in report["rule_status"]],
            [
                "evaluated",
                "evaluated",
                "evaluated",
                "evaluated",
                "not_applicable",
                "insufficient_data",
                "insufficient_data",
                "not_applicable",
            ],
        )
        self.assertTrue(all(finding["confidence"] == "low" for finding in report["findings"]))

    def test_r1_evidence_includes_valid_subthreshold_gap(self):
        timestamps = list(range(0, 12_501, 250))
        gpu_usage = [96.0] * len(timestamps)
        gpu_usage[20] = 94.0
        session = make_session(timestamps, {"gpu_usage_percent": gpu_usage})

        result = evaluate_r1(session)
        ev = result["findings"][0]["evidence"]

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(ev["min"], 94.0)
        self.assertEqual(ev["range_min"], 94.0)
        self.assertEqual(ev["qualifying_min"], 96.0)
        self.assertEqual(ev["qualifying_samples"], len(timestamps) - 1)
        self.assertEqual(ev["bridged_gaps"], 1)
        self.assertEqual(ev["bridged_duration_ms"], 500)

        markdown = _render_markdown(analyze_session(session))
        self.assertIn(f"- Rules version: `{RULES_VERSION}`", markdown)
        self.assertIn("qualifying_min `96.00`, range_min `94.00` (1 bridged gap(s), `0.50 s`)", markdown)

    def test_short_valid_span_is_insufficient_data(self):
        session = make_session([0, 5000], {"gpu_usage_percent": [99.0, 99.0]})

        result = evaluate_r1(session)

        self.assertEqual(result["rule_status"]["status"], "insufficient_data")
        self.assertEqual(result["findings"], [])


class R4Tests(unittest.TestCase):
    def test_no_pid_is_not_applicable(self):
        session = make_session([0, 60_000], {}, metadata={"target_process": None})

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "not_applicable")
        self.assertEqual(result["findings"], [])

    def test_missing_rss_metric_is_insufficient_data(self):
        session = make_session(
            [0, 60_000],
            {"process_threads": [4.0, 4.0]},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "insufficient_data")
        self.assertEqual(result["findings"], [])

    def test_short_or_nan_broken_spans_are_insufficient_data(self):
        short_session = make_session(
            [0, 30_000, 59_000],
            {"process_rss_mb": [100.0, 110.0, 120.0]},
            metadata={"target_process": {"pid": 42}},
        )
        nan_broken_session = make_session(
            [0, 40_000, 50_000, 90_000],
            {"process_rss_mb": [100.0, 120.0, math.nan, 150.0]},
            metadata={"target_process": {"pid": 42}},
        )

        self.assertEqual(evaluate_r4(short_session)["rule_status"]["status"], "insufficient_data")
        self.assertEqual(evaluate_r4(nan_broken_session)["rule_status"]["status"], "insufficient_data")

    def test_non_monotonic_growth_above_threshold_triggers_finding(self):
        timestamps = list(range(0, 60_001, 10_000))
        rss_values = [100.0, 106.0, 103.0, 111.0, 108.0, 114.0, 116.0]
        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(len(result["findings"]), 1)
        finding = result["findings"][0]
        self.assertEqual(finding["rule"], "R4")
        self.assertEqual(finding["confidence"], "low")
        evidence = finding["evidence"]
        self.assertEqual(evidence["metric"], "process_rss_mb")
        self.assertGreaterEqual(evidence["slope_mb_per_min"], 10.0)
        self.assertEqual(evidence["net_gain_mb"], 16.0)
        self.assertEqual(evidence["start_mb"], 100.0)
        self.assertEqual(evidence["end_mb"], 116.0)
        self.assertEqual(evidence["sample_count"], len(timestamps))

    def test_slope_below_threshold_does_not_trigger(self):
        timestamps = [0, 30_000, 60_000]
        session = make_session(
            timestamps,
            {"process_rss_mb": [100.0, 104.0, 108.0]},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(result["findings"], [])

    def test_positive_slope_with_non_positive_net_gain_does_not_trigger(self):
        timestamps = list(range(0, 60_001, 250))
        rss_values = [100.0 + (30.0 * i / 239.0) for i in range(240)]
        rss_values.append(99.0)
        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(result["findings"], [])

    def test_zero_time_variance_returns_none(self):
        self.assertIsNone(_linear_regression_slope_mb_per_min([1000, 1000, 1000], [100.0, 200.0, 300.0]))

    def test_only_triggering_continuous_span_produces_finding(self):
        timestamps = [0, 30_000, 60_000, 70_000, 80_000, 110_000, 140_000]
        rss_values = [100.0, 102.0, 104.0, math.nan, 200.0, 208.0, 215.0]
        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["start_ms"], 80_000)
        self.assertEqual(result["findings"][0]["end_ms"], 140_000)

    def test_stabilized_long_span_suppresses_r4_finding_and_marks_rule_status(self):
        # 240_000 ms (4 min >= 180_000 ms): sharp initial rise then flat plateau in late third
        timestamps = list(range(0, 240_001, 10_000))
        rss_values = []
        for ts in timestamps:
            if ts <= 80_000:
                rss_values.append(1000.0 + (ts / 80_000) * 800.0)
            else:
                rss_values.append(1800.0 + ((ts - 80_000) / 160_000) * 2.0)

        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(result["rule_status"]["detail"], "stabilized")
        self.assertLess(result["rule_status"]["segment_slopes_mb_per_min"]["late"], 5.0)
        self.assertGreater(result["rule_status"]["segment_slopes_mb_per_min"]["early"], 100.0)

        markdown = _render_markdown(analyze_session(session))
        self.assertIn("- `R4`: `evaluated` (stabilized)", markdown)

    def test_sustained_late_growth_over_180s_still_triggers_r4_with_segment_slopes(self):
        timestamps = list(range(0, 240_001, 10_000))
        rss_values = [1000.0 + (ts / 60_000.0) * 15.0 for ts in timestamps]
        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )

        result = evaluate_r4(session)
        self.assertEqual(len(result["findings"]), 1)
        seg = result["findings"][0]["evidence"]["segment_slopes_mb_per_min"]
        self.assertAlmostEqual(seg["early"], 15.0)
        self.assertAlmostEqual(seg["middle"], 15.0)
        self.assertAlmostEqual(seg["late"], 15.0)

    def test_span_between_60s_and_180s_uses_original_r4_logic(self):
        # 120_000 ms (< 180_000 ms) with flat late portion still emits R4 unchanged
        timestamps = list(range(0, 120_001, 10_000))
        rss_values = [1000.0 + min(ts, 40_000) / 1000.0 * 5.0 for ts in timestamps]
        session = make_session(
            timestamps,
            {"process_rss_mb": rss_values},
            metadata={"target_process": {"pid": 42}},
        )
        result = evaluate_r4(session)
        self.assertEqual(len(result["findings"]), 1)
        self.assertNotIn("segment_slopes_mb_per_min", result["findings"][0]["evidence"])


class R5Tests(unittest.TestCase):
    def test_summarizes_metrics_before_process_exit(self):
        session = make_session(
            [0, 5000, 10_000, 15_000, 20_000],
            {
                "cpu_usage_percent": [10.0, 20.0, 30.0, 40.0, 50.0],
                "process_threads": [2.0, 3.0, 4.0, 5.0, 6.0],
            },
            metadata={"target_process": {"pid": 42}},
            events=[SessionEvent(20_000, "process_exit", "process ended")],
        )

        report = analyze_session(session)
        summary = report["pre_exit_summary"]

        self.assertEqual(report["rule_status"][-1]["status"], "evaluated")
        self.assertNotIn("R5", [finding["rule"] for finding in report["findings"]])
        self.assertEqual(summary["start_ms"], 10_000)
        self.assertEqual(summary["window_duration_ms"], summary["end_ms"] - summary["start_ms"])
        self.assertEqual(summary["metrics"]["cpu_usage_percent"]["min"], 30.0)
        self.assertEqual(summary["metrics"]["cpu_usage_percent"]["avg"], 40.0)
        self.assertEqual(summary["metrics"]["cpu_usage_percent"]["max"], 50.0)
        self.assertEqual(summary["last_sample"]["timestamp_ms"], 20_000)

    def test_short_session_reports_actual_pre_exit_window_duration(self):
        session = make_session(
            [1000, 4000, 8000],
            {"cpu_usage_percent": [10.0, 20.0, 30.0]},
            metadata={"target_process": {"pid": 42}},
            events=[SessionEvent(8000, "process_exit", "process ended")],
        )

        summary = evaluate_r5(session)["pre_exit_summary"]

        self.assertEqual(summary["window_duration_ms"], 7000)
        self.assertEqual(summary["window_duration_ms"], summary["end_ms"] - summary["start_ms"])

    def test_reports_no_pid_and_no_exit_event_statuses(self):
        no_pid = make_session([0, 10_000], {}, metadata={"target_process": None})
        pid_without_exit = make_session(
            [0, 10_000],
            {"process_threads": [2.0, 2.0]},
            metadata={"target_process": {"pid": 42}},
        )

        no_pid_result = evaluate_r5(no_pid)
        no_exit_result = evaluate_r5(pid_without_exit)

        self.assertEqual(no_pid_result["rule_status"]["status"], "not_applicable")
        self.assertIsNone(no_pid_result["pre_exit_summary"])
        self.assertEqual(no_exit_result["rule_status"]["status"], "no_exit_event")
        self.assertIsNone(no_exit_result["pre_exit_summary"])

    def test_surfaces_wrapper_exit_code_and_signal_when_present(self):
        normal_exit = make_session(
            [0, 5000],
            {"cpu_usage_percent": [10.0, 20.0]},
            metadata={"target_process": {"pid": 42, "launch_mode": "wrapper", "exit_code": 0, "exit_signal": None}},
            events=[SessionEvent(5000, "process_exit", "pid=42 exit_code=0")],
        )
        nonzero_exit = make_session(
            [0, 5000],
            {"cpu_usage_percent": [10.0, 20.0]},
            metadata={"target_process": {"pid": 42, "launch_mode": "wrapper", "exit_code": 7, "exit_signal": None}},
            events=[SessionEvent(5000, "process_exit", "pid=42 exit_code=7")],
        )
        signaled_exit = make_session(
            [0, 5000],
            {"cpu_usage_percent": [10.0, 20.0]},
            metadata={"target_process": {"pid": 42, "launch_mode": "wrapper", "exit_code": None, "exit_signal": 15}},
            events=[SessionEvent(5000, "process_exit", "pid=42 exit_signal=15")],
        )

        s0 = evaluate_r5(normal_exit)["pre_exit_summary"]
        s7 = evaluate_r5(nonzero_exit)["pre_exit_summary"]
        s15 = evaluate_r5(signaled_exit)["pre_exit_summary"]

        self.assertEqual(s0["exit_code"], 0)
        self.assertNotIn("exit_signal", s0)
        self.assertIn("code 0", s0["caveats"][0])

        self.assertEqual(s7["exit_code"], 7)
        self.assertIn("non-zero code 7", s7["caveats"][0])

        self.assertEqual(s15["exit_signal"], 15)
        self.assertNotIn("exit_code", s15)
        self.assertIn("signal 15", s15["caveats"][0])


class AnalyzeSessionCliTests(unittest.TestCase):
    def create_session_dir(self, path: Path) -> Path:
        path.mkdir()
        (path / "samples.csv").write_text(
            "timestamp_ms,cpu_usage_percent\n0,10\n10000,20\n",
            encoding="utf-8",
        )
        return path

    def test_writes_json_and_markdown_reports(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = self.create_session_dir(Path(temp_dir) / "session_cli")
            with patch("sys.argv", ["analyze_session", str(session_dir)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            report = json.loads((session_dir / "analysis.json").read_text(encoding="utf-8"))
            markdown = (session_dir / "analysis.md").read_text(encoding="utf-8")

        self.assertEqual(report["session"], "session_cli")
        self.assertEqual(report["rule_status"][4]["status"], "not_applicable")
        self.assertIn("## Rule status", markdown)
        self.assertIn("R4", markdown)
        self.assertTrue(markdown.endswith("\n"))

    def test_legacy_csv_reports_are_written_next_to_csv(self):
        with TemporaryDirectory() as temp_dir:
            samples_path = Path(temp_dir) / "legacy.csv"
            samples_path.write_text(
                "timestamp_ms,cpu_usage_percent\n0,10\n10000,20\n",
                encoding="utf-8",
            )
            with patch("sys.argv", ["analyze_session", str(samples_path)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            self.assertTrue(Path(temp_dir, "legacy_analysis.json").is_file())
            self.assertTrue(Path(temp_dir, "legacy_analysis.md").is_file())
            self.assertFalse(Path(temp_dir, "analysis.json").exists())

    def test_no_write_prints_json_without_creating_report_files(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = self.create_session_dir(Path(temp_dir) / "session_no_write")
            output = io.StringIO()
            with patch("sys.argv", ["analyze_session", str(session_dir), "--no-write"]):
                with contextlib.redirect_stdout(output):
                    main()

            report = json.loads(output.getvalue())

        self.assertEqual(report["session"], "session_no_write")
        self.assertFalse((session_dir / "analysis.json").exists())
        self.assertFalse((session_dir / "analysis.md").exists())

    def test_renders_markdown_with_threshold_and_r4_findings(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_r1_r4"
            session_dir.mkdir()
            (session_dir / "metadata.json").write_text(
                json.dumps({"target_process": {"pid": 42}}),
                encoding="utf-8",
            )
            rows = ["timestamp_ms,gpu_usage_percent,process_rss_mb"]
            for i in range(7):
                rows.append(f"{i * 10_000},97.0,{100.0 + i * 2.5}")
            (session_dir / "samples.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

            with patch("sys.argv", ["analyze_session", str(session_dir)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    main()

            markdown = (session_dir / "analysis.md").read_text(encoding="utf-8")

        self.assertIn("### R1: Possible GPU-bound limitation", markdown)
        self.assertIn("Metric `gpu_usage_percent` (`>= 95`)", markdown)
        self.assertIn("### R4: Possible memory leak", markdown)
        self.assertIn("Metric `process_rss_mb`: slope `15.00 MB/min`, net gain `+15.00 MB`", markdown)


class R3bThrottleAndCompatibilityTests(unittest.TestCase):
    def test_legacy_12_col_and_14_col_compatibility_and_bitmask_exclusion(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            legacy_dir = root / "session_legacy"
            legacy_dir.mkdir()
            (legacy_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
                "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,"
                "vram_used_mb,vram_used_percent,gpu_power_watts\n"
                "0,20.0,60.0,8000,35.0,10,500.0,95.0,84.0,4000,70.0,70.0\n"
                "12000,25.0,61.0,8010,35.1,10,501.0,96.0,85.0,4010,70.2,72.0\n",
                encoding="utf-8",
            )
            legacy_session = load_session(legacy_dir)
            legacy_report = analyze_session(legacy_session)
            self.assertNotIn("gpu_clock_mhz", legacy_report["overview"]["metrics"])
            self.assertNotIn("gpu_throttle_reasons", legacy_report["overview"]["metrics"])
            legacy_r3b = next(f for f in legacy_report["findings"] if f["rule"] == "R3b")
            self.assertEqual(legacy_r3b["confidence"], "low")
            self.assertIn(
                "Thermal limits depend on the hardware model; throttle data is not available.",
                legacy_r3b["caveats"],
            )

            v14_dir = root / "session_v14"
            v14_dir.mkdir()
            (v14_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
                "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,"
                "vram_used_mb,vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons\n"
                "0,20.0,60.0,8000,35.0,10,500.0,95.0,84.0,4000,70.0,70.0,1800,4\n"
                "12000,25.0,61.0,8010,35.1,10,501.0,96.0,85.0,4010,70.2,72.0,1650,36\n",
                encoding="utf-8",
            )
            (v14_dir / "events.csv").write_text(
                "timestamp_ms,event,details\n12000,process_exit,pid=42\n",
                encoding="utf-8",
            )
            (v14_dir / "metadata.json").write_text(
                json.dumps({"schema_version": 1, "target_process": {"pid": 42}}),
                encoding="utf-8",
            )
            v14_session = load_session(v14_dir)
            v14_overview = compute_overview(v14_session)
            self.assertIn("gpu_clock_mhz", v14_overview["metrics"])
            self.assertEqual(v14_overview["metrics"]["gpu_clock_mhz"]["p50"], 1725.0)
            self.assertNotIn("gpu_throttle_reasons", v14_overview["metrics"])

            r5 = evaluate_r5(v14_session)
            self.assertIn("gpu_clock_mhz", r5["pre_exit_summary"]["metrics"])
            self.assertNotIn("gpu_throttle_reasons", r5["pre_exit_summary"]["metrics"])

    def test_r3b_stays_low_for_missing_idle_or_power_cap_only(self):
        timestamps = [0, 5_000, 10_000, 12_000]
        # Missing/NaN throttle reasons -> keeps unavailable caveat
        s_nan = make_session(
            timestamps,
            {
                "gpu_temp_celsius": [84.0, 85.0, 85.0, 86.0],
                "gpu_throttle_reasons": [math.nan] * 4,
            },
        )
        r3b_nan = evaluate_r3b(s_nan)["findings"][0]
        self.assertEqual(r3b_nan["confidence"], "low")
        self.assertIn(
            "Thermal limits depend on the hardware model; throttle data is not available.",
            r3b_nan["caveats"],
        )

        # GpuIdle (1) and SwPowerCap (4) -> stays low, removes unavailable caveat
        s_power = make_session(
            timestamps,
            {
                "gpu_temp_celsius": [84.0, 85.0, 85.0, 86.0],
                "gpu_clock_mhz": [1800.0, 1810.0, 1820.0, 1790.0],
                "gpu_throttle_reasons": [1.0, 4.0, 4.0, 0.0],
            },
        )
        r3b_power = evaluate_r3b(s_power)["findings"][0]
        self.assertEqual(r3b_power["confidence"], "low")
        self.assertEqual(r3b_power["evidence"]["throttle_samples"], 4)
        self.assertEqual(r3b_power["evidence"]["thermal_throttle_samples"], 0)
        self.assertEqual(r3b_power["evidence"]["thermal_throttle_pct"], 0.0)
        self.assertEqual(r3b_power["evidence"]["power_cap_samples"], 2)
        self.assertEqual(r3b_power["evidence"]["gpu_clock_mhz"]["min"], 1790.0)
        self.assertNotIn(
            "Thermal limits depend on the hardware model; throttle data is not available.",
            r3b_power["caveats"],
        )

    def test_r3b_promotes_to_medium_on_sw_or_hw_thermal_slowdown(self):
        timestamps = [0, 5_000, 10_000, 12_000]
        for label, reasons in (
            ("sw_thermal_32", [4.0, 32.0, 36.0, 4.0]),
            ("hw_thermal_64", [0.0, 64.0, 0.0, 64.0]),
        ):
            with self.subTest(label=label):
                session = make_session(
                    timestamps,
                    {
                        "gpu_temp_celsius": [84.0, 86.0, 87.0, 86.0],
                        "gpu_clock_mhz": [1800.0, 1500.0, 1450.0, 1600.0],
                        "gpu_throttle_reasons": reasons,
                    },
                )
                report = analyze_session(session)
                json.dumps(report, allow_nan=False)
                r3b = report["findings"][0]
                self.assertEqual(r3b["confidence"], "medium")
                self.assertEqual(r3b["evidence"]["thermal_throttle_samples"], 2)
                self.assertAlmostEqual(r3b["evidence"]["thermal_throttle_pct"], 50.0)
                self.assertEqual(r3b["evidence"]["gpu_clock_mhz"]["min"], 1450.0)
                self.assertNotIn(
                    "Thermal limits depend on the hardware model; throttle data is not available.",
                    r3b["caveats"],
                )
                markdown = _render_markdown(report)
                self.assertIn("NVML thermal throttle `2/4` samples (`50.0%`)", markdown)
                self.assertIn("GPU clock `1450`/`1588`/`1800` MHz", markdown)


class R6SingleThreadCpuBottleneckTests(unittest.TestCase):
    def test_r6_marks_legacy_session_without_per_core_metric_as_insufficient_data(self):
        timestamps = list(range(0, 12_501, 250))
        session = make_session(
            timestamps,
            {
                "cpu_usage_percent": [35.0] * len(timestamps),
                "gpu_usage_percent": [60.0] * len(timestamps),
            },
        )
        result = evaluate_r6(session)
        self.assertEqual(result["rule_status"]["status"], "insufficient_data")
        self.assertEqual(result["findings"], [])

    def test_r6_marks_missing_or_nan_gpu_telemetry_as_insufficient_data(self):
        timestamps = list(range(0, 12_501, 250))
        no_gpu_col = make_session(
            timestamps,
            {
                "cpu_usage_percent": [30.0] * len(timestamps),
                "cpu_max_core_percent": [97.0] * len(timestamps),
            },
        )
        res_missing = evaluate_r6(no_gpu_col)
        self.assertEqual(res_missing["rule_status"]["status"], "insufficient_data")
        self.assertIn("gpu_usage_percent", res_missing["rule_status"]["reason"])
        self.assertEqual(res_missing["findings"], [])

        nan_gpu_col = make_session(
            timestamps,
            {
                "cpu_usage_percent": [30.0] * len(timestamps),
                "cpu_max_core_percent": [97.0] * len(timestamps),
                "gpu_usage_percent": [float("nan")] * len(timestamps),
            },
        )
        res_nan = evaluate_r6(nan_gpu_col)
        self.assertEqual(res_nan["rule_status"]["status"], "insufficient_data")
        self.assertEqual(res_nan["findings"], [])

    def test_r6_detects_single_core_saturation_with_gpu_headroom(self):
        timestamps = list(range(0, 12_501, 250))
        session = make_session(
            timestamps,
            {
                "cpu_usage_percent": [28.0] * len(timestamps),
                "cpu_max_core_percent": [96.0] * len(timestamps),
                "gpu_usage_percent": [62.0] * len(timestamps),
            },
        )

        report = analyze_session(session)
        json.dumps(report, allow_nan=False)
        r6_findings = [f for f in report["findings"] if f["rule"] == "R6"]
        self.assertEqual(len(r6_findings), 1)
        r6 = r6_findings[0]
        self.assertEqual(r6["confidence"], "low")
        self.assertAlmostEqual(r6["evidence"]["gpu_usage_avg"], 62.0)
        self.assertAlmostEqual(r6["evidence"]["gpu_usage_max"], 62.0)
        self.assertTrue(
            any("system-wide (/proc/stat)" in cav for cav in r6["caveats"])
        )

        markdown = _render_markdown(report)
        self.assertIn("### R6: Possible single-thread / CPU-core bottleneck", markdown)
        self.assertIn("GPU usage avg `62.0%` (max `62.0%`)", markdown)

    def test_r6_does_not_fire_when_gpu_is_also_saturated(self):
        timestamps = list(range(0, 12_501, 250))
        session = make_session(
            timestamps,
            {
                "cpu_usage_percent": [45.0] * len(timestamps),
                "cpu_max_core_percent": [96.0] * len(timestamps),
                "gpu_usage_percent": [94.0] * len(timestamps),
            },
        )

        result = evaluate_r6(session)
        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(result["findings"], [])

    def test_r6_promotes_confidence_to_medium_with_frame_stutters(self):
        timestamps = list(range(0, 12_501, 250))
        frame_ts = list(range(0, 12_500, 16))
        frametimes = [16.0] * len(frame_ts)
        frametimes[100] = 55.0
        frametimes[200] = 60.0
        frametimes[300] = 58.0

        session = Session(
            session_id="r6-frames",
            session_dir=Path("r6-frames"),
            samples_path=Path("r6-frames/samples.csv"),
            timestamps_ms=timestamps,
            metrics={
                "cpu_usage_percent": [30.0] * len(timestamps),
                "cpu_max_core_percent": [95.0] * len(timestamps),
                "gpu_usage_percent": [58.0] * len(timestamps),
            },
            metadata=None,
            events=[],
            frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=frametimes),
        )

        result = evaluate_r6(session)
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["confidence"], "medium")
        self.assertGreaterEqual(result["findings"][0]["evidence"]["window_stutters"], 3)

    def test_compare_groups_replaces_missing_per_core_limit_with_system_wide_caveat(self):
        timestamps = list(range(0, 305_001, 1000))
        meta = {
            "target_process": {"name": "Game.exe", "steam_app_id": "12345"},
            "system": {"distro": "Fedora", "kernel": "6.12"},
            "gpu": {"driver_version": "570.00"},
        }
        sess_a = Session(
            session_id="sess-a",
            session_dir=Path("/tmp/sess-a"),
            samples_path=Path("/tmp/sess-a/samples.csv"),
            timestamps_ms=timestamps,
            metrics={
                "cpu_usage_percent": [32.0] * len(timestamps),
                "cpu_max_core_percent": [91.0] * len(timestamps),
                "gpu_usage_percent": [70.0] * len(timestamps),
            },
            metadata=meta,
            events=[],
            tags={"variant": "a"},
        )
        sess_b = Session(
            session_id="sess-b",
            session_dir=Path("/tmp/sess-b"),
            samples_path=Path("/tmp/sess-b/samples.csv"),
            timestamps_ms=timestamps,
            metrics={
                "cpu_usage_percent": [30.0] * len(timestamps),
                "cpu_max_core_percent": [84.0] * len(timestamps),
                "gpu_usage_percent": [75.0] * len(timestamps),
            },
            metadata=meta,
            events=[],
            tags={"variant": "b"},
        )

        comp = compare_groups([sess_a], [sess_b], mode="pair")
        self.assertFalse(
            any("Per-core CPU usage is not collected" in lim for lim in comp["limits"])
        )
        self.assertTrue(
            any("system-wide (/proc/stat), not per-process" in lim for lim in comp["limits"])
        )


class EngineSelfOverheadMarkdownTests(unittest.TestCase):
    def test_render_markdown_includes_engine_self_overhead_and_write_timing(self):
        timestamps = list(range(0, 10_001, 250))
        session = make_session(
            timestamps,
            {
                "cpu_usage_percent": [10.0] * len(timestamps),
            },
        )
        report = analyze_session(session)
        meta = {
            "engine_self_overhead": {
                "user_cpu_ms": 12.34,
                "system_cpu_ms": 45.66,
                "total_cpu_ms": 58.0,
                "cpu_percent_of_wall": 0.097,
                "rss_mb": 31.25,
                "peak_rss_mb": None,
            },
            "write_timing": {
                "write_count": 240,
                "total_duration_us": 13_680.0,
                "avg_duration_us": 57.0,
                "max_duration_us": 210.4,
            },
        }

        markdown = _render_markdown(report, metadata=meta)
        self.assertIn("### Engine self-overhead", markdown)
        self.assertIn(
            "- Engine CPU: `0.097%` of wall time (`58.00 ms` total: user `12.34 ms`, sys `45.66 ms`)",
            markdown,
        )
        self.assertIn("- Engine RAM: RSS `31.25 MB`, peak RSS `N/D`", markdown)
        self.assertIn(
            "- CSV write+flush (`240` writes): avg `57.0 us`, max `210.4 us`, total `13.680 ms`",
            markdown,
        )

    def test_render_markdown_omits_self_overhead_section_for_legacy_metadata(self):
        timestamps = list(range(0, 10_001, 250))
        session = make_session(timestamps, {"cpu_usage_percent": [10.0] * len(timestamps)})
        report = analyze_session(session)

        self.assertNotIn("### Engine self-overhead", _render_markdown(report))
        self.assertNotIn("### Engine self-overhead", _render_markdown(report, metadata={}))
        self.assertNotIn(
            "### Engine self-overhead",
            _render_markdown(
                report,
                metadata={"engine_self_overhead": None, "write_timing": None},
            ),
        )

    def test_cli_writes_engine_self_overhead_into_analysis_md_without_changing_json_schema(self):
        with TemporaryDirectory() as tmpdir:
            session_dir = Path(tmpdir) / "session_20261220_020000"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent\n1000,12.5\n1250,15.0\n",
                encoding="utf-8",
            )
            metadata = {
                "schema_version": 1,
                "engine_version": "0.2.0",
                "session_id": "session_20261220_020000",
                "started_at_ms": 1000,
                "ended_at_ms": 1250,
                "duration_ms": 250,
                "sample_interval_ms": 250,
                "samples_collected": 2,
                "engine_self_overhead": {
                    "user_cpu_ms": 1.5,
                    "system_cpu_ms": 8.25,
                    "total_cpu_ms": 9.75,
                    "cpu_percent_of_wall": 0.163,
                    "rss_mb": 28.4,
                    "peak_rss_mb": 42.1,
                },
                "write_timing": {
                    "write_count": 2,
                    "total_duration_us": 110.0,
                    "avg_duration_us": 55.0,
                    "max_duration_us": 62.3,
                },
            }
            (session_dir / "metadata.json").write_text(
                json.dumps(metadata, indent=2),
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()):
                main([str(session_dir)])

            analysis_md = (session_dir / "analysis.md").read_text(encoding="utf-8")
            self.assertIn("### Engine self-overhead", analysis_md)
            self.assertIn("`0.163%` of wall time", analysis_md)
            self.assertIn("RSS `28.40 MB`, peak RSS `42.10 MB`", analysis_md)
            self.assertIn("CSV write+flush (`2` writes): avg `55.0 us`, max `62.3 us`, total `0.110 ms`", analysis_md)

            analysis_json = json.loads((session_dir / "analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(analysis_json["schema_version"], 1)
            self.assertNotIn("engine_self_overhead", analysis_json)
            self.assertNotIn("write_timing", analysis_json)


class R7SystemMemoryPressureTests(unittest.TestCase):
    def test_r7_stays_low_when_swap_is_idle_without_active_growth(self):
        timestamps = list(range(0, 12_501, 250))
        session = make_session(
            timestamps,
            {
                "ram_used_percent": [93.0] * len(timestamps),
                "swap_used_mb": [512.0] * len(timestamps),
            },
        )

        result = evaluate_r7(session)
        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(len(result["findings"]), 1)
        r7 = result["findings"][0]
        self.assertEqual(r7["confidence"], "low")
        self.assertAlmostEqual(r7["evidence"]["swap_used_mb"]["net_gain_mb"], 0.0)

    def test_r7_promotes_to_medium_on_active_swap_growth_and_renders_markdown(self):
        timestamps = list(range(0, 12_501, 250))
        n = len(timestamps)
        swap_vals = [500.0 + (120.0 * i) / (n - 1) for i in range(n)]
        session = make_session(
            timestamps,
            {
                "ram_used_percent": [94.0] * n,
                "swap_used_mb": swap_vals,
            },
        )

        report = analyze_session(session)
        json.dumps(report, allow_nan=False)
        r7_findings = [f for f in report["findings"] if f["rule"] == "R7"]
        self.assertEqual(len(r7_findings), 1)
        r7 = r7_findings[0]
        self.assertEqual(r7["confidence"], "medium")
        self.assertAlmostEqual(r7["evidence"]["swap_used_mb"]["net_gain_mb"], 120.0)

        md = _render_markdown(report)
        self.assertIn("### R7: Possible system RAM / swap pressure", md)
        self.assertIn("Swap used `500` -> `620` MB (net `+120` MB, max `620` MB)", md)

    def test_r7_evaluates_legacy_session_without_swap_and_promotes_on_frame_stutters(self):
        timestamps = list(range(0, 12_501, 250))
        frame_ts = list(range(0, 12_500, 16))
        frametimes = [16.0] * len(frame_ts)
        frametimes[50] = 55.0
        frametimes[150] = 60.0
        frametimes[250] = 58.0

        session = Session(
            session_id="r7-legacy-frames",
            session_dir=Path("r7-legacy-frames"),
            samples_path=Path("r7-legacy-frames/samples.csv"),
            timestamps_ms=timestamps,
            metrics={"ram_used_percent": [92.5] * len(timestamps)},
            metadata=None,
            events=[],
            frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=frametimes),
        )

        result = evaluate_r7(session)
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["confidence"], "medium")
        self.assertNotIn("swap_used_mb", result["findings"][0]["evidence"])



