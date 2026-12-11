import contextlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.compare_sessions import main
from tools.comparison import (
    compare_groups,
    context_diff,
    discover_sessions,
    group_sessions_by_config,
    group_sessions_by_game,
)
from tools.session_io import ConfigFingerprint, FrameSeries, Session, config_fingerprint


def make_session(
    session_id: str,
    *,
    timestamps_ms: list[int] | None = None,
    metrics: dict[str, list[float]] | None = None,
    driver: str | None = "565.77",
    kernel: str | None = "6.11.5",
    distro: str | None = "Fedora Linux 41",
    compat_tool: str | None = "GE-Proton11-17-x86_64",
    steam_app_id: str | None = "1245620",
    proc_name: str = "game.exe",
    tags: dict[str, str] | None = None,
    frames: FrameSeries | None = None,
) -> Session:
    if timestamps_ms is None:
        # 20 samples spanning 300_000 ms (not short, and >= 20 valid samples for p95)
        timestamps_ms = [i * 15_000 for i in range(21)]
    if metrics is None:
        metrics = {"gpu_usage_percent": [60.0] * len(timestamps_ms)}
    return Session(
        session_id=session_id,
        session_dir=Path(session_id),
        samples_path=Path(session_id) / "samples.csv",
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata={
            "schema_version": 1,
            "session_id": session_id,
            "system": {"kernel": kernel, "distro": distro},
            "gpu": {"vendor": "nvidia", "driver_version": driver},
            "target_process": {
                "pid": 100,
                "name": proc_name,
                "steam_app_id": steam_app_id,
                "compat_tool": compat_tool,
            },
        },
        events=[],
        tags=tags or {},
        frames=frames,
    )


