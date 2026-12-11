import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.compare_sessions import main
from tools.comparison import evaluate_baseline
from tools.session_io import FrameSeries, Session, load_session


def _make_session(
    session_id: str,
    *,
    timestamps_ms: list[int] | None = None,
    metrics: dict[str, list[float]] | None = None,
    frames: FrameSeries | None = None,
    driver: str = "565.77",
    compat_tool: str = "GE-Proton11-17",
    steam_app_id: str = "1245620",
    tags: dict[str, str] | None = None,
    samples_path: Path | None = None,
) -> Session:
    if timestamps_ms is None:
        timestamps_ms = [i * 15_000 for i in range(21)]
    if metrics is None:
        metrics = {"gpu_usage_percent": [60.0] * len(timestamps_ms)}
    path = samples_path or (Path(session_id) / "samples.csv")
    return Session(
        session_id=session_id,
        session_dir=path.parent,
        samples_path=path,
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata={
            "schema_version": 1,
            "session_id": session_id,
            "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
            "gpu": {"vendor": "nvidia", "driver_version": driver},
            "target_process": {
                "pid": 100,
                "name": "game.exe",
                "steam_app_id": steam_app_id,
                "compat_tool": compat_tool,
            },
        },
        events=[],
        tags=tags or {},
        frames=frames,
    )


def _write_folder_session(
    root: Path,
    folder_name: str,
    *,
    start_ms: int = 0,
    duration_ms: int = 300_000,
    sample_count: int = 21,
    gpu_usage: float = 60.0,
    driver: str = "565.77",
    compat_tool: str = "GE-Proton11-17",
    steam_app_id: str = "1245620",
    frame_ft_ms: float | None = None,
) -> Path:
    session_dir = root / folder_name
    session_dir.mkdir(parents=True, exist_ok=True)
    step = duration_ms // max(sample_count - 1, 1)
    rows = ["timestamp_ms,gpu_usage_percent"]
    for i in range(sample_count):
        ts = start_ms + (duration_ms if i == sample_count - 1 else i * step)
        rows.append(f"{ts},{gpu_usage}")
    (session_dir / "samples.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (session_dir / "metadata.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": folder_name,
                "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
                "gpu": {"vendor": "nvidia", "driver_version": driver},
                "target_process": {
                    "pid": 42,
                    "name": "Game.exe",
                    "steam_app_id": steam_app_id,
                    "compat_tool": compat_tool,
                },
            }
        ),
        encoding="utf-8",
    )
    if frame_ft_ms is not None:
        frame_rows = ["timestamp_ms,frametime_ms"]
        for i in range(25):
            frame_rows.append(f"{start_ms + i * 20},{frame_ft_ms}")
        (session_dir / "frames.csv").write_text("\n".join(frame_rows) + "\n", encoding="utf-8")
    return session_dir


