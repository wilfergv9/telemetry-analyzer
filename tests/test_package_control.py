import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.compare_sessions import main as compare_main
from tools.comparison import compare_groups, discover_sessions, group_sessions_by_config, group_sessions_by_game
from tools.package_control import main as package_main
from tools.session_io import game_id, load_session


def _write_mangohud_csv(
    path: Path,
    *,
    start_ms: int,
    frametimes_ms: list[float],
) -> Path:
    lines = [
        "os,cpu,gpu,ram,kernel,driver,cpuscheduler",
        "Fedora Linux 45,Intel,NVIDIA,24000,7.3.8,620.73.04,eevdf",
        "fps,frametime,cpu_load,elapsed",
    ]
    elapsed_ns = 1_000_000_000
    total_ms = 0.0
    for idx, ft in enumerate(frametimes_ms):
        if idx > 0:
            step = ft if ft > 0 and ft < 10_000 else 16.0
            elapsed_ns += round(step * 1_000_000)
            total_ms += step
        lines.append(f"60.0,{ft},15.0,{elapsed_ns}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    mtime_sec = (start_ms + total_ms) / 1000.0
    os.utime(path, (mtime_sec, mtime_sec))
    return path


def _write_group_b_session(
    sessions_dir: Path,
    folder_name: str,
    *,
    start_ms: int,
    duration_ms: int = 180_000,
    fps_ft: float = 10.0,
) -> Path:
    session_dir = sessions_dir / folder_name
    session_dir.mkdir(parents=True, exist_ok=True)
    rows = ["timestamp_ms,cpu_usage_percent,gpu_usage_percent"]
    for i in range(25):
        ts = start_ms + (duration_ms * i) // 24
        rows.append(f"{ts},25.0,92.0")
    (session_dir / "samples.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (session_dir / "metadata.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "engine_version": "0.2.0",
                "session_id": folder_name,
                "started_at_ms": start_ms,
                "ended_at_ms": start_ms + duration_ms,
                "duration_ms": duration_ms,
                "stop_reason": "process_exit",
                "system": {
                    "cpu_model": "12th Gen Intel(R) Core(TM) i5-12450HX",
                    "ram_total_mb": 23723,
                    "kernel": "7.3.8-300.fc45.x86_64",
                    "distro": "Fedora Linux 45",
                },
                "gpu": {
                    "vendor": "nvidia",
                    "name": "RTX 3050",
                    "driver_version": "620.73.04",
                    "vram_total_mb": 6144,
                },
                "target_process": {
                    "pid": 1234,
                    "name": "Game.exe",
                    "exited": True,
                    "steam_app_id": "21980",
                    "compat_tool": "GE-Proton11-17-x86_64",
                    "launch_mode": "wrapper",
                    "exit_code": 0,
                    "exit_signal": None,
                },
            }
        ),
        encoding="utf-8",
    )
    (session_dir / "tags.json").write_text(
        json.dumps({"engine": "on", "preset": "high"}),
        encoding="utf-8",
    )
    frame_lines = ["timestamp_ms,frametime_ms"]
    for i in range(120):
        frame_lines.append(f"{start_ms + i * 1000},{fps_ft}")
    (session_dir / "frames.csv").write_text("\n".join(frame_lines) + "\n", encoding="utf-8")
    return session_dir


