import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.experiment_schedule import (
    build_schedule,
    main as schedule_main,
    schedule_summary,
)
from tools.session_io import Session, config_fingerprint

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER_SCRIPT = REPO_ROOT / "tools" / "run_overhead.sh"


class ExperimentScheduleTests(unittest.TestCase):
    def test_abba_even_rounds_cancel_linear_drift(self):
        summary_2 = schedule_summary("abba", 2)
        self.assertEqual(summary_2["sequence"], ["A1", "B1", "B2", "A2"])
        self.assertAlmostEqual(summary_2["mean_slot_a"], 2.5)
        self.assertAlmostEqual(summary_2["mean_slot_b"], 2.5)
        self.assertAlmostEqual(summary_2["linear_drift_imbalance"], 0.0)
        self.assertTrue(summary_2["cancels_linear_drift"])
        self.assertIsNone(summary_2["recommendation"])

        summary_4 = schedule_summary("abba", 4)
        self.assertEqual(
            summary_4["sequence"],
            ["A1", "B1", "B2", "A2", "A3", "B3", "B4", "A4"],
        )
        self.assertAlmostEqual(summary_4["linear_drift_imbalance"], 0.0)
        self.assertTrue(summary_4["cancels_linear_drift"])
        self.assertIsNone(summary_4["recommendation"])

    def test_abba_odd_rounds_report_residual_imbalance_and_recommendation(self):
        summary_3 = schedule_summary("abba", 3)
        self.assertEqual(
            summary_3["sequence"],
            ["A1", "B1", "B2", "A2", "A3", "B3"],
        )
        self.assertAlmostEqual(summary_3["linear_drift_imbalance"], 1.0 / 3.0)
        self.assertFalse(summary_3["cancels_linear_drift"])
        self.assertIsNotNone(summary_3["recommendation"])
        self.assertIn("even --rounds", summary_3["recommendation"])

    def test_baab_even_rounds_cancel_linear_drift(self):
        summary_2 = schedule_summary("baab", 2)
        self.assertEqual(summary_2["sequence"], ["B1", "A1", "A2", "B2"])
        self.assertAlmostEqual(summary_2["linear_drift_imbalance"], 0.0)
        self.assertTrue(summary_2["cancels_linear_drift"])
        self.assertIsNone(summary_2["recommendation"])

    def test_abab_order_shows_plus_one_slot_imbalance(self):
        summary_3 = schedule_summary("abab", 3)
        self.assertEqual(
            summary_3["sequence"],
            ["A1", "B1", "A2", "B2", "A3", "B3"],
        )
        self.assertAlmostEqual(summary_3["linear_drift_imbalance"], 1.0)
        self.assertFalse(summary_3["cancels_linear_drift"])
        self.assertIsNotNone(summary_3["recommendation"])
        self.assertIn("abba", summary_3["recommendation"])

    def test_invalid_order_and_rounds_raise_and_exit_nonzero(self):
        with self.assertRaises(ValueError):
            build_schedule("invalid", 2)
        with self.assertRaises(ValueError):
            build_schedule("abba", 0)
        with self.assertRaises(ValueError):
            build_schedule("abba", -1)
        with self.assertRaises(ValueError):
            build_schedule("abba", True)  # type: ignore[arg-type]

        with self.assertRaises(SystemExit) as ctx_order:
            with contextlib.redirect_stderr(io.StringIO()):
                schedule_main(["--order", "xyz", "--rounds", "2"])
        self.assertNotEqual(ctx_order.exception.code, 0)

        with self.assertRaises(SystemExit) as ctx_rounds:
            with contextlib.redirect_stderr(io.StringIO()):
                schedule_main(["--order", "abba", "--rounds", "0"])
        self.assertNotEqual(ctx_rounds.exception.code, 0)

    def test_cli_formats_tsv_json_and_text(self):
        tsv_out = io.StringIO()
        with contextlib.redirect_stdout(tsv_out):
            rc = schedule_main(["--order", "ABBA", "--rounds", "2", "--format", "tsv"])
        self.assertEqual(rc, 0)
        rows = [line.split("\t") for line in tsv_out.getvalue().strip().splitlines()]
        self.assertEqual(
            rows,
            [
                ["1", "A", "1", "A1"],
                ["2", "B", "1", "B1"],
                ["3", "B", "2", "B2"],
                ["4", "A", "2", "A2"],
            ],
        )

        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            rc = schedule_main(["--order", "baab", "--rounds", "2", "--format", "json"])
        self.assertEqual(rc, 0)
        payload = json.loads(json_out.getvalue())
        self.assertEqual(payload["sequence"], ["B1", "A1", "A2", "B2"])
        self.assertTrue(payload["cancels_linear_drift"])

        text_out = io.StringIO()
        with contextlib.redirect_stdout(text_out):
            rc = schedule_main(["--order", "abba", "--rounds", "2", "--format", "text"])
        self.assertEqual(rc, 0)
        self.assertIn("A1 -> B1 -> B2 -> A2", text_out.getvalue())
        self.assertIn("+0.00", text_out.getvalue())

    def test_notes_order_tag_does_not_split_config_fingerprint(self):
        meta = {
            "target_process": {"name": "Game.exe", "steam_app_id": "3240220", "compat_tool": "GE-Proton11"},
            "system": {"distro": "Fedora Linux 45", "kernel": "7.3.9"},
            "gpu": {"driver_version": "620.85.02"},
        }
        sess_1 = Session(
            session_id="s1",
            session_dir=Path("/tmp/s1"),
            samples_path=Path("/tmp/s1/samples.csv"),
            timestamps_ms=[0, 1000],
            metrics={},
            metadata=meta,
            events=[],
            tags={"engine": "on", "notes": "order=abba;slot=1/4;arm=A1"},
        )
        sess_2 = Session(
            session_id="s2",
            session_dir=Path("/tmp/s2"),
            samples_path=Path("/tmp/s2/samples.csv"),
            timestamps_ms=[0, 1000],
            metrics={},
            metadata=meta,
            events=[],
            tags={"engine": "on", "notes": "order=abba;slot=4/4;arm=A2"},
        )
        self.assertEqual(config_fingerprint(sess_1), config_fingerprint(sess_2))