class EvaluateBaselineTests(unittest.TestCase):
    def test_excludes_target_session_strictly_preventing_self_leakage(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = [_write_folder_session(root, f"session_0{i}", start_ms=i * 400_000) for i in range(5)]

            sessions = [load_session(p, sessions_dir=root) for p in paths]
            target = load_session(paths[-1], sessions_dir=root)

            # 5 total sessions including target -> only 4 remaining references -> rejected
            with self.assertRaises(ValueError) as ctx:
                evaluate_baseline(target, sessions)
            self.assertIn("found 4", str(ctx.exception))
            self.assertIn("at least 5", str(ctx.exception))

            # Add 6th session -> 5 valid references, target excluded
            p6 = _write_folder_session(root, "session_05", start_ms=5 * 400_000)
            sessions.append(load_session(p6, sessions_dir=root))
            report = evaluate_baseline(target, sessions)

            self.assertEqual(report["reference_count"], 5)
            self.assertNotIn(target.session_id, report["reference_session_ids"])

    def test_rejects_fewer_than_five_references_and_short_target_without_override(self):
        refs = [_make_session(f"ref_{i}", timestamps_ms=[j * 15_000 for j in range(21)]) for i in range(4)]
        target = _make_session("target", timestamps_ms=[j * 15_000 for j in range(21)])

        with self.assertRaises(ValueError) as ctx:
            evaluate_baseline(target, refs)
        self.assertIn("found 4", str(ctx.exception))

        short_target = _make_session("short_target", timestamps_ms=[0, 10_000, 20_000])
        full_refs = [_make_session(f"ref_{i}") for i in range(5)]
        with self.assertRaises(ValueError) as short_ctx:
            evaluate_baseline(short_target, full_refs)
        self.assertIn("--include-short", str(short_ctx.exception))

    def test_filters_short_references_unless_include_short_is_true(self):
        refs = [_make_session(f"ref_{i}", timestamps_ms=[i * 1_000_000 + j * 15_000 for j in range(21)]) for i in range(4)]
        short_ref = _make_session("ref_short", timestamps_ms=[0, 50_000, 100_000])
        target = _make_session("target")

        with self.assertRaises(ValueError) as ctx:
            evaluate_baseline(target, [*refs, short_ref])
        self.assertIn("1 short session(s) excluded", str(ctx.exception))

        report = evaluate_baseline(target, [*refs, short_ref], include_short=True)
        self.assertEqual(report["reference_count"], 5)
        self.assertEqual(report["included_short_sessions"], ["ref_short"])
        self.assertTrue(any("Short sessions (< 5 min)" in item for item in report["limits"]))

    def test_classifies_below_within_and_above_for_mad_zero_and_positive_mad(self):
        # Reference medians: [60, 62, 64, 66, 68] -> median=64, abs devs=[4,2,0,2,4], MAD=2
        # half = 2.0 * 1.4826 * 2 = 5.9304 -> interval = [58.0696, 69.9304]
        # ram_used_mb all constant 8000 -> MAD=0 -> min_max [8000, 8000]
        # gpu_temp_celsius exact boundaries tested too
        refs = [
            _make_session(
                f"ref_{i}",
                timestamps_ms=[i * 500_000 + j * 15_000 for j in range(21)],
                metrics={
                    "gpu_usage_percent": [float(60 + 2 * i)] * 21,
                    "ram_used_mb": [8000.0] * 21,
                    "gpu_temp_celsius": [float(60 + 2 * i)] * 21,
                },
            )
            for i in range(5)
        ]
        # target gpu_usage=55 (< 58.0696 -> below_baseline, -14.1%)
        # target ram_used_mb=8200 (> 8000 -> above_baseline via min_max, +2.5% >= 2.0%)
        # target gpu_temp=69.9304 (<= 69.9304 -> within_baseline at boundary)
        target = _make_session(
            "target",
            metrics={
                "gpu_usage_percent": [55.0] * 21,
                "ram_used_mb": [8200.0] * 21,
                "gpu_temp_celsius": [69.9304] * 21,
            },
        )
        report = evaluate_baseline(target, refs)
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_comparisons"]}

        gpu_p50 = by_key[("gpu_usage_percent", "p50")]
        self.assertEqual(gpu_p50["reference"]["spread_method"], "median_mad")
        self.assertAlmostEqual(gpu_p50["reference"]["interval"][0], 64.0 - 2.0 * 1.4826 * 2.0)
        self.assertAlmostEqual(gpu_p50["reference"]["interval"][1], 64.0 + 2.0 * 1.4826 * 2.0)
        self.assertEqual(gpu_p50["status"], "below_baseline")
        self.assertAlmostEqual(gpu_p50["abs_diff"], -9.0)

        ram_p50 = by_key[("ram_used_mb", "p50")]
        self.assertEqual(ram_p50["reference"]["spread_method"], "min_max")
        self.assertEqual(ram_p50["reference"]["interval"], [8000.0, 8000.0])
        self.assertEqual(ram_p50["status"], "above_baseline")

        temp_p50 = by_key[("gpu_temp_celsius", "p50")]
        self.assertEqual(temp_p50["status"], "within_baseline")
        json.dumps(report, allow_nan=False)

    def test_edge_cases_zero_baseline_insufficient_metric_and_frames_metrics(self):
        # 5 references, but optional_col only exists in 2 refs (< 3 -> insufficient_data)
        # zero_col has median 0.0 -> rel_diff_pct is None
        # frames included in refs and target
        refs = []
        for i in range(5):
            metrics = {
                "gpu_usage_percent": [float(50 + i)] * 21,
                "zero_col": [0.0] * 21,
            }
            if i < 2:
                metrics["sparse_col"] = [float(10 + i)] * 21
            frames = FrameSeries(
                timestamps_ms=[i * 500_000 + j * 16 for j in range(25)],
                frametimes_ms=[16.0] * 25,
            )
            refs.append(
                _make_session(
                    f"ref_{i}",
                    timestamps_ms=[i * 500_000 + j * 15_000 for j in range(21)],
                    metrics=metrics,
                    frames=frames,
                )
            )

        target = _make_session(
            "target",
            metrics={
                "gpu_usage_percent": [52.0] * 21,
                "zero_col": [5.0] * 21,
                "sparse_col": [12.0] * 21,
            },
            frames=FrameSeries(
                timestamps_ms=[j * 25 for j in range(25)],
                frametimes_ms=[25.0] * 25,
            ),
        )
        report = evaluate_baseline(target, refs)
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_comparisons"]}

        self.assertIsNone(by_key[("zero_col", "p50")]["rel_diff_pct"])
        self.assertEqual(by_key[("zero_col", "p50")]["status"], "above_baseline")
        self.assertEqual(by_key[("sparse_col", "p50")]["status"], "insufficient_data")

        # 25 frames -> fps_avg (62.5 in refs vs 40.0 in target) and frametime_p50/p95/max/stutter_count
        self.assertEqual(by_key[("frames", "fps_avg")]["status"], "below_baseline")
        self.assertAlmostEqual(by_key[("frames", "fps_avg")]["target"], 40.0)
        self.assertAlmostEqual(by_key[("frames", "fps_avg")]["reference"]["median"], 62.5)
        self.assertNotIn(("frames", "fps_1_low"), by_key)
        self.assertFalse(
            any("Without FPS or frame time" in limit for limit in report["limits"])
        )
        json.dumps(report, allow_nan=False)

    def test_clamps_negative_median_mad_lower_bound_and_applies_two_percent_floor(self):
        # High-variance frametime_max -> median=80, MAD=28 -> raw lower=80 - 2*1.4826*28 = -3.0256 -> clamped to 0.0
        # vram_used_mb: [4700, 4702, 4704, 4706, 4708] -> median=4704, MAD=2, interval=[4698.07, 4709.93]
        #   target=4720 (+0.34% < 2.0%) is outside interval but stays within_baseline due to 2.0% floor
        #   whereas gpu_power_watts: [74.0, 74.1, 74.2, 74.3, 74.4] with target=78.0 (+5.12% >= 2.0%) -> above_baseline
        ref_frametimes = [50.0, 52.0, 80.0, 108.0, 350.0]
        refs = []
        for i in range(5):
            refs.append(
                _make_session(
                    f"ref_{i}",
                    timestamps_ms=[i * 500_000 + j * 15_000 for j in range(21)],
                    metrics={
                        "vram_used_mb": [float(4700 + 2 * i)] * 21,
                        "gpu_power_watts": [74.0 + 0.1 * i] * 21,
                    },
                    frames=FrameSeries(
                        timestamps_ms=[i * 500_000 + j * 10 for j in range(25)],
                        frametimes_ms=[10.0] * 24 + [ref_frametimes[i]],
                    ),
                )
            )

        target = _make_session(
            "target",
            metrics={
                "vram_used_mb": [4720.0] * 21,
                "gpu_power_watts": [78.0] * 21,
            },
            frames=FrameSeries(
                timestamps_ms=[j * 10 for j in range(25)],
                frametimes_ms=[10.0] * 24 + [45.0],
            ),
        )
        report = evaluate_baseline(target, refs)
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_comparisons"]}

        ft_max = by_key[("frames", "frametime_max")]
        self.assertEqual(ft_max["reference"]["spread_method"], "median_mad")
        self.assertEqual(ft_max["reference"]["interval"][0], 0.0)
        self.assertGreater(ft_max["reference"]["interval"][1], 100.0)

        vram = by_key[("vram_used_mb", "p50")]
        self.assertGreater(vram["target"], vram["reference"]["interval"][1])
        self.assertLess(abs(vram["rel_diff_pct"]), 2.0)
        self.assertEqual(vram["status"], "within_baseline")

        power = by_key[("gpu_power_watts", "p50")]
        self.assertGreater(abs(power["rel_diff_pct"]), 2.0)
        self.assertEqual(power["status"], "above_baseline")


class BaselineCliTests(unittest.TestCase):
    def test_cli_baseline_no_write_and_file_output(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for i in range(5):
                _write_folder_session(
                    root,
                    f"session_2026120{i}_120000",
                    start_ms=i * 400_000,
                    gpu_usage=60.0 + i,
                )
            target_dir = _write_folder_session(
                root,
                "session_20261209_120000",
                start_ms=6 * 400_000,
                gpu_usage=85.0,
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main(
                    [
                        "--baseline",
                        str(target_dir),
                        "--sessions-dir",
                        str(root),
                        "--no-write",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["mode"], "baseline")
            self.assertEqual(payload["reference_count"], 5)
            self.assertFalse((root / "_comparisons").exists())

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main(
                    [
                        "--baseline",
                        str(target_dir),
                        "--sessions-dir",
                        str(root),
                    ]
                )
            self.assertEqual(rc, 0)
            comp_dir = root / "_comparisons"
            json_files = list(comp_dir.glob("steam_1245620_baseline_*.json"))
            md_files = list(comp_dir.glob("steam_1245620_baseline_*.md"))
            self.assertEqual(len(json_files), 1)
            self.assertEqual(len(md_files), 1)

            md = md_files[0].read_text(encoding="utf-8")
            self.assertIn("# Baseline evaluation:", md)
            self.assertIn("## Baseline evaluation", md)
            self.assertIn("| Metric/Stat | Target | Ref n | Ref median | Interval | Delta | Rel % | Status |", md)
            self.assertIn("| 5/5 |", md)
            self.assertIn("`gpu_usage_percent.p50`", md)
            self.assertIn("`above_baseline`", md)
            self.assertIn("## Limits", md)

    def test_cli_baseline_rejects_missing_matching_config_and_too_few_refs(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for i in range(5):
                _write_folder_session(
                    root,
                    f"session_2026120{i}_120000",
                    start_ms=i * 400_000,
                    driver="565.77",
                )
            other_driver_target = _write_folder_session(
                root,
                "session_20261209_120000",
                start_ms=6 * 400_000,
                driver="570.00",
            )

            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "--baseline",
                        str(other_driver_target),
                        "--sessions-dir",
                        str(root),
                    ]
                )
            self.assertIn("found 0", str(ctx.exception))

            with TemporaryDirectory() as ext_dir:
                external_target = _write_folder_session(
                    Path(ext_dir),
                    "session_external",
                    start_ms=9 * 400_000,
                    driver="580.00",
                )
                with self.assertRaises(SystemExit) as ctx_ext:
                    main(
                        [
                            "--baseline",
                            str(external_target),
                            "--sessions-dir",
                            str(root),
                        ]
                    )
                self.assertIn("No reference sessions found", str(ctx_ext.exception))

            few_target = _write_folder_session(
                root,
                "session_20261210_120000",
                start_ms=7 * 400_000,
                driver="570.00",
            )
            with self.assertRaises(SystemExit) as ctx_few:
                main(
                    [
                        "--baseline",
                        str(few_target),
                        "--sessions-dir",
                        str(root),
                    ]
                )
            self.assertIn("found 1", str(ctx_few.exception))

            short_target = _write_folder_session(
                root,
                "session_20261211_120000",
                start_ms=8 * 400_000,
                duration_ms=20_000,
                sample_count=5,
                driver="565.77",
            )
            with self.assertRaises(SystemExit) as ctx_short:
                main(
                    [
                        "--baseline",
                        str(short_target),
                        "--sessions-dir",
                        str(root),
                    ]
                )
            self.assertIn("--include-short", str(ctx_short.exception))

    def test_excludes_symlink_and_relative_target_without_session_id_collision(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for i in range(5):
                _write_folder_session(
                    root,
                    f"session_2026120{i}_120000",
                    start_ms=i * 400_000,
                )
            target_dir = root / "session_20261204_120000"
            symlink_dir = root / "target_link"
            symlink_dir.symlink_to(target_dir)

            # Symlink pointing to target inside root -> only 4 remaining refs -> fails
            with self.assertRaises(SystemExit) as ctx_link:
                main(["--baseline", str(symlink_dir), "--sessions-dir", str(root)])
            self.assertIn("found 4", str(ctx_link.exception))

            # Add a 6th distinct folder whose metadata happens to share target's session_id
            dup_id_dir = _write_folder_session(
                root,
                "session_20261205_120000",
                start_ms=5 * 400_000,
            )
            meta_path = dup_id_dir / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["session_id"] = target_dir.name
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            # Relative path + symlink resolution excludes only target_dir, keeping the 5th ref
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = main(
                        [
                            "--baseline",
                            f"./{symlink_dir.name}",
                            "--sessions-dir",
                            ".",
                            "--no-write",
                        ]
                    )
            finally:
                os.chdir(old_cwd)

            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["reference_count"], 5)

    def test_partial_frames_in_two_of_five_refs_reports_insufficient_data_and_ref_n(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for i in range(5):
                _write_folder_session(
                    root,
                    f"session_2026120{i}_120000",
                    start_ms=i * 400_000,
                    gpu_usage=60.0 + i,
                    frame_ft_ms=16.0 if i < 2 else None,
                )
            target_dir = _write_folder_session(
                root,
                "session_20261209_120000",
                start_ms=6 * 400_000,
                gpu_usage=85.0,
                frame_ft_ms=25.0,
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main(["--baseline", str(target_dir), "--sessions-dir", str(root)])
            self.assertEqual(rc, 0)

            comp_dir = root / "_comparisons"
            json_report = json.loads(
                next(comp_dir.glob("steam_1245620_baseline_*.json")).read_text(encoding="utf-8")
            )
            md_report = next(comp_dir.glob("steam_1245620_baseline_*.md")).read_text(
                encoding="utf-8"
            )

            by_key = {
                (row["metric"], row["stat"]): row for row in json_report["metric_comparisons"]
            }
            self.assertEqual(by_key[("gpu_usage_percent", "p50")]["status"], "above_baseline")
            self.assertEqual(by_key[("gpu_usage_percent", "p50")]["reference"]["count"], 5)
            self.assertEqual(by_key[("frames", "fps_avg")]["status"], "insufficient_data")
            self.assertEqual(by_key[("frames", "fps_avg")]["reference"]["count"], 2)
            self.assertIsNone(by_key[("frames", "fps_avg")]["reference"]["interval"])
            self.assertTrue(
                any("Without FPS or frame time" in limit for limit in json_report["limits"])
            )

            self.assertIn("| `gpu_usage_percent.p50` | 85.00 | 5/5 |", md_report)
            self.assertIn("| `frames.fps_avg` | 40.00 | 2/5 | 62.50 | N/D |", md_report)
            self.assertIn("`insufficient_data`", md_report)

    def test_baseline_includes_gpu_clock_mhz_and_excludes_throttle_bitmask(self):
        refs = [
            _make_session(
                f"ref_{i}",
                timestamps_ms=[i * 500_000 + j * 15_000 for j in range(21)],
                metrics={
                    "gpu_usage_percent": [60.0] * 21,
                    "gpu_clock_mhz": [float(1750 + 10 * i)] * 21,
                    "gpu_throttle_reasons": [float(4 * i)] * 21,
                },
            )
            for i in range(5)
        ]
        target = _make_session(
            "target",
            metrics={
                "gpu_usage_percent": [60.0] * 21,
                "gpu_clock_mhz": [1400.0] * 21,
                "gpu_throttle_reasons": [32.0] * 21,
            },
        )
        report = evaluate_baseline(target, refs)
        metrics_seen = {row["metric"] for row in report["metric_comparisons"]}
        self.assertIn("gpu_clock_mhz", metrics_seen)
        self.assertNotIn("gpu_throttle_reasons", metrics_seen)
        clock_row = next(
            row for row in report["metric_comparisons"]
            if row["metric"] == "gpu_clock_mhz" and row["stat"] == "p50"
        )
        self.assertEqual(clock_row["status"], "below_baseline")

    def test_baseline_with_1000_frames_partial_coverage_and_target_without_frames(self):
        frame_ts = [1_000 + i * 200 for i in range(1000)]
        refs = [
            _make_session(
                f"ref_{i}",
                frames=(
                    FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[16.0 + 0.1 * i] * 1000)
                    if i < 3
                    else None
                ),
            )
            for i in range(5)
        ]
        target_with_frames = _make_session(
            "target_frames",
            frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[30.0] * 1000),
        )
        report = evaluate_baseline(target_with_frames, refs)
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_comparisons"]}
        self.assertEqual(by_key[("frames", "fps_avg")]["reference"]["count"], 3)
        self.assertEqual(by_key[("frames", "fps_avg")]["reference"]["spread_method"], "min_max")
        self.assertEqual(by_key[("frames", "fps_1_low")]["status"], "below_baseline")
        self.assertEqual(by_key[("frames", "fps_0_1_low")]["status"], "below_baseline")
        self.assertTrue(
            any("3/5 reference sessions" in line for line in report["limits"])
        )
        self.assertFalse(
            any("Without FPS or frame time" in line for line in report["limits"])
        )

        # Target without frames.csv against refs that have frames.csv must omit frames rows
        refs_all_frames = [
            _make_session(
                f"ref_full_{i}",
                frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[16.0 + 0.1 * i] * 1000),
            )
            for i in range(5)
        ]
        target_no_frames = _make_session("target_no_frames")
        no_frames_report = evaluate_baseline(target_no_frames, refs_all_frames)
        self.assertFalse(
            any(row["metric"] == "frames" for row in no_frames_report["metric_comparisons"])
        )
        self.assertTrue(
            any("Without FPS or frame time" in line for line in no_frames_report["limits"])
        )


if __name__ == "__main__":
    unittest.main()
