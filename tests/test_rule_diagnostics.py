import contextlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from tools.analyze_session import main
from tools.diagnostics import analyze_session, evaluate_r1, evaluate_r5
from tools.session_io import Session, SessionEvent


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
    def test_analyze_session_evaluates_first_pass_rules_and_marks_r4_deferred(self):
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
                "not_implemented",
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

        self.assertEqual(result["rule_status"]["status"], "evaluated")
        self.assertEqual(result["findings"][0]["evidence"]["min"], 94.0)

    def test_short_valid_span_is_insufficient_data(self):
        session = make_session([0, 5000], {"gpu_usage_percent": [99.0, 99.0]})

        result = evaluate_r1(session)

        self.assertEqual(result["rule_status"]["status"], "insufficient_data")
        self.assertEqual(result["findings"], [])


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
        self.assertEqual(report["rule_status"][4]["status"], "not_implemented")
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
