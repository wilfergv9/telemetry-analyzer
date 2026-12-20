import contextlib
import io
import json
import math
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.compare_sessions import main as compare_main
from tools.comparison import compare_groups
from tools.html_comparison import (
    main as html_cmp_main,
    render_comparison_html,
)
from tools.session_io import FrameSeries, Session


def _extract_comparison_json(html_text: str) -> dict:
    match = re.search(
        r'<script id="comparison-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("Embedded comparison-data script tag not found in HTML output.")
    return json.loads(match.group(1))


def _write_full_session(
    root: Path,
    folder_name: str,
    *,
    start_ms: int,
    duration_ms: int = 310_000,
    step_ms: int = 5_000,
    gpu_usage: float = 96.0,
    gpu_temp: float = 85.0,
    cpu_usage: float = 35.0,
    cpu_max_core: float = 92.0,
    ft_ms: float = 12.0,
    tags: dict[str, str] | None = None,
    compat_tool: str = "GE-Proton11-17",
    steam_app_id: str = "3240220",
    with_frames: bool = True,
    throttle_val: int = 32,
) -> Path:
    session_dir = root / folder_name
    session_dir.mkdir(parents=True, exist_ok=True)
    header = (
        "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
        "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,vram_used_mb,"
        "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons,cpu_max_core_percent"
    )
    rows = [header]
    t = start_ms
    while t <= start_ms + duration_ms:
        rows.append(
            f"{t},{cpu_usage},72.0,12000,50.5,32,3200.0,{gpu_usage},{gpu_temp},3800,62.0,55.0,"
            f"1650,{throttle_val},{cpu_max_core}"
        )
        t += step_ms
    (session_dir / "samples.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    if with_frames:
        frame_lines = ["timestamp_ms,frametime_ms"]
        f_count = max(120, duration_ms // 1000)
        for i in range(f_count):
            ft = 48.0 if i in (10, 20, 30) else ft_ms
            frame_lines.append(f"{start_ms + i * 1000},{ft}")
        (session_dir / "frames.csv").write_text("\n".join(frame_lines) + "\n", encoding="utf-8")

    meta = {
        "schema_version": 1,
        "engine_version": "0.2.0",
        "session_id": folder_name,
        "started_at_ms": start_ms,
        "ended_at_ms": start_ms + duration_ms,
        "duration_ms": duration_ms,
        "stop_reason": "process_exit",
        "sample_interval_ms": step_ms,
        "samples_collected": len(rows) - 1,
        "system": {
            "cpu_model": "Test CPU",
            "ram_total_mb": 24000,
            "kernel": "7.3.9",
            "distro": "Fedora Linux 45",
        },
        "gpu": {
            "vendor": "nvidia",
            "name": "RTX Test",
            "driver_version": "620.85.02",
            "vram_total_mb": 6144,
        },
        "target_process": {
            "pid": 100,
            "name": "Game.exe",
            "exited": True,
            "steam_app_id": steam_app_id,
            "compat_tool": compat_tool,
            "launch_mode": "wrapper",
            "exit_code": 0,
            "exit_signal": None,
        },
        "write_timing": {
            "write_count": len(rows) - 1,
            "total_duration_us": 2000.0,
            "avg_duration_us": 32.0,
            "max_duration_us": 85.0,
        },
        "engine_self_overhead": {
            "user_cpu_ms": 18.0,
            "system_cpu_ms": 42.0,
            "total_cpu_ms": 60.0,
            "cpu_percent_of_wall": 0.34,
            "rss_mb": 31.6,
            "peak_rss_mb": 31.1,
        },
    }
    (session_dir / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if tags:
        (session_dir / "tags.json").write_text(json.dumps(tags), encoding="utf-8")
    return session_dir


class HtmlComparisonTests(unittest.TestCase):
    def test_standalone_cli_renders_15_col_pair_with_security_invariants(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_ms = 1_797_000_000_000
            dir_a = _write_full_session(
                root,
                "session_a",
                start_ms=base_ms,
                ft_ms=14.0,
                tags={"dlss": "off"},
            )
            dir_b = _write_full_session(
                root,
                "session_b",
                start_ms=base_ms + 600_000,
                ft_ms=10.0,
                gpu_usage=70.0,
                gpu_temp=72.0,
                tags={"dlss": "quality"},
            )

            custom_out = root / "out" / "compare.html"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = html_cmp_main([str(dir_a), str(dir_b), "-o", str(custom_out)])
            self.assertEqual(rc, 0)
            self.assertTrue(custom_out.is_file())
            self.assertIn(str(custom_out), stdout.getvalue())

            html_text = custom_out.read_text(encoding="utf-8")
            self.assertTrue(html_text.startswith("<!DOCTYPE html>"))
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            self.assertNotIn("innerHTML", html_text)
            self.assertEqual(len(re.findall(r"<script\b", html_text, re.IGNORECASE)), 2)

            payload = _extract_comparison_json(html_text)
            self.assertEqual(payload["mode"], "pair")
            self.assertEqual(payload["game_id"], "steam:3240220")
            self.assertEqual(len(payload["sessions_a"]), 1)
            self.assertEqual(len(payload["sessions_b"]), 1)
            self.assertIn("metric_catalog", payload)
            self.assertIn("cpu_max_core_percent", payload["metric_catalog"])
            self.assertTrue(any(d["metric"] == "frames" for d in payload["metric_diffs"]))
            self.assertFalse(
                any(d["metric"] == "gpu_throttle_reasons" for d in payload["metric_diffs"])
            )
            self.assertTrue(any(d["field"] == "tag.dlss" for d in payload["context_diff"]))
            self.assertEqual(payload["sessions_a"][0]["engine_self_overhead"]["rss_mb"], 31.6)
            self.assertTrue(any(f["rule"] == "R1" for f in payload["sessions_a"][0]["findings"]))
            self.assertTrue(any(f["rule"] == "R6" for f in payload["sessions_b"][0]["findings"]))

    def test_handles_legacy_12_col_sessions_without_frames_or_metadata_and_preserves_gaps(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            csv_header = (
                "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
                "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,"
                "vram_used_mb,vram_used_percent,gpu_power_watts\n"
            )
            sess_a_dir = root / "session_legacy_a"
            sess_b_dir = root / "session_legacy_b"
            sess_a_dir.mkdir()
            sess_b_dir.mkdir()
            (sess_a_dir / "samples.csv").write_text(
                csv_header
                + "0,,55.0,8000,33.0,,,25.0,50.0,400,6.5,12.0\n"
                + "310000,20.0,N/D,8010,33.1,,,26.0,51.0,405,6.6,12.5\n",
                encoding="utf-8",
            )
            (sess_b_dir / "samples.csv").write_text(
                csv_header
                + "0,12.0,54.0,8100,34.0,,,28.0,52.0,420,6.8,14.0\n"
                + "310000,22.0,56.0,8120,34.1,,,30.0,53.0,425,6.9,15.0\n",
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()):
                rc = html_cmp_main(
                    [str(sess_a_dir), str(sess_b_dir), "--sessions-dir", str(root)]
                )
            self.assertEqual(rc, 0)
            out_files = list((root / "_comparisons").glob("*.html"))
            self.assertEqual(len(out_files), 1)
            payload = _extract_comparison_json(out_files[0].read_text(encoding="utf-8"))
            self.assertIsNone(payload["sessions_a"][0]["frames_series"])
            self.assertIsNone(payload["sessions_b"][0]["frames_series"])
            self.assertIsNone(payload["sessions_a"][0]["samples"]["metrics"]["cpu_usage_percent"][0])
            self.assertIsNone(payload["sessions_a"][0]["samples"]["metrics"]["cpu_temp_celsius"][1])

    def test_escapes_script_breakouts_and_html_characters(self):
        evil = '</script><script>alert("xss")</script><img src=x onerror=alert(1)>'
        timestamps = [0, 310_000]
        sess_a = Session(
            session_id="a_<evil>",
            session_dir=Path("/tmp/a_evil"),
            samples_path=Path("/tmp/a_evil/samples.csv"),
            timestamps_ms=timestamps,
            metrics={"cpu_usage_percent": [10.0, math.nan]},
            metadata={"target_process": {"name": evil, "steam_app_id": "999"}},
            events=[],
            tags={"notes": evil, "variant": "a"},
            frames=FrameSeries([0, 1000], [16.0, 16.0]),
        )
        sess_b = Session(
            session_id="b_<evil>",
            session_dir=Path("/tmp/b_evil"),
            samples_path=Path("/tmp/b_evil/samples.csv"),
            timestamps_ms=timestamps,
            metrics={"cpu_usage_percent": [15.0, 20.0]},
            metadata={"target_process": {"name": evil, "steam_app_id": "999"}},
            events=[],
            tags={"notes": evil, "variant": "b"},
        )

        report = compare_groups([sess_a], [sess_b], mode="pair")
        html_text = render_comparison_html(report, [sess_a], [sess_b])
        self.assertEqual(len(re.findall(r"<script\b", html_text, re.IGNORECASE)), 2)
        self.assertNotIn("</script><script>", html_text)
        self.assertNotIn("<img src=x", html_text)
        self.assertNotIn("innerHTML", html_text)
        self.assertNotIn("http://", html_text)
        self.assertNotIn("https://", html_text)

        payload = _extract_comparison_json(html_text)
        self.assertEqual(payload["sessions_a"][0]["tags"]["notes"], evil)
        self.assertIsNone(payload["sessions_a"][0]["samples"]["metrics"]["cpu_usage_percent"][1])

    def test_standalone_cli_rejects_short_sessions_without_flag(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_ms = 1_797_000_000_000
            dir_a = _write_full_session(root, "session_short_a", start_ms=base_ms, duration_ms=60_000)
            dir_b = _write_full_session(root, "session_short_b", start_ms=base_ms + 120_000, duration_ms=60_000)

            with self.assertRaises(SystemExit) as ctx:
                with contextlib.redirect_stderr(io.StringIO()):
                    html_cmp_main([str(dir_a), str(dir_b), "--sessions-dir", str(root)])
            self.assertNotEqual(ctx.exception.code, 0)

            with contextlib.redirect_stdout(io.StringIO()):
                rc = html_cmp_main(
                    [str(dir_a), str(dir_b), "--sessions-dir", str(root), "--include-short"]
                )
            self.assertEqual(rc, 0)

    def test_compare_sessions_html_flag_pair_game_no_write_and_baseline_error(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_ms = 1_797_000_000_000
            a1 = _write_full_session(root, "session_a1", start_ms=base_ms, tags={"dlss": "off"})
            _write_full_session(root, "session_a2", start_ms=base_ms + 400_000, tags={"dlss": "off"})
            b1 = _write_full_session(root, "session_b1", start_ms=base_ms + 800_000, ft_ms=9.0, tags={"dlss": "quality"})
            _write_full_session(root, "session_b2", start_ms=base_ms + 1_200_000, ft_ms=9.5, tags={"dlss": "quality"})

            # --no-write --html must not write any files
            no_write_dir = root / "no_write_out"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = compare_main(
                    [str(a1), str(b1), "--sessions-dir", str(root), "--output-dir", str(no_write_dir), "--no-write", "--html"]
                )
            self.assertEqual(rc, 0)
            self.assertFalse(no_write_dir.exists())

            # Pair mode with --html writes matching .json, .md, and .html
            pair_out = root / "pair_out"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = compare_main(
                    [str(a1), str(b1), "--sessions-dir", str(root), "--output-dir", str(pair_out), "--html"]
                )
            self.assertEqual(rc, 0)
            html_files = list(pair_out.glob("*.html"))
            self.assertEqual(len(html_files), 1)
            stem = html_files[0].stem
            self.assertTrue((pair_out / f"{stem}.json").is_file())
            self.assertTrue((pair_out / f"{stem}.md").is_file())
            self.assertIn(str(html_files[0]), stdout.getvalue())

            # --game mode with --html embeds all sessions in both groups (2 vs 2)
            game_out = root / "game_out"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = compare_main(
                    ["--game", "steam:3240220", "--sessions-dir", str(root), "--output-dir", str(game_out), "--html"]
                )
            self.assertEqual(rc, 0)
            game_htmls = list(game_out.glob("*.html"))
            self.assertEqual(len(game_htmls), 1)
            game_payload = _extract_comparison_json(game_htmls[0].read_text(encoding="utf-8"))
            self.assertEqual(game_payload["mode"], "configs")
            self.assertEqual(len(game_payload["sessions_a"]), 2)
            self.assertEqual(len(game_payload["sessions_b"]), 2)

            # --baseline --html must exit with argparse error
            with self.assertRaises(SystemExit) as ctx:
                with contextlib.redirect_stderr(io.StringIO()):
                    compare_main(["--baseline", str(a1), "--sessions-dir", str(root), "--html"])
            self.assertEqual(ctx.exception.code, 2)