class RunOverheadScriptTests(unittest.TestCase):
    def test_bash_syntax_and_help(self):
        syn = subprocess.run(["bash", "-n", str(RUNNER_SCRIPT)], capture_output=True, text=True)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        hlp = subprocess.run(["bash", str(RUNNER_SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(hlp.returncode, 0, hlp.stderr)
        for flag in ("--order", "--mode", "--cooldown", "--dry-run"):
            self.assertIn(flag, hlp.stdout)

    def test_dry_run_overhead_abba_has_no_side_effects(self):
        with TemporaryDirectory() as tmpdir:
            res = subprocess.run(
                [
                    "bash",
                    str(RUNNER_SCRIPT),
                    "--dry-run",
                    "--order",
                    "abba",
                    "--rounds",
                    "2",
                    "--cooldown",
                    "15",
                ],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                env={
                    **dict(__import__("os").environ),
                    "PYTHONPATH": str(REPO_ROOT),
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("A1 -> B1 -> B2 -> A2", res.stdout)
            self.assertIn("+0.00", res.stdout)
            self.assertIn("Cooldown: 15s", res.stdout)
            self.assertIn("Arm A tags: engine=off", res.stdout)
            self.assertIn("Arm B tags: engine=on", res.stdout)
            self.assertFalse((Path(tmpdir) / "sessions_overhead").exists())

    def test_dry_run_ab_mode_displays_arm_tags_and_schedule(self):
        res = subprocess.run(
            [
                "bash",
                str(RUNNER_SCRIPT),
                "--dry-run",
                "--mode",
                "ab",
                "--order",
                "abba",
                "--rounds",
                "4",
                "--arm-a-tag",
                "dlss=off",
                "--arm-b-tag",
                "dlss=quality",
                "--extra-tag",
                "preset=high",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("A1 -> B1 -> B2 -> A2 -> A3 -> B3 -> B4 -> A4", res.stdout)
        self.assertIn("Mode: ab", res.stdout)
        self.assertIn("dlss=off", res.stdout)
        self.assertIn("dlss=quality", res.stdout)
        self.assertIn("preset=high", res.stdout)

    def test_invalid_flags_exit_nonzero(self):
        bad_invocations = [
            ["--dry-run", "--order", "xyz"],
            ["--dry-run", "--mode", "foo"],
            ["--dry-run", "--rounds", "0"],
            ["--dry-run", "--mode", "ab", "--arm-a-tag", "badtag"],
            ["--dry-run", "--arm-a-tag", "dlss=off"],
            ["--unknown-flag"],
        ]
        for args in bad_invocations:
            res = subprocess.run(
                ["bash", str(RUNNER_SCRIPT), *args],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0, f"Expected failure for {args}: {res.stdout}")