class PackageControlTests(unittest.TestCase):
    def test_packages_control_sessions_and_compares_3v3_cleanly_with_single_diff(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            exp_dir = root / "sessions_overhead"
            mh_dir = root / "mh_logs"
            mh_dir.mkdir()

            base_ms = 1_797_000_000_000
            ref_b1 = _write_group_b_session(exp_dir, "session_20261212_100500", start_ms=base_ms + 300_000)
            _write_group_b_session(exp_dir, "session_20261212_101500", start_ms=base_ms + 900_000)
            _write_group_b_session(exp_dir, "session_20261212_102500", start_ms=base_ms + 1_500_000)

            for idx, offset in enumerate((0, 600_000, 1_200_000), start=1):
                mh_log = _write_mangohud_csv(
                    mh_dir / f"Game_A{idx}.csv",
                    start_ms=base_ms + offset,
                    frametimes_ms=[10.0] * 120 + ([120_000.0] if idx == 1 else []),
                )
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = package_main(
                        [
                            str(ref_b1),
                            str(mh_log),
                            "--sessions-dir",
                            str(exp_dir),
                        ]
                    )
                self.assertEqual(rc, 0)
                if idx == 1:
                    self.assertIn("dropped 1 anomalous frames", stdout.getvalue())

            discovered = discover_sessions(exp_dir)
            self.assertEqual(len(discovered), 6)
            by_game = group_sessions_by_game(discovered)
            self.assertEqual(list(by_game.keys()), ["steam:21980"])

            configs = group_sessions_by_config(by_game["steam:21980"])
            self.assertEqual(len(configs), 2)
            # First group is A (engine=off, earliest), second is B (engine=on)
            self.assertEqual(len(configs[0][1]), 3)
            self.assertEqual(len(configs[1][1]), 3)

            report = compare_groups(
                configs[0][1], configs[1][1], mode="configs", include_short=True
            )
            self.assertEqual(report["evidence_level"], "reduced_sample")
            self.assertEqual(report["context_status"], "different")
            self.assertEqual(
                report["context_diff"],
                [{"field": "tag.engine", "a": "off", "b": "on"}],
            )
            self.assertEqual(report["context_details"]["confounder_count"], 1)
            self.assertFalse(report["context_details"]["multiple_confounders"])

            by_key = {(row["metric"], row["stat"]): row for row in report["metric_diffs"]}
            self.assertEqual(by_key[("frames", "fps_avg")]["a"]["count"], 3)
            self.assertEqual(by_key[("frames", "fps_avg")]["b"]["count"], 3)
            self.assertEqual(by_key[("frames", "fps_avg")]["verdict"], "within_spread")
            self.assertAlmostEqual(by_key[("frames", "fps_avg")]["abs_diff"], 0.0)
            self.assertEqual(by_key[("gpu_usage_percent", "p50")]["verdict"], "insufficient_data")

            # Verify CLI --game --include-short --no-write runs cleanly
            cli_out = io.StringIO()
            with contextlib.redirect_stdout(cli_out):
                cli_rc = compare_main(
                    [
                        "--game",
                        "steam:21980",
                        "--sessions-dir",
                        str(exp_dir),
                        "--include-short",
                        "--no-write",
                    ]
                )
            self.assertEqual(cli_rc, 0)
            cli_report = json.loads(cli_out.getvalue())
            self.assertEqual(cli_report["context_diff"], [{"field": "tag.engine", "a": "off", "b": "on"}])

    def test_validates_summary_rejection_bad_name_and_missing_files(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            exp_dir = root / "exp"
            ref_b = _write_group_b_session(exp_dir, "session_ref", start_ms=1_700_000_000_000)
            summary_csv = root / "Game_summary.csv"
            summary_csv.write_text("bad\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                package_main([str(ref_b), str(summary_csv), "--sessions-dir", str(exp_dir)])

            valid_csv = _write_mangohud_csv(
                root / "Game_valid.csv",
                start_ms=1_700_000_000_000,
                frametimes_ms=[16.0, 16.0],
            )
            with self.assertRaises(SystemExit):
                package_main(
                    [str(ref_b), str(valid_csv), "--sessions-dir", str(exp_dir), "--name", "bad_prefix"]
                )

            with contextlib.redirect_stdout(io.StringIO()):
                rc = package_main(
                    [
                        str(ref_b),
                        str(valid_csv),
                        "--sessions-dir",
                        str(exp_dir),
                        "--name",
                        "session_A1",
                        "--tag",
                        "notes=run A1",
                    ]
                )
            self.assertEqual(rc, 0)
            loaded = load_session(exp_dir / "session_A1", sessions_dir=exp_dir)
            self.assertEqual(game_id(loaded), game_id(load_session(ref_b)))
            self.assertEqual(loaded.tags["engine"], "off")
            self.assertEqual(loaded.tags["notes"], "run A1")


if __name__ == "__main__":
    unittest.main()
