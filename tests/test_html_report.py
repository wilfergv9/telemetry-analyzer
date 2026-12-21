import contextlib
import io
import json
import math
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.analyze_session import main as analyze_main
from tools.html_report import (
    DEFAULT_FRAME_BINS,
    DEFAULT_MAX_SAMPLE_POINTS,
    DEFAULT_SAMPLE_BUCKETS,
    build_html_payload,
    default_html_output_path,
    main as html_main,
    render_html_report,
)
from tools.session_io import FrameSeries, Session, SessionEvent


def _extract_embedded_json(html_text: str) -> dict:
    match = re.search(
        r'<script id="telemetry-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("Embedded telemetry-data script tag not found in HTML output.")
    return json.loads(match.group(1))


class HtmlReportTests(unittest.TestCase):
    def test_renders_complete_14_col_session_with_frames_events_and_findings(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_20261211_120000"
            session_dir.mkdir()

            rows = [
                "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
                "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,vram_used_mb,"
                "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons"
            ]
            start_ms = 1_700_000_000_000
            for i in range(60):
                ts = start_ms + i * 500
                rows.append(
                    f"{ts},35.0,68.0,8000,33.5,24,1200.0,98.0,85.0,4200,70.0,74.5,"
                    f"{1800 - i},32"
                )
            (session_dir / "samples.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

            # Include 1500 valid frames (covering stutters) + 1 impossible 120_000 ms outlier + 1 pre-session frame
            frame_lines = ["timestamp_ms,frametime_ms", f"{start_ms - 500},99.0"]
            for i in range(1500):
                ft = 45.0 if i in (100, 101, 102) else 10.0
                frame_lines.append(f"{start_ms + i * 18},{ft}")
            frame_lines.append(f"{start_ms + 28_000},120000.0")
            (session_dir / "frames.csv").write_text("\n".join(frame_lines) + "\n", encoding="utf-8")

            (session_dir / "events.csv").write_text(
                f"timestamp_ms,event,details\n{start_ms + 29_500},process_exit,pid=42 exit_code=0\n",
                encoding="utf-8",
            )
            (session_dir / "tags.json").write_text(
                json.dumps({"preset": "high", "dlss": "quality"}),
                encoding="utf-8",
            )
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "engine_version": "0.2.0",
                        "session_id": "session_20261211_120000",
                        "started_at_ms": start_ms,
                        "ended_at_ms": start_ms + 29_500,
                        "duration_ms": 29_500,
                        "stop_reason": "process_exit",
                        "sample_interval_ms": 500,
                        "samples_collected": 60,
                        "system": {"cpu_model": "Test CPU", "ram_total_mb": 24000, "kernel": "6.11", "distro": "Fedora"},
                        "gpu": {"vendor": "nvidia", "name": "RTX Test", "driver_version": "565.77", "vram_total_mb": 6144},
                        "target_process": {
                            "pid": 42,
                            "name": "Game.exe",
                            "exited": True,
                            "steam_app_id": "1245620",
                            "compat_tool": "GE-Proton11",
                            "launch_mode": "wrapper",
                            "exit_code": 0,
                            "exit_signal": None,
                        },
                    }
                ),
                encoding="utf-8",
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = html_main([str(session_dir)])
            self.assertEqual(rc, 0)

            report_path = session_dir / "report.html"
            self.assertTrue(report_path.is_file())
            self.assertIn(str(report_path), stdout.getvalue())

            html_text = report_path.read_text(encoding="utf-8")
            self.assertTrue(html_text.startswith("<!DOCTYPE html>"))
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            self.assertNotIn("innerHTML", html_text)

            payload = _extract_embedded_json(html_text)
            self.assertEqual(payload["engine_version"], "0.2.0")
            self.assertEqual(payload["rules_version"], "1.4")
            self.assertEqual(payload["identity"]["game_id"], "steam:1245620")
            self.assertIn("gpu_clock_mhz", payload["overview"]["metrics"])
            self.assertNotIn("gpu_throttle_reasons", payload["overview"]["metrics"])
            self.assertEqual(len(payload["samples"]["throttle_reasons"]), 60)
            self.assertEqual(payload["overview"]["frames"]["frame_count"], 1500)
            self.assertEqual(payload["overview"]["frames"]["dropped_anomalous_frames"], 1)
            self.assertIsNotNone(payload["frames_series"])
            self.assertLessEqual(payload["frames_series"]["bin_count"], DEFAULT_FRAME_BINS)
            self.assertEqual(sum(payload["frames_series"]["frame_count"]), 1500)
            self.assertEqual(sum(payload["frames_series"]["stutter_count"]), 3)
            self.assertEqual(payload["pre_exit_summary"]["exit_code"], 0)
            self.assertEqual(len(payload["events"]), 1)
            self.assertTrue(any(f["rule"] == "R1" and f["confidence"] == "medium" for f in payload["findings"]))
            self.assertTrue(any(f["rule"] == "R3b" and f["confidence"] == "medium" for f in payload["findings"]))

            custom_out = Path(temp_dir) / "custom" / "my_report.html"
            with contextlib.redirect_stdout(io.StringIO()):
                rc_custom = html_main([str(session_dir), "-o", str(custom_out)])
            self.assertEqual(rc_custom, 0)
            self.assertTrue(custom_out.is_file())

    def test_handles_legacy_12_col_session_without_frames_metadata_or_findings_and_preserves_nan_gaps(self):
        with TemporaryDirectory() as temp_dir:
            legacy_csv = Path(temp_dir) / "session_20261203_120000.csv"
            legacy_csv.write_text(
                "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
                "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,"
                "vram_used_mb,vram_used_percent,gpu_power_watts\n"
                "0,,55.0,8000,33.0,,,25.0,50.0,400,6.5,12.0\n"
                "1000,14.5,N/D,8010,33.1,,,26.0,51.0,405,6.6,12.5\n",
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()):
                rc = html_main([str(legacy_csv)])
            self.assertEqual(rc, 0)

            out_path = Path(temp_dir) / "session_20261203_120000_report.html"
            self.assertTrue(out_path.is_file())
            payload = _extract_embedded_json(out_path.read_text(encoding="utf-8"))

            self.assertIsNone(payload["frames_series"])
            self.assertIsNone(payload["overview"]["frames"])
            self.assertEqual(payload["findings"], [])
            self.assertIsNone(payload["pre_exit_summary"])
            self.assertEqual(payload["samples"]["throttle_reasons"], [])
            self.assertNotIn("gpu_clock_mhz", payload["samples"]["metrics"])
            # Missing / N/D fields stay null rather than becoming 0
            self.assertIsNone(payload["samples"]["metrics"]["cpu_usage_percent"][0])
            self.assertEqual(payload["samples"]["metrics"]["cpu_usage_percent"][1], 14.5)
            self.assertIsNone(payload["samples"]["metrics"]["cpu_temp_celsius"][1])
            self.assertNotIn("process_threads", payload["samples"]["metrics"])

    def test_downsamples_large_sample_streams_while_preserving_nan_gaps_and_throttle_bits(self):
        total = DEFAULT_MAX_SAMPLE_POINTS + 600
        timestamps = [i * 250 for i in range(total)]
        cpu = [float(i % 80) for i in range(total)]
        throttle = [0.0 for _ in range(total)]
        # Make an entire middle slice NaN for CPU so at least one bucket remains None
        for i in range(total // 2 - 20, total // 2 + 20):
            cpu[i] = math.nan
        # Inject one thermal throttle sample in one bucket -> OR must preserve bit 0x20
        throttle[123] = 36.0

        session = Session(
            session_id="large_session",
            session_dir=Path("large_session"),
            samples_path=Path("large_session/samples.csv"),
            timestamps_ms=timestamps,
            metrics={"cpu_usage_percent": cpu, "gpu_throttle_reasons": throttle},
            metadata=None,
            events=[],
        )

        payload = build_html_payload(session)
        samples = payload["samples"]
        self.assertTrue(samples["downsampled"])
        self.assertEqual(samples["raw_count"], total)
        self.assertEqual(samples["point_count"], DEFAULT_SAMPLE_BUCKETS)
        self.assertTrue(any(v is None for v in samples["metrics"]["cpu_usage_percent"]))
        self.assertTrue(
            any(bits is not None and (bits & 0x20) != 0 for bits in samples["throttle_reasons"])
        )

    def test_escapes_script_breakouts_and_html_characters_safely(self):
        evil_name = '</script><script>alert("xss")</script><img src=x onerror=alert(1)>'
        evil_tag = 'preset=<high>&"ultra"</script>'
        evil_detail = "pid=99 arg=--cmd='</script><!--"

        session = Session(
            session_id="xss_<test>",
            session_dir=Path("xss_session"),
            samples_path=Path("xss_session/samples.csv"),
            timestamps_ms=[0, 1000],
            metrics={"cpu_usage_percent": [10.0, 20.0]},
            metadata={
                "schema_version": 1,
                "target_process": {"pid": 99, "name": evil_name},
            },
            events=[SessionEvent(1000, "process_exit", evil_detail)],
            tags={"notes": evil_tag},
            frames=FrameSeries([0, 500], [16.0, 16.0]),
        )

        html_text = render_html_report(session)
        self.assertIn("<title>Telemetry Report — xss_&lt;test&gt;</title>", html_text)
        # Only the data JSON script tag and the single viewer script tag may exist
        self.assertEqual(len(re.findall(r"<script\b", html_text, re.IGNORECASE)), 2)
        self.assertNotIn("</script><script>", html_text)
        self.assertNotIn("<img src=x", html_text)

        payload = _extract_embedded_json(html_text)
        self.assertEqual(payload["metadata"]["target_process"]["name"], evil_name)
        self.assertEqual(payload["tags"]["notes"], evil_tag)
        self.assertEqual(payload["events"][0]["details"], evil_detail)

    def test_analyze_session_html_flag_and_default_path(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_cli_html"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent\n0,10.0\n1000,20.0\n",
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()):
                analyze_main([str(session_dir), "--no-write", "--html"])
            self.assertFalse((session_dir / "report.html").exists())

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                analyze_main([str(session_dir), "--html"])
            self.assertTrue((session_dir / "analysis.json").is_file())
            self.assertTrue((session_dir / "analysis.md").is_file())
            self.assertTrue((session_dir / "report.html").is_file())
            self.assertIn("report.html", stdout.getvalue())

            legacy = Session(
                session_id="legacy",
                session_dir=Path(temp_dir),
                samples_path=Path(temp_dir) / "legacy.csv",
                timestamps_ms=[0],
                metrics={},
                metadata=None,
                events=[],
            )
            self.assertEqual(default_html_output_path(legacy), Path(temp_dir) / "legacy_report.html")

    def test_polish_payload_catalog_expected_step_nvml_summary_and_ui_controls(self):
        total = DEFAULT_MAX_SAMPLE_POINTS + 100
        timestamps = [i * 250 for i in range(total)]
        throttle = [0.0 for _ in range(total)]
        # Inject exact raw NVML bits: 2 thermal (0x20 + 0x40), 10 power cap (0x04), 1 unknown bit (0x8000)
        throttle[10] = float(0x20)
        throttle[20] = float(0x40 | 0x04)
        for idx in range(30, 39):
            throttle[idx] = float(0x04)
        throttle[40] = float(0x8000)

        session = Session(
            session_id="polish_test",
            session_dir=Path("polish_test"),
            samples_path=Path("polish_test/samples.csv"),
            timestamps_ms=timestamps,
            metrics={
                "cpu_usage_percent": [40.0] * total,
                "gpu_throttle_reasons": throttle,
            },
            metadata={
                "schema_version": 1,
                "sample_interval_ms": 250,
                "write_timing": {"write_count": total, "total_duration_us": 1000.0, "avg_duration_us": 0.4, "max_duration_us": 10.0},
                "engine_self_overhead": {"user_cpu_ms": 10.0, "system_cpu_ms": 5.0, "total_cpu_ms": 15.0, "cpu_percent_of_wall": 0.05, "rss_mb": 4.2, "peak_rss_mb": 5.0},
            },
            events=[],
        )

        html_text = render_html_report(session)
        self.assertNotIn("http://", html_text)
        self.assertNotIn("https://", html_text)
        self.assertNotIn("innerHTML", html_text)
        self.assertEqual(len(re.findall(r"<script\b", html_text, re.IGNORECASE)), 2)

        # Verify UI features exist in rendered HTML template
        self.assertIn("series-toggle", html_text)
        self.assertIn("drawGapOverlays", html_text)
        self.assertIn("collectGaps", html_text)
        self.assertIn("Export All PNG", html_text)
        self.assertIn("toDataURL(\"image/png\")", html_text)
        self.assertIn("SwThermal (0x20)", html_text)
        self.assertIn("HwThermal (0x40)", html_text)
        self.assertIn("PowerCap (0x04/0x80)", html_text)
        self.assertIn("HwSlowdown (0x08)", html_text)
        self.assertIn("Idle/Clock (0x01/0x02/0x400)", html_text)

        payload = _extract_embedded_json(html_text)
        catalog = payload["metric_catalog"]
        self.assertEqual(catalog["cpu_usage_percent"]["source"], "/proc/stat")
        self.assertEqual(catalog["cpu_max_core_percent"]["source"], "/proc/stat (per-core)")
        self.assertEqual(catalog["cpu_temp_celsius"]["source"], "hwmon (coretemp/k10temp)")
        self.assertEqual(catalog["ram_used_mb"]["source"], "/proc/meminfo")
        self.assertEqual(catalog["swap_used_mb"]["source"], "/proc/meminfo")
        self.assertEqual(catalog["process_rss_mb"]["source"], "/proc/<pid>/status")
        self.assertEqual(catalog["gpu_clock_mhz"]["source"], "NVML / DRM sysfs")
        self.assertEqual(catalog["fps"]["source"], "frames.csv (MangoHud)")
        self.assertEqual(catalog["gpu_clock_mhz"]["unit"], "MHz")
        self.assertGreater(payload["samples"]["expected_step_s"], 0.0)

        # nvml_summary reflects EXACT raw counts before downsampling
        summary = payload["nvml_summary"]
        self.assertIsNotNone(summary)
        self.assertEqual(summary["valid_samples"], total)
        self.assertEqual(summary["thermal_samples"], 2)
        self.assertEqual(summary["any_nonzero_samples"], 12)
        by_name = {entry["name"]: entry for entry in summary["reasons"]}
        self.assertEqual(by_name["SwThermalSlowdown"]["sample_count"], 1)
        self.assertEqual(by_name["HwThermalSlowdown"]["sample_count"], 1)
        self.assertEqual(by_name["SwPowerCap"]["sample_count"], 10)
        self.assertEqual(by_name["Other"]["sample_count"], 1)

        # Legacy session without gpu_throttle_reasons yields nvml_summary None
        legacy = Session(
            session_id="legacy_no_nvml",
            session_dir=Path("legacy_no_nvml"),
            samples_path=Path("legacy_no_nvml/samples.csv"),
            timestamps_ms=[0, 250, 500],
            metrics={"cpu_usage_percent": [10.0, 20.0, 30.0]},
            metadata=None,
            events=[],
        )
        legacy_payload = build_html_payload(legacy)
        self.assertIsNone(legacy_payload["nvml_summary"])
        self.assertAlmostEqual(legacy_payload["samples"]["expected_step_s"], 0.25)


if __name__ == "__main__":
    unittest.main()