def write_folder_session(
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
    tags: dict[str, str] | None = None,
    frames: FrameSeries | None = None,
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
    if tags:
        (session_dir / "tags.json").write_text(json.dumps(tags), encoding="utf-8")
    if frames is not None:
        frame_rows = ["timestamp_ms,frametime_ms"]
        for ts, ft in zip(frames.timestamps_ms, frames.frametimes_ms):
            frame_rows.append(f"{ts},{ft}")
        (session_dir / "frames.csv").write_text("\n".join(frame_rows) + "\n", encoding="utf-8")
    return session_dir


class DiscoveryAndGroupingTests(unittest.TestCase):
    def test_discover_sessions_ignores_comparisons_and_auxiliary_files(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_folder_session(root, "session_20261201_100000")
            write_folder_session(root, "session_20261202_100000")

            comparisons = root / "_comparisons"
            comparisons.mkdir()
            (comparisons / "session_fake_samples.csv").write_text("bad\n", encoding="utf-8")
            aux = root / "other_folder"
            aux.mkdir()
            (aux / "samples.csv").write_text("timestamp_ms\n0\n", encoding="utf-8")
            (root / "session_20261201_090000.csv").write_text("timestamp_ms\n0\n", encoding="utf-8")

            sessions = discover_sessions(root)

        self.assertEqual(
            [s.session_id for s in sessions],
            ["session_20261201_100000", "session_20261202_100000"],
        )

    def test_group_sessions_by_config_orders_chronologically(self):
        s_later = make_session(
            "s_later",
            timestamps_ms=[2_000, 302_000],
            compat_tool="GE-Proton11-17",
        )
        s_earlier = make_session(
            "s_earlier",
            timestamps_ms=[1_000, 301_000],
            compat_tool="Proton 9.0",
        )
        s_empty = make_session(
            "s_empty",
            timestamps_ms=[],
            metrics={},
            compat_tool="Proton Experimental",
        )

        configs = group_sessions_by_config([s_later, s_empty, s_earlier])

        self.assertEqual(
            [group[0].session_id for _, group in configs],
            ["s_earlier", "s_later", "s_empty"],
        )

    def test_context_diff_detects_hardware_os_compat_and_tags_ignoring_game_notes(self):
        s_a = make_session(
            "a",
            driver="565.77",
            kernel="6.11.5",
            distro="Fedora Linux 41",
            compat_tool="Proton 9.0",
            tags={"dlss": "quality", "rt": "off", "game": "game-a", "notes": "run a"},
        )
        s_b = make_session(
            "b",
            driver="570.00",
            kernel="6.12.1",
            distro="Fedora Linux 42",
            compat_tool="GE-Proton11-17",
            tags={"dlss": "balanced", "preset": "high", "game": "game-b", "notes": "run b"},
        )

        diffs = context_diff(config_fingerprint(s_a), config_fingerprint(s_b))

        self.assertEqual(
            diffs,
            [
                {"field": "gpu_driver", "a": "565.77", "b": "570.00"},
                {"field": "kernel", "a": "6.11.5", "b": "6.12.1"},
                {"field": "distro", "a": "Fedora Linux 41", "b": "Fedora Linux 42"},
                {"field": "compat_tool", "a": "Proton 9.0", "b": "GE-Proton11-17"},
                {"field": "tag.dlss", "a": "quality", "b": "balanced"},
                {"field": "tag.preset", "a": None, "b": "high"},
                {"field": "tag.rt", "a": "off", "b": None},
            ],
        )


class CompareGroupsTests(unittest.TestCase):
    def test_evidence_levels(self):
        cases = [
            (0, 2, "overview_only"),
            (1, 1, "indicative"),
            (2, 2, "indicative"),
            (3, 1, "provisional"),
            (5, 1, "provisional"),
            (3, 3, "reduced_sample"),
            (4, 3, "reduced_sample"),
            (5, 5, "stable"),
        ]
        for count_a, count_b, expected in cases:
            group_a = [make_session(f"a_{i}") for i in range(count_a)]
            group_b = [make_session(f"b_{i}", driver="570.00") for i in range(count_b)]
            report = compare_groups(group_a, group_b, mode="configs")
            self.assertEqual(report["evidence_level"], expected, msg=(count_a, count_b))

    def test_math_edge_cases_mad_zero_zero_baseline_and_missing_p95(self):
        # 5 identical sessions -> MAD == 0.0 must fall back to min_max [min, max]
        # baseline a_median == 0.0 -> rel_diff_pct is None
        # < 20 valid samples -> p95 is None -> insufficient_data, strict JSON without NaN
        short_ts = [i * 1000 for i in range(5)]
        group_a = [
            make_session(
                f"a_{i}",
                timestamps_ms=short_ts,
                metrics={"gpu_usage_percent": [0.0] * len(short_ts)},
            )
            for i in range(5)
        ]
        group_b = [
            make_session(
                f"b_{i}",
                timestamps_ms=short_ts,
                metrics={"gpu_usage_percent": [10.0] * len(short_ts)},
                driver="570.00",
            )
            for i in range(5)
        ]

        report = compare_groups(group_a, group_b, mode="configs", include_short=True)
        p50_row, p95_row = report["metric_diffs"]

        self.assertEqual(p50_row["a"]["mad"], 0.0)
        self.assertEqual(p50_row["a"]["spread_method"], "min_max")
        self.assertEqual(p50_row["a"]["interval"], [0.0, 0.0])
        self.assertEqual(p50_row["abs_diff"], 10.0)
        self.assertIsNone(p50_row["rel_diff_pct"])
        self.assertEqual(p50_row["verdict"], "outside_spread")

        self.assertEqual(p95_row["a"]["count"], 0)
        self.assertIsNone(p95_row["abs_diff"])
        self.assertIsNone(p95_row["rel_diff_pct"])
        self.assertEqual(p95_row["verdict"], "insufficient_data")
        json.dumps(report, allow_nan=False)

    def test_spread_overlap_verdicts_for_min_max_and_median_mad(self):
        # 3 vs 3 min_max overlapping vs non-overlapping
        a_3 = [make_session(f"a_{i}", metrics={"gpu_usage_percent": [v] * 21}) for i, v in enumerate((50.0, 55.0, 60.0))]
        b_3_overlap = [make_session(f"bo_{i}", metrics={"gpu_usage_percent": [v] * 21}, driver="570") for i, v in enumerate((58.0, 62.0, 65.0))]
        b_3_outside = [make_session(f"bx_{i}", metrics={"gpu_usage_percent": [v] * 21}, driver="570") for i, v in enumerate((70.0, 75.0, 80.0))]

        self.assertEqual(
            compare_groups(a_3, b_3_overlap, mode="configs")["metric_diffs"][0]["verdict"],
            "within_spread",
        )
        self.assertEqual(
            compare_groups(a_3, b_3_outside, mode="configs")["metric_diffs"][0]["verdict"],
            "outside_spread",
        )

        # 5 vs 5 median_mad overlapping vs non-overlapping
        a_5 = [
            make_session(f"ma_{i}", metrics={"gpu_usage_percent": [v] * 21})
            for i, v in enumerate((48.0, 49.0, 50.0, 51.0, 52.0))
        ]
        b_5_within = [
            make_session(f"mb_{i}", metrics={"gpu_usage_percent": [v] * 21}, driver="570")
            for i, v in enumerate((52.0, 53.0, 54.0, 55.0, 56.0))
        ]
        b_5_outside = [
            make_session(f"mc_{i}", metrics={"gpu_usage_percent": [v] * 21}, driver="570")
            for i, v in enumerate((68.0, 69.0, 70.0, 71.0, 72.0))
        ]

        within_diff = compare_groups(a_5, b_5_within, mode="configs")["metric_diffs"][0]
        outside_diff = compare_groups(a_5, b_5_outside, mode="configs")["metric_diffs"][0]
        self.assertEqual(within_diff["a"]["spread_method"], "median_mad")
        self.assertEqual(within_diff["verdict"], "within_spread")
        self.assertEqual(outside_diff["verdict"], "outside_spread")

        # 1v1 indicative_only and 5v1 asymmetric comparison against interval
        self.assertEqual(
            compare_groups([a_5[0]], [b_5_outside[0]], mode="pair")["metric_diffs"][0]["verdict"],
            "indicative_only",
        )
        self.assertEqual(
            compare_groups(a_5, [b_5_outside[0]], mode="configs")["metric_diffs"][0]["verdict"],
            "outside_spread",
        )
        self.assertEqual(
            compare_groups(a_5, [make_session("mid", metrics={"gpu_usage_percent": [51.0] * 21}, driver="570")], mode="configs")["metric_diffs"][0]["verdict"],
            "within_spread",
        )

    def test_limits_always_mention_resource_usage_without_fps(self):
        report = compare_groups([make_session("a")], [make_session("b", driver="570")], mode="pair")
        joined = " ".join(report["limits"]).lower()
        self.assertIn("resource usage", joined)
        self.assertIn("fps", joined)

    def test_limits_warn_about_included_short_sessions_regardless_of_flag(self):
        short_a = make_session("sa", timestamps_ms=[0, 10_000], metrics={"gpu_usage_percent": [50.0, 60.0]})
        short_b = make_session("sb", timestamps_ms=[0, 10_000], metrics={"gpu_usage_percent": [70.0, 80.0]}, driver="570")
        report = compare_groups([short_a], [short_b], mode="pair", include_short=False)
        self.assertEqual(report["included_short_sessions"], ["sa", "sb"])
        self.assertTrue(any("short sessions" in line.lower() for line in report["limits"]))

    def test_pair_mode_rejects_same_session_and_different_games(self):
        s_a = make_session("sa", steam_app_id="111")
        s_b = make_session("sb", steam_app_id="222")

        with self.assertRaisesRegex(ValueError, "itself"):
            compare_groups([s_a], [s_a], mode="pair")
        with self.assertRaisesRegex(ValueError, "111.*222"):
            compare_groups([s_a], [s_b], mode="pair")

    def test_compare_groups_with_frames_includes_fps_and_frametime_and_excludes_throttle(self):
        frame_ts = [1_000 + i * 200 for i in range(1000)]
        group_a = [
            make_session(
                f"a_{i}",
                metrics={
                    "gpu_usage_percent": [60.0 + i] * 21,
                    "gpu_throttle_reasons": [0.0] * 21,
                },
                frames=FrameSeries(
                    timestamps_ms=frame_ts,
                    frametimes_ms=[16.0 + 0.1 * i] * 1000,
                ),
            )
            for i in range(5)
        ]
        group_b = [
            make_session(
                f"b_{i}",
                driver="570.00",
                metrics={
                    "gpu_usage_percent": [70.0 + i] * 21,
                    "gpu_throttle_reasons": [32.0] * 21,
                },
                frames=FrameSeries(
                    timestamps_ms=frame_ts,
                    frametimes_ms=[25.0 + 0.2 * i] * 998 + [60.0, 65.0],
                ),
            )
            for i in range(5)
        ]

        report = compare_groups(group_a, group_b, mode="configs")
        serialized = json.dumps(report, allow_nan=False)
        self.assertIn("fps_avg", serialized)

        metrics_seen = {row["metric"] for row in report["metric_diffs"]}
        self.assertIn("frames", metrics_seen)
        self.assertNotIn("gpu_throttle_reasons", metrics_seen)

        by_key = {(row["metric"], row["stat"]): row for row in report["metric_diffs"]}
        for stat in (
            "fps_avg",
            "fps_1_low",
            "fps_0_1_low",
            "frametime_p50",
            "frametime_p95",
            "frametime_max",
            "stutter_count",
        ):
            self.assertIn(("frames", stat), by_key)
            self.assertEqual(by_key[("frames", stat)]["a"]["count"], 5)
            self.assertEqual(by_key[("frames", stat)]["b"]["count"], 5)

        self.assertEqual(by_key[("frames", "fps_avg")]["verdict"], "outside_spread")
        self.assertLess(by_key[("frames", "fps_avg")]["rel_diff_pct"], -30.0)
        self.assertEqual(by_key[("frames", "stutter_count")]["a"]["median"], 0.0)
        self.assertEqual(by_key[("frames", "stutter_count")]["b"]["median"], 2.0)
        self.assertFalse(any("Without FPS or frame time" in line for line in report["limits"]))

    def test_compare_groups_one_sided_or_out_of_window_frames_marks_insufficient_data(self):
        in_window_ts = [1_000 + i * 200 for i in range(50)]
        out_window_ts = [400_000 + i * 200 for i in range(50)]
        s_a = make_session(
            "a",
            frames=FrameSeries(timestamps_ms=in_window_ts, frametimes_ms=[16.0] * 50),
        )
        s_b = make_session(
            "b",
            driver="570.00",
            frames=FrameSeries(timestamps_ms=out_window_ts, frametimes_ms=[20.0] * 50),
        )

        report = compare_groups([s_a], [s_b], mode="pair")
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_diffs"]}
        self.assertIn(("frames", "fps_avg"), by_key)
        self.assertNotIn(("frames", "fps_1_low"), by_key)
        fps_row = by_key[("frames", "fps_avg")]
        self.assertEqual(fps_row["a"]["count"], 1)
        self.assertEqual(fps_row["b"]["count"], 0)
        self.assertIsNone(fps_row["abs_diff"])
        self.assertIsNone(fps_row["rel_diff_pct"])
        self.assertEqual(fps_row["verdict"], "insufficient_data")
        self.assertTrue(any("missing for one group" in line for line in report["limits"]))

    def test_compare_groups_partial_frames_reports_coverage_limit_and_min_max_spread(self):
        frame_ts = [1_000 + i * 200 for i in range(50)]
        group_a = [
            make_session(
                f"a_{i}",
                frames=(
                    FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[16.0 + i] * 50)
                    if i < 3
                    else None
                ),
            )
            for i in range(5)
        ]
        group_b = [
            make_session(
                f"b_{i}",
                driver="570.00",
                frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[20.0 + 0.2 * i] * 50),
            )
            for i in range(5)
        ]

        report = compare_groups(group_a, group_b, mode="configs")
        by_key = {(row["metric"], row["stat"]): row for row in report["metric_diffs"]}
        fps_row = by_key[("frames", "fps_avg")]
        self.assertEqual(fps_row["a"]["count"], 3)
        self.assertEqual(fps_row["a"]["spread_method"], "min_max")
        self.assertEqual(fps_row["b"]["count"], 5)
        self.assertNotIn(("frames", "fps_1_low"), by_key)
        self.assertNotIn(("frames", "fps_0_1_low"), by_key)
        self.assertTrue(
            any("3/5 group A sessions and 5/5 group B sessions" in line for line in report["limits"])
        )


