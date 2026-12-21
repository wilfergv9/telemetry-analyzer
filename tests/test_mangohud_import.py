import contextlib
import io
import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.analyze_session import main as analyze_main
from tools.import_mangohud import DEFAULT_MANGOHUD_DIR_ENV, discover_mangohud_csv, main
from tools.session_io import FrameSeries, load_frames, load_session


def _create_session(root: Path, start_ms: int = 1_700_000_000_000, duration_ms: int = 10_000) -> Path:
    session_dir = root / "session_test"
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "samples.csv").write_text(
        f"timestamp_ms,cpu_usage_percent\n{start_ms},20.0\n{start_ms + duration_ms},30.0\n",
        encoding="utf-8",
    )
    (session_dir / "events.csv").write_text(
        f"timestamp_ms,event,details\n{start_ms + duration_ms},process_exit,pid=42\n",
        encoding="utf-8",
    )
    (session_dir / "metadata.json").write_text(
        json.dumps({"schema_version": 1, "session_id": "session_test"}) + "\n",
        encoding="utf-8",
    )
    return session_dir


def _write_mangohud_log(
    path: Path,
    rows: list[tuple[str | float, str | int]],
    *,
    header_cols: str = "fps,frametime,cpu_load,elapsed",
) -> Path:
    lines = [
        "os,cpu,gpu,ram,kernel,driver,cpuscheduler",
        "Fedora Linux 41,Intel,NVIDIA,24000,6.11.5,565.77,eevdf",
        header_cols,
    ]
    for frametime, elapsed in rows:
        lines.append(f"60.0,{frametime},15.0,{elapsed}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class LoadFramesTests(unittest.TestCase):
    def test_missing_frames_returns_none(self):
        with TemporaryDirectory() as temp_dir:
            self.assertIsNone(load_frames(Path(temp_dir) / "frames.csv"))

    def test_rejects_invalid_header_monotonicity_and_frametimes(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bad_header = root / "bad_header.csv"
            bad_header.write_text("timestamp_ms,fps\n0,60\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_frames(bad_header)

            bad_order = root / "bad_order.csv"
            bad_order.write_text("timestamp_ms,frametime_ms\n100,16.0\n90,16.0\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_frames(bad_order)

            for bad_ft in ("0", "-1.0", "nan", "inf", ""):
                bad_val = root / "bad_ft.csv"
                bad_val.write_text(f"timestamp_ms,frametime_ms\n100,{bad_ft}\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_frames(bad_val)


class ImportMangoHudTests(unittest.TestCase):
    def test_imports_three_line_mangohud_csv_via_mtime_and_loads_in_session(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)

            log_path = _write_mangohud_log(
                root / "Game_2026-12-09_20-00-00.csv",
                [
                    (0.0, 1_000_000_000),       # skipped (frametime == 0)
                    (16.667, 2_000_000_000),    # rel = 0 ms
                    (16.500, 2_016_500_000),    # rel = 16.5 ms -> +17 ms
                    (33.333, 2_050_000_000),    # rel = 50.0 ms
                ],
            )
            # Set mtime so mtime - 50 ms == start_ms + 1000 ms (overlaps session)
            mtime_sec = (start_ms + 1050) / 1000.0
            os.utime(log_path, (mtime_sec, mtime_sec))

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main([str(session_dir), str(log_path)])

            self.assertEqual(rc, 0)
            self.assertIn("(3 frames)", stdout.getvalue())

            session = load_session(session_dir)
            self.assertIsInstance(session.frames, FrameSeries)
            assert session.frames is not None
            self.assertEqual(
                session.frames.timestamps_ms,
                [start_ms + 1000, start_ms + 1016, start_ms + 1050],
            )
            self.assertEqual(session.frames.frametimes_ms, [16.667, 16.5, 33.333])

    def test_start_ms_override_and_filename_timestamp_fallback(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            session_dir = _create_session(root, start_ms=1_700_000_000_000, duration_ms=10_000)
            log_path = _write_mangohud_log(
                root / "Game_2023-11-14_17-13-20.csv",
                [(10.0, 5_000_000_000), (20.0, 5_020_000_000)],
            )

            with contextlib.redirect_stdout(io.StringIO()):
                rc = main([str(session_dir), str(log_path), "--start-ms", "1700000001000"])
            self.assertEqual(rc, 0)
            frames = load_session(session_dir).frames
            assert frames is not None
            self.assertEqual(frames.timestamps_ms, [1_700_000_001_000, 1_700_000_001_020])

            # Filename fallback when file mtime is unavailable
            expected_ms = round(datetime.strptime("2023-11-14_17-13-20", "%Y-%m-%d_%H-%M-%S").timestamp() * 1000.0)
            fallback_session = _create_session(root / "fb", start_ms=expected_ms, duration_ms=5_000)
            with patch("tools.import_mangohud._file_mtime", return_value=None):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_fb = main([str(fallback_session), str(log_path)])
            self.assertEqual(rc_fb, 0)
            fb_frames = load_session(fallback_session).frames
            assert fb_frames is not None
            self.assertEqual(fb_frames.timestamps_ms, [expected_ms, expected_ms + 20])

    def test_rejects_summary_invalid_headers_missing_samples_and_empty_frames(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            session_dir = _create_session(root)

            summary_csv = root / "Game_2026-12-09_20-00-00_summary.csv"
            summary_csv.write_text("summary\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx_sum:
                main([str(session_dir), str(summary_csv)])
            self.assertIn("Summary CSV", str(ctx_sum.exception))

            bad_dir = root / "not_a_session"
            bad_dir.mkdir()
            valid_log = _write_mangohud_log(root / "valid.csv", [(16.0, 1_000_000)])
            with self.assertRaises(SystemExit):
                main([str(bad_dir), str(valid_log)])

            bad_header_log = root / "bad_header.csv"
            bad_header_log.write_text("only_one_line\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                main([str(session_dir), str(bad_header_log)])

            missing_col_log = _write_mangohud_log(
                root / "missing_col.csv",
                [(16.0, 1_000_000)],
                header_cols="fps,frametime,cpu_load",
            )
            with self.assertRaises(SystemExit):
                main([str(session_dir), str(missing_col_log)])

            zero_frames_log = _write_mangohud_log(root / "zero_frames.csv", [(0.0, 1_000_000)])
            with self.assertRaises(SystemExit):
                main([str(session_dir), str(zero_frames_log)])

    def test_rejects_non_overlapping_timestamps_unless_forced(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)
            log_path = _write_mangohud_log(
                root / "Game_2026-12-09.csv",
                [(16.0, 1_000_000_000), (16.0, 1_016_000_000)],
            )
            # 4000 ms past session end -> 0 frames inside [start_ms, start_ms + 10_000]
            far_mtime = (start_ms + 10_000 + 4_000 + 16) / 1000.0
            os.utime(log_path, (far_mtime, far_mtime))

            with self.assertRaises(SystemExit) as ctx:
                main([str(session_dir), str(log_path)])
            self.assertIn("0 frames inside session window", str(ctx.exception))
            self.assertFalse((session_dir / "frames.csv").exists())

            # Outside session window succeeds with --force
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(session_dir), str(log_path), "--force"]), 0)

    def test_trims_out_of_window_frames_with_metadata_and_samples_fallback(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)
            # Metadata expands/sets exact bounds [start_ms - 50, start_ms + 10_050]
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": "session_test",
                        "started_at_ms": start_ms - 50,
                        "ended_at_ms": start_ms + 10_050,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            log_path = _write_mangohud_log(
                root / "Game_partial.csv",
                [
                    (80.0, 1_000_000_000),      # start_ms - 100 (pre-session, discarded)
                    (16.0, 1_050_000_000),      # start_ms - 50  (kept via metadata)
                    (16.5, 6_000_000_000),      # start_ms + 4900 (kept)
                    (16.0, 11_150_000_000),     # start_ms + 10050 (kept via metadata)
                    (90.0, 11_200_000_000),     # start_ms + 10100 (post-session, discarded)
                ],
            )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main([str(session_dir), str(log_path), "--start-ms", str(start_ms - 100)])
            self.assertEqual(rc, 0)
            self.assertIn("3 frames; discarded 2 out-of-window frames", stdout.getvalue())
            frames = load_session(session_dir).frames
            assert frames is not None
            self.assertEqual(
                frames.timestamps_ms,
                [start_ms - 50, start_ms + 4900, start_ms + 10_050],
            )

            # Without metadata.json, trims cleanly to samples.csv [start_ms, start_ms + 10_000]
            no_meta_dir = _create_session(root / "no_meta", start_ms=start_ms, duration_ms=10_000)
            (no_meta_dir / "metadata.json").unlink()
            stdout_nm = io.StringIO()
            with contextlib.redirect_stdout(stdout_nm):
                rc_nm = main([str(no_meta_dir), str(log_path), "--start-ms", str(start_ms - 100)])
            self.assertEqual(rc_nm, 0)
            self.assertIn("1 frames; discarded 4 out-of-window frames", stdout_nm.getvalue())
            frames_nm = load_session(no_meta_dir).frames
            assert frames_nm is not None
            self.assertEqual(frames_nm.timestamps_ms, [start_ms + 4900])

    def test_atomic_write_leaves_raw_files_untouched_and_no_tmp_files(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)
            tracked = [
                session_dir / "samples.csv",
                session_dir / "events.csv",
                session_dir / "metadata.json",
            ]
            before = {
                path: (path.read_bytes(), os.stat(path).st_mtime_ns)
                for path in tracked
            }

            log_path = _write_mangohud_log(
                root / "Game.csv",
                [(16.0, 1_000_000_000), (16.5, 1_016_000_000)],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                main([str(session_dir), str(log_path), "--start-ms", str(start_ms)])

            for path, (content, mtime_ns) in before.items():
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(os.stat(path).st_mtime_ns, mtime_ns)
            self.assertEqual([p for p in session_dir.iterdir() if ".tmp" in p.name], [])

    def test_refuses_to_overwrite_existing_frames_without_force(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)

            first_log = _write_mangohud_log(root / "first.csv", [(16.0, 1_000_000_000)])
            second_log = _write_mangohud_log(root / "second.csv", [(33.0, 2_000_000_000)])

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(session_dir), str(first_log), "--start-ms", str(start_ms)]), 0)
            original_bytes = (session_dir / "frames.csv").read_bytes()

            with self.assertRaises(SystemExit) as ctx:
                main([str(session_dir), str(second_log), "--start-ms", str(start_ms)])
            self.assertIn("--force", str(ctx.exception))
            self.assertEqual((session_dir / "frames.csv").read_bytes(), original_bytes)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main([str(session_dir), str(second_log), "--start-ms", str(start_ms), "--force"]),
                    0,
                )
            frames = load_session(session_dir).frames
            assert frames is not None
            self.assertEqual(frames.frametimes_ms, [33.0])

    def test_sanitizes_anomalous_frametime_outliers_while_preserving_stutters(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)

            log_path = _write_mangohud_log(
                root / "Game_outliers.csv",
                [
                    (0.0, 1_000_000_000),        # skipped silently (0.0 sentinel)
                    (-5.0, 1_016_000_000),       # anomalous (negative)
                    ("nan", 1_032_000_000),      # anomalous (NaN)
                    ("inf", 1_048_000_000),      # anomalous (inf)
                    (75_000.0, 1_064_000_000),   # anomalous (> 60s global cap)
                    (16.0, 1_100_000_000),       # valid normal frame
                    (45.0, 1_145_000_000),       # valid stutter (>= 33.33 ms)
                    (250.0, 1_395_000_000),      # valid heavy stutter
                    (1_500.0, 2_895_000_000),    # valid severe freeze within 10 s session
                    (15_000.0, 3_000_000_000),   # anomalous (> 10s session duration)
                ],
            )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main([str(session_dir), str(log_path), "--start-ms", str(start_ms)])

            self.assertEqual(rc, 0)
            self.assertIn("4 frames; dropped 5 anomalous frames", stdout.getvalue())
            frames = load_session(session_dir).frames
            assert frames is not None
            self.assertEqual(frames.frametimes_ms, [16.0, 45.0, 250.0, 1500.0])

    def test_rejects_log_when_all_in_window_frames_are_anomalous(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = _create_session(root, start_ms=start_ms, duration_ms=10_000)

            log_path = _write_mangohud_log(
                root / "Game_all_bad.csv",
                [(15_000.0, 1_000_000_000), (20_000.0, 2_000_000_000)],
            )
            with self.assertRaises(SystemExit) as ctx:
                main([str(session_dir), str(log_path), "--start-ms", str(start_ms)])
            self.assertIn("anomalous frametime", str(ctx.exception))
            self.assertFalse((session_dir / "frames.csv").exists())


class AutoDiscoveryMangoHudTests(unittest.TestCase):
    def _create_target_session(
        self,
        root: Path,
        folder_name: str = "session_20261210_120000",
        *,
        start_ms: int = 1_700_000_000_000,
        duration_ms: int = 10_000,
        proc_name: str | None = "GTA5_Enhanced.exe",
    ) -> Path:
        session_dir = root / folder_name
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "samples.csv").write_text(
            f"timestamp_ms,cpu_usage_percent\n{start_ms},20.0\n{start_ms + duration_ms},30.0\n",
            encoding="utf-8",
        )
        target_process = {"pid": 42, "name": proc_name} if proc_name is not None else None
        (session_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": folder_name,
                    "started_at_ms": start_ms,
                    "ended_at_ms": start_ms + duration_ms,
                    "target_process": target_process,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return session_dir

    def _write_timed_log(
        self,
        path: Path,
        *,
        start_ms: int,
        frametimes_ms: list[float],
    ) -> Path:
        elapsed_ns = 1_000_000_000
        rows: list[tuple[str | float, str | int]] = []
        total_elapsed_ms = 0.0
        for idx, ft in enumerate(frametimes_ms):
            if idx > 0:
                elapsed_ns += round(ft * 1_000_000)
                total_elapsed_ms += ft
            rows.append((ft, elapsed_ns))
        _write_mangohud_log(path, rows)
        mtime_sec = (start_ms + total_elapsed_ms) / 1000.0
        os.utime(path, (mtime_sec, mtime_sec))
        return path

    def test_discovers_by_time_overlap_and_process_name_ignoring_summary(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = self._create_target_session(root, start_ms=start_ms, proc_name="GTA5_Enhanced.exe")
            logs_dir = root / "logs"
            logs_dir.mkdir()

            # Summary file that overlaps in time -> must be ignored
            summary_path = self._write_timed_log(
                logs_dir / "GTA5_Enhanced_2026-12-10_summary.csv",
                start_ms=start_ms + 500,
                frametimes_ms=[16.0, 16.0],
            )
            self.assertTrue(summary_path.is_file())

            # Unrelated overlapping log from another app
            self._write_timed_log(
                logs_dir / "steamwebhelper_2026-12-10.csv",
                start_ms=start_ms + 500,
                frametimes_ms=[16.0, 16.0],
            )
            # Non-overlapping log of the same process from an earlier run
            self._write_timed_log(
                logs_dir / "gta5_enhanced_2026-12-09.csv",
                start_ms=start_ms - 60_000,
                frametimes_ms=[16.0, 16.0],
            )
            # Expected matching log (case-insensitive match without .exe)
            expected = self._write_timed_log(
                logs_dir / "gta5_enhanced_2026-12-10.csv",
                start_ms=start_ms + 1_000,
                frametimes_ms=[16.0, 17.0, 18.0],
            )

            session = load_session(session_dir)
            found = discover_mangohud_csv(session, logs_dir)
            self.assertEqual(found, expected)

    def test_raises_clear_errors_when_no_match_missing_dir_or_ambiguous(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = self._create_target_session(root, start_ms=start_ms)
            session = load_session(session_dir)

            missing_dir = root / "does_not_exist"
            with self.assertRaises(FileNotFoundError) as ctx_missing:
                discover_mangohud_csv(session, missing_dir)
            self.assertIn(str(missing_dir), str(ctx_missing.exception))

            logs_dir = root / "logs"
            logs_dir.mkdir()
            self._write_timed_log(
                logs_dir / "GTA5_Enhanced_old.csv",
                start_ms=start_ms - 50_000,
                frametimes_ms=[16.0, 16.0],
            )
            with self.assertRaises(ValueError) as ctx_none:
                discover_mangohud_csv(session, logs_dir)
            self.assertIn(str(logs_dir), str(ctx_none.exception))

            log_a = self._write_timed_log(
                logs_dir / "GTA5_Enhanced_run1.csv",
                start_ms=start_ms + 500,
                frametimes_ms=[16.0, 16.0],
            )
            log_b = self._write_timed_log(
                logs_dir / "GTA5_Enhanced_run2.csv",
                start_ms=start_ms + 1_500,
                frametimes_ms=[16.0, 16.0],
            )
            with self.assertRaises(ValueError) as ctx_amb:
                discover_mangohud_csv(session, logs_dir)
            msg = str(ctx_amb.exception)
            self.assertIn(log_a.name, msg)
            self.assertIn(log_b.name, msg)

    def test_cli_auto_supports_env_var_and_newest_session_omission(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sessions_dir = root / "sessions"
            logs_dir = root / "mh_logs"
            logs_dir.mkdir()
            start_ms = 1_700_000_000_000

            self._create_target_session(
                sessions_dir,
                "session_20261210_100000",
                start_ms=start_ms - 200_000,
            )
            newest_dir = self._create_target_session(
                sessions_dir,
                "session_20261210_120000",
                start_ms=start_ms,
            )
            log_path = self._write_timed_log(
                logs_dir / "GTA5_Enhanced_2026-12-10.csv",
                start_ms=start_ms - 20,
                frametimes_ms=[16.0, 25.0, 20.0, 20.0],  # 1st frame pre-session (-20 ms); 3 in-window (+5, +25, +45)
            )

            with self.assertRaises(SystemExit):
                main(["--auto", str(newest_dir), str(log_path)])

            stdout = io.StringIO()
            with patch.dict(os.environ, {DEFAULT_MANGOHUD_DIR_ENV: str(logs_dir)}):
                with contextlib.redirect_stdout(stdout):
                    rc = main(["--auto", "--sessions-dir", str(sessions_dir)])
            self.assertEqual(rc, 0)
            self.assertIn(log_path.name, stdout.getvalue())

            frames = load_session(newest_dir).frames
            assert frames is not None
            self.assertEqual(frames.frametimes_ms, [25.0, 20.0, 20.0])

    def test_analyze_session_auto_import_mangohud_imports_when_missing_and_skips_existing(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = self._create_target_session(root, start_ms=start_ms)
            logs_dir = root / "logs"
            logs_dir.mkdir()
            self._write_timed_log(
                logs_dir / "GTA5_Enhanced_2026-12-10.csv",
                start_ms=start_ms + 500,
                frametimes_ms=[16.0, 20.0, 25.0],
            )

            # First run imports frames.csv and prints clean JSON on stdout with --no-write
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                analyze_main(
                    [
                        str(session_dir),
                        "--no-write",
                        "--auto-import-mangohud",
                        "--mangohud-dir",
                        str(logs_dir),
                    ]
                )

            report = json.loads(stdout.getvalue())
            self.assertEqual(report["overview"]["frames"]["frame_count"], 3)
            self.assertIn("Auto-imported", stderr.getvalue())
            self.assertTrue((session_dir / "frames.csv").is_file())

            # Second run with frames.csv already present skips discovery even if logs_dir is removed
            for child in logs_dir.iterdir():
                child.unlink()
            logs_dir.rmdir()
            stdout2 = io.StringIO()
            stderr2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2), contextlib.redirect_stderr(stderr2):
                analyze_main(
                    [
                        str(session_dir),
                        "--no-write",
                        "--auto-import-mangohud",
                        "--mangohud-dir",
                        str(logs_dir),
                    ]
                )
            report2 = json.loads(stdout2.getvalue())
            self.assertEqual(report2["overview"]["frames"]["frame_count"], 3)
            self.assertEqual(stderr2.getvalue(), "")

    def test_analyze_session_auto_import_surfaces_dropped_anomalous_frames(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = self._create_target_session(root, start_ms=start_ms, duration_ms=10_000)
            logs_dir = root / "logs"
            logs_dir.mkdir()
            log_path = _write_mangohud_log(
                logs_dir / "GTA5_Enhanced_2026-12-10.csv",
                [
                    (16.0, 1_000_000_000),
                    (80_000.0, 1_100_000_000),  # > 60s outlier
                    (20.0, 1_200_000_000),
                ],
            )
            mtime_sec = (start_ms + 700) / 1000.0
            os.utime(log_path, (mtime_sec, mtime_sec))

            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                analyze_main(
                    [
                        str(session_dir),
                        "--no-write",
                        "--auto-import-mangohud",
                        "--mangohud-dir",
                        str(logs_dir),
                    ]
                )

            report = json.loads(stdout.getvalue())
            self.assertEqual(report["overview"]["frames"]["frame_count"], 2)
            self.assertAlmostEqual(report["overview"]["frames"]["frametime_max"], 20.0)
            self.assertIn("dropped 1 anomalous frames", stderr.getvalue())

    def test_discover_mangohud_prefers_primary_process_name_over_wrapper_name(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            start_ms = 1_700_000_000_000
            session_dir = self._create_target_session(
                root,
                start_ms=start_ms,
                duration_ms=10_000,
                proc_name="reaper",
            )
            meta_path = session_dir / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["target_process"]["primary_process_name"] = "SampleGame.exe"
            meta_path.write_text(json.dumps(meta) + "\n", encoding="utf-8")

            logs_dir = root / "logs"
            logs_dir.mkdir()
            mtime_sec = (start_ms + 700) / 1000.0
            other_log = _write_mangohud_log(
                logs_dir / "OtherGame_2026-12-10.csv",
                [(16.0, 1_000_000_000), (16.0, 1_200_000_000)],
            )
            game_log = _write_mangohud_log(
                logs_dir / "SampleGame_2026-12-10.csv",
                [(16.0, 1_000_000_000), (16.0, 1_200_000_000)],
            )
            os.utime(other_log, (mtime_sec, mtime_sec))
            os.utime(game_log, (mtime_sec, mtime_sec))

            matched = discover_mangohud_csv(load_session(session_dir), logs_dir)
            self.assertEqual(matched, game_log)


if __name__ == "__main__":
    unittest.main()