class CompareSessionsCliTests(unittest.TestCase):
    def test_list_and_game_mode_short_exclusion_and_include_short(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_folder_session(root, "session_20261201_100000", start_ms=1000, duration_ms=300_000, driver="565.77")
            write_folder_session(root, "session_20261202_100000", start_ms=2000, duration_ms=120_000, driver="570.00")

            list_out = io.StringIO()
            with contextlib.redirect_stdout(list_out):
                rc_list = main(["--list", "--sessions-dir", str(root)])
            self.assertEqual(rc_list, 0)
            self.assertIn("steam:1245620 (Game.exe) — valid=1, short=1", list_out.getvalue())
            self.assertIn("[0] valid=1, short=0", list_out.getvalue())
            self.assertIn("[-] valid=0, short=1", list_out.getvalue())

            list_short_out = io.StringIO()
            with contextlib.redirect_stdout(list_short_out):
                rc_list_short = main(["--list", "--include-short", "--sessions-dir", str(root)])
            self.assertEqual(rc_list_short, 0)
            self.assertIn("[1] valid=0, short=1", list_short_out.getvalue())

            # Without --include-short, only 1 valid config remains -> exits with clear message
            with self.assertRaises(SystemExit) as ctx:
                main(["--game", "steam:1245620", "--sessions-dir", str(root)])
            self.assertIn("--include-short", str(ctx.exception))

            # With --include-short and 2 configs, compares 0 vs 1 and writes to _comparisons
            game_out = io.StringIO()
            with contextlib.redirect_stdout(game_out):
                rc_game = main(
                    ["--game", "steam:1245620", "--sessions-dir", str(root), "--include-short"]
                )
            self.assertEqual(rc_game, 0)
            comp_dir = root / "_comparisons"
            json_files = list(comp_dir.glob("steam_1245620_*.json"))
            md_files = list(comp_dir.glob("steam_1245620_*.md"))
            self.assertEqual(len(json_files), 1)
            self.assertEqual(len(md_files), 1)
            report = json.loads(json_files[0].read_text(encoding="utf-8"))
            md = md_files[0].read_text(encoding="utf-8")
            self.assertEqual(report["included_short_sessions"], ["session_20261202_100000"])
            self.assertIn("## Context diff", md)
            self.assertIn("## Metric comparison", md)
            self.assertIn("## Limits", md)

    def test_pair_mode_rejects_short_by_default_and_supports_no_write(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            s_a = write_folder_session(root, "session_20261201_100000", duration_ms=300_000, gpu_usage=55.0)
            s_b = write_folder_session(root, "session_20261202_100000", duration_ms=60_000, gpu_usage=75.0, driver="570.00")

            with self.assertRaises(SystemExit) as ctx:
                main([str(s_a), str(s_b), "--no-write"])
            self.assertIn("--include-short", str(ctx.exception))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main([str(s_a), str(s_b), "--include-short", "--no-write"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["mode"], "pair")
            self.assertEqual(report["evidence_level"], "indicative")
            self.assertFalse((root / "_comparisons").exists())

    def test_game_mode_with_three_configs_requires_configs_flag(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_folder_session(root, "session_20261201_100000", start_ms=1000, driver="560.00", gpu_usage=50.0)
            write_folder_session(root, "session_20261202_100000", start_ms=2000, driver="565.00", gpu_usage=60.0)
            write_folder_session(root, "session_20261203_100000", start_ms=3000, driver="570.00", gpu_usage=70.0)

            with self.assertRaises(SystemExit) as ctx:
                main(["--game", "steam:1245620", "--sessions-dir", str(root)])
            self.assertIn("--configs A B", str(ctx.exception))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(
                    ["--game", "steam:1245620", "--configs", "0", "2", "--sessions-dir", str(root), "--no-write"]
                )
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["groups"]["a"]["fingerprint"]["gpu_driver"], "560.00")
            self.assertEqual(report["groups"]["b"]["fingerprint"]["gpu_driver"], "570.00")

    def test_list_and_game_configs_indices_match_when_first_config_is_short_only(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_folder_session(root, "session_20261201_100000", start_ms=1000, duration_ms=60_000, driver="555.00")
            write_folder_session(root, "session_20261202_100000", start_ms=2000, duration_ms=300_000, driver="565.00")
            write_folder_session(root, "session_20261203_100000", start_ms=3000, duration_ms=300_000, driver="570.00")

            list_out = io.StringIO()
            with contextlib.redirect_stdout(list_out):
                main(["--list", "--sessions-dir", str(root)])
            listing = list_out.getvalue()
            self.assertIn("[0] valid=1, short=0 — driver=565.00", listing)
            self.assertIn("[1] valid=1, short=0 — driver=570.00", listing)
            self.assertIn("[-] valid=0, short=1 — driver=555.00", listing)

            game_out = io.StringIO()
            with contextlib.redirect_stdout(game_out):
                rc = main(
                    ["--game", "steam:1245620", "--configs", "0", "1", "--sessions-dir", str(root), "--no-write"]
                )
            self.assertEqual(rc, 0)
            report = json.loads(game_out.getvalue())
            self.assertEqual(report["groups"]["a"]["fingerprint"]["gpu_driver"], "565.00")
            self.assertEqual(report["groups"]["b"]["fingerprint"]["gpu_driver"], "570.00")

    def test_cli_pair_mode_rejects_same_session_and_different_games(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            s_a = write_folder_session(root, "session_20261201_100000", steam_app_id="111")
            s_b = write_folder_session(root, "session_20261202_100000", steam_app_id="222")

            with self.assertRaises(SystemExit) as same_ctx:
                main([str(s_a), str(s_a), "--no-write"])
            self.assertIn("itself", str(same_ctx.exception))

            with self.assertRaises(SystemExit) as diff_ctx:
                main([str(s_a), str(s_b), "--no-write"])
            self.assertIn("steam:111", str(diff_ctx.exception))
            self.assertIn("steam:222", str(diff_ctx.exception))

    def test_discover_errors_exit_cleanly_in_list_and_game(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bad_tags_dir = write_folder_session(root, "session_20261201_100000")
            (bad_tags_dir / "tags.json").write_text('{"BadKey":"1"}', encoding="utf-8")

            with self.assertRaises(SystemExit) as list_ctx:
                main(["--list", "--sessions-dir", str(root)])
            self.assertIn("Failed to load sessions", str(list_ctx.exception))

            with self.assertRaises(SystemExit) as game_ctx:
                main(["--game", "steam:1245620", "--sessions-dir", str(root)])
            self.assertIn("Failed to load sessions", str(game_ctx.exception))

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bad_csv_dir = root / "session_20261202_100000"
            bad_csv_dir.mkdir()
            (bad_csv_dir / "samples.csv").write_text("timestamp_ms,cpu_usage_percent\n,10.0\n", encoding="utf-8")

            with self.assertRaises(SystemExit) as csv_ctx:
                main(["--list", "--sessions-dir", str(root)])
            self.assertIn("Failed to load sessions", str(csv_ctx.exception))

    def test_cli_pair_mode_with_frames_writes_frame_rows_to_markdown(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frame_ts = [1_000 + i * 200 for i in range(50)]
            s1 = write_folder_session(
                root,
                "session_20261201_100000",
                gpu_usage=60.0,
                frames=FrameSeries(timestamps_ms=frame_ts, frametimes_ms=[16.0] * 50),
            )
            s2 = write_folder_session(
                root,
                "session_20261202_100000",
                start_ms=400_000,
                gpu_usage=75.0,
                driver="570.00",
                frames=FrameSeries(
                    timestamps_ms=[401_000 + i * 200 for i in range(50)],
                    frametimes_ms=[25.0] * 50,
                ),
            )
            out_dir = root / "_comparisons"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main([str(s1), str(s2), "--output-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            md_files = list(out_dir.glob("*.md"))
            self.assertEqual(len(md_files), 1)
            md_text = md_files[0].read_text(encoding="utf-8")
            self.assertIn("| `frames` | `fps_avg` |", md_text)
            self.assertIn("| `frames` | `frametime_p50` |", md_text)
            self.assertNotIn("Without FPS or frame time", md_text)


if __name__ == "__main__":
    unittest.main()
