import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.compare_sessions import _render_markdown
from tools.comparison import compare_groups, evaluate_baseline, group_sessions_by_config
from tools.config_profile import (
    DEFAULT_SNAPSHOT_MAX_BYTES,
    FileHashRecord,
    KeyValueIniConfigParser,
    ParserRegistry,
    SettingValue,
    capture_file_hash,
    copy_selective_snapshot,
    extract_grouping_settings,
    find_layer_conflicts,
    load_game_config,
    normalize_setting_value,
    resolve_config_profile,
    save_game_config,
)
from tools.session_io import Session, config_fingerprint, load_session, session_config_context


def _make_session(
    session_id: str,
    *,
    timestamps_ms: list[int] | None = None,
    compat_tool: str | None = "GE-Proton11-17-x86_64",
    driver: str | None = "565.77",
    kernel: str | None = "6.11.5",
    distro: str | None = "Fedora Linux 41",
    steam_app_id: str | None = "1245620",
    tags: dict[str, str] | None = None,
    game_config: dict | None = None,
    samples_path: Path | None = None,
) -> Session:
    if timestamps_ms is None:
        timestamps_ms = [i * 15_000 for i in range(21)]
    path = samples_path or (Path(session_id) / "samples.csv")
    return Session(
        session_id=session_id,
        session_dir=path.parent,
        samples_path=path,
        timestamps_ms=timestamps_ms,
        metrics={"gpu_usage_percent": [60.0] * len(timestamps_ms)},
        metadata={
            "schema_version": 1,
            "session_id": session_id,
            "system": {"kernel": kernel, "distro": distro},
            "gpu": {"vendor": "nvidia", "driver_version": driver},
            "target_process": {
                "pid": 100,
                "name": "Game.exe",
                "steam_app_id": steam_app_id,
                "compat_tool": compat_tool,
            },
        },
        events=[],
        tags=tags or {},
        game_config=game_config,
    )


class ConfigContractAndValidationTests(unittest.TestCase):
    def test_validates_setting_value_and_distinguishes_false_zero_from_unknown(self):
        false_val = SettingValue(value=False, status="detected", source="config_file")
        zero_val = SettingValue(value=0, status="detected", source="config_file")
        unknown_val = SettingValue(value=None, status="unknown", source=None)

        self.assertIs(false_val.value, False)
        self.assertEqual(zero_val.value, 0)
        self.assertIsNone(unknown_val.value)

        with self.assertRaises(ValueError):
            SettingValue(value=None, status="detected", source="config_file")
        with self.assertRaises(ValueError):
            SettingValue(value=False, status="unknown", source=None)
        with self.assertRaises(ValueError):
            SettingValue(value=math.nan, status="detected", source="config_file")
        with self.assertRaises(ValueError):
            SettingValue(value=True, status="bogus", source="config_file")

    def test_rejects_personal_or_absolute_paths_in_file_hashes(self):
        for bad_id in ("/home/user/.config/game.ini", "../secret.ini", "C:\\game\\cfg.ini", ""):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    FileHashRecord(file_id=bad_id, sha256_start="abc", sha256_end="abc")


class StrategyAndRegistryTests(unittest.TestCase):
    def test_registry_matches_steam_app_id_even_under_game_tag_override(self):
        parser = KeyValueIniConfigParser(
            supported_steam_app_ids=("3240220",),
            config_file_id="settings.ini",
        )
        registry = ParserRegistry()
        registry.register(parser)

        session = _make_session(
            "s1",
            steam_app_id="3240220",
            tags={"game": "Custom GTA Name"},
        )
        context = session_config_context(session)
        self.assertEqual(context.game_id, "Custom GTA Name")
        self.assertEqual(context.steam_app_id, "3240220")

        matched = registry.get_parser(context)
        self.assertIs(matched, parser)
        assert matched is not None

        ini_text = (
            "[Graphics]\n"
            "VSync = false\n"
            "DLSSMode = quality\n"
            "RayTracing = off\n"
            "ResolutionWidth = 1920\n"
            "ResolutionHeight = 1080\n"
            "FPSLimit = 0\n"
        )
        parsed = matched.parse({"settings.ini": ini_text})
        self.assertEqual(parsed.parser_id, "key_value_ini")
        self.assertEqual(parsed.parser_version, "1.0.0")
        self.assertEqual(parsed.settings["vsync"].value, False)
        self.assertEqual(parsed.settings["vsync"].status, "detected")
        self.assertEqual(parsed.settings["dlss_mode"].value, "quality")
        self.assertEqual(parsed.settings["ray_tracing"].value, False)
        self.assertEqual(parsed.settings["resolution"].value, "1920x1080")
        self.assertEqual(parsed.settings["fps_limit"].value, 0)

        other_context = session_config_context(_make_session("s2", steam_app_id="999999"))
        self.assertIsNone(registry.get_parser(other_context))

    def test_precedence_preserves_detected_layer_under_manual_override_and_persists(self):
        with TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_20261212_100000"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
            (session_dir / "tags.json").write_text(
                json.dumps({"vsync": "manual_off", "game": "my-game", "notes": "ignore"}),
                encoding="utf-8",
            )

            parser = KeyValueIniConfigParser(supported_steam_app_ids=("1245620",))
            parsed = parser.parse({"settings.ini": "[Graphics]\nVSync = true\nDLSS = quality\n"})
            profile = resolve_config_profile(
                tags={"vsync": "manual_off", "game": "my-game", "notes": "ignore"},
                parsed=parsed,
                include_canonical_unknowns=True,
            )

            # Effective uses manual override, while layers keeps both detected and manual
            vsync_entry = profile.settings["vsync"]
            self.assertEqual(vsync_entry.effective.value, "manual_off")
            self.assertEqual(vsync_entry.effective.status, "manual")
            self.assertEqual(vsync_entry.layers["detected"].value, True)
            self.assertEqual(vsync_entry.layers["manual"].value, "manual_off")

            self.assertEqual(profile.settings["dlss_mode"].effective.value, "quality")
            self.assertEqual(profile.settings["ray_tracing"].effective.status, "unknown")
            self.assertIsNone(profile.settings["ray_tracing"].effective.value)
            self.assertNotIn("game", profile.settings)
            self.assertNotIn("notes", profile.settings)

            save_game_config(session_dir / "game_config.json", profile)
            loaded_raw = load_game_config(session_dir / "game_config.json")
            self.assertIsNotNone(loaded_raw)
            session = load_session(session_dir)
            self.assertIsNotNone(session.game_config)


class IntegrityAndSnapshotsTests(unittest.TestCase):
    def test_file_hashes_detect_in_session_edits_and_never_split_fingerprint_groups(self):
        with TemporaryDirectory() as temp_dir:
            cfg = Path(temp_dir) / "settings.ini"
            cfg.write_text("[Graphics]\nVSync = true\n", encoding="utf-8")
            start_rec = capture_file_hash("settings.ini", cfg)
            self.assertFalse(start_rec.changed_during_session)

            # Mutate file during session
            cfg.write_text("[Graphics]\nVSync = true\nCameraBob = 0\n", encoding="utf-8")
            end_rec = capture_file_hash("settings.ini", cfg, sha256_start=start_rec.sha256_start)
            self.assertTrue(end_rec.changed_during_session)
            self.assertNotEqual(end_rec.sha256_start, end_rec.sha256_end)

            snap_dir = Path(temp_dir) / "config_snapshots"
            copied = copy_selective_snapshot(
                "settings.ini",
                cfg,
                snap_dir,
                allowed_file_ids=("settings.ini",),
                max_bytes=DEFAULT_SNAPSHOT_MAX_BYTES,
            )
            self.assertTrue(copied.is_file())
            with self.assertRaises(ValueError):
                copy_selective_snapshot(
                    "other.ini", cfg, snap_dir, allowed_file_ids=("settings.ini",)
                )
            with self.assertRaises(ValueError):
                copy_selective_snapshot(
                    "settings.ini", cfg, snap_dir, allowed_file_ids=("settings.ini",), max_bytes=5
                )

            gc_a = resolve_config_profile(
                parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
                file_hashes=[start_rec],
            ).to_dict()
            gc_b = resolve_config_profile(
                parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
                file_hashes=[end_rec],
            ).to_dict()

            s_a = _make_session("sa", game_config=gc_a, samples_path=Path(temp_dir) / "sa" / "samples.csv")
            s_b = _make_session("sb", game_config=gc_b, samples_path=Path(temp_dir) / "sb" / "samples.csv")
            # Hash differences must NOT fragment configuration grouping
            self.assertEqual(config_fingerprint(s_a), config_fingerprint(s_b))
            self.assertEqual(len(group_sessions_by_config([s_a, s_b])), 1)
            self.assertEqual(extract_grouping_settings(gc_a), (("vsync", "true"),))


class ResponsibleComparisonSemanticsTests(unittest.TestCase):
    def test_identical_vs_indeterminate_for_unknown_compat_and_changed_hashes(self):
        # All fields known and matching -> identical
        known_a = _make_session("ka", samples_path=Path("ka/samples.csv"))
        known_b = _make_session("kb", samples_path=Path("kb/samples.csv"))
        identical_report = compare_groups([known_a], [known_b], mode="pair")
        self.assertEqual(identical_report["context_status"], "identical")
        self.assertIn("Identical configuration context.", _render_markdown(identical_report))

        # Two sessions both lacking compat_tool (unknown == unknown) -> indeterminate, never identical
        unk_a = _make_session("ua", compat_tool=None, samples_path=Path("ua/samples.csv"))
        unk_b = _make_session("ub", compat_tool=None, samples_path=Path("ub/samples.csv"))
        indet_report = compare_groups([unk_a], [unk_b], mode="pair")
        self.assertEqual(indet_report["context_status"], "indeterminate")
        self.assertIn("compat_tool", indet_report["context_details"]["unknown_fields"])
        self.assertTrue(
            any("indeterminate" in line.lower() for line in indet_report["limits"])
        )
        md = _render_markdown(indet_report)
        self.assertIn("context equivalence is indeterminate", md)
        self.assertNotIn("Identical configuration context.", md)

        # Identical settings, but file hash differs between A and B -> indeterminate with hash limit
        gc_a = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
            file_hashes=[FileHashRecord("settings.ini", "h1", "h1", False)],
        ).to_dict()
        gc_b = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
            file_hashes=[FileHashRecord("settings.ini", "h2", "h2", False)],
        ).to_dict()
        ha = _make_session("ha", game_config=gc_a, samples_path=Path("ha/samples.csv"))
        hb = _make_session("hb", game_config=gc_b, samples_path=Path("hb/samples.csv"))
        hash_report = compare_groups([ha], [hb], mode="pair")
        self.assertEqual(hash_report["context_status"], "indeterminate")
        self.assertTrue(
            any("file hashes differ" in line.lower() for line in hash_report["limits"])
        )

    def test_different_false_vs_unknown_and_multiple_confounders_warn_without_blocking(self):
        gc_a = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse(
                {"settings.ini": "[Graphics]\nVSync=false\nDLSSMode=quality\n"}
            ),
        ).to_dict()
        gc_b = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse(
                {"settings.ini": "[Graphics]\nDLSSMode=performance\n"}
            ),
        ).to_dict()

        s_a = _make_session(
            "a",
            compat_tool="GE-Proton11-17",
            game_config=gc_a,
            samples_path=Path("a/samples.csv"),
        )
        s_b = _make_session(
            "b",
            compat_tool="Proton Experimental",
            game_config=gc_b,
            samples_path=Path("b/samples.csv"),
        )

        report = compare_groups([s_a], [s_b], mode="pair")
        self.assertEqual(report["context_status"], "different")
        # compat_tool + setting.dlss_mode + setting.vsync (false vs unknown/None) = 3 differences
        self.assertEqual(report["context_details"]["confounder_count"], 3)
        self.assertTrue(report["context_details"]["multiple_confounders"])
        self.assertTrue(len(report["metric_diffs"]) > 0)
        self.assertTrue(
            any("multiple configuration variables changed simultaneously" in line.lower() for line in report["limits"])
        )

    def test_baseline_surfaces_context_status_and_in_session_hash_warning(self):
        gc_ref = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
            file_hashes=[FileHashRecord("settings.ini", "h1", "h1", False)],
        ).to_dict()
        gc_target_changed = resolve_config_profile(
            parsed=KeyValueIniConfigParser(supported_game_ids=("g",)).parse({"settings.ini": "[Graphics]\nVSync=true\n"}),
            file_hashes=[FileHashRecord("settings.ini", "h1", "h2", True)],
        ).to_dict()

        refs = [
            _make_session(f"r{i}", game_config=gc_ref, samples_path=Path(f"r{i}/samples.csv"))
            for i in range(5)
        ]
        target = _make_session(
            "t",
            game_config=gc_target_changed,
            samples_path=Path("t/samples.csv"),
        )

        baseline = evaluate_baseline(target, refs)
        self.assertEqual(baseline["context_status"], "indeterminate")
        self.assertTrue(
            any("changed during session" in line.lower() for line in baseline["limits"])
        )

    def test_scalar_normalization_and_grouping_equivalence(self):
        self.assertEqual(normalize_setting_value("fps_limit", "none"), 0)
        self.assertEqual(normalize_setting_value("fps_limit", "off"), 0)
        self.assertEqual(normalize_setting_value("fps_limit", "0"), 0)
        self.assertEqual(normalize_setting_value("fps_limit", 0), 0)
        self.assertEqual(normalize_setting_value("fps_limit", "72"), 72)
        self.assertIs(normalize_setting_value("vsync", "off"), False)
        self.assertIs(normalize_setting_value("vsync", "on"), True)
        self.assertEqual(normalize_setting_value("vsync", "manual_off"), "manual_off")
        self.assertEqual(normalize_setting_value("dlss_mode", "Quality"), "quality")
        self.assertEqual(normalize_setting_value("refresh_rate_hz", "144Hz"), 144)

        parser = KeyValueIniConfigParser(supported_game_ids=("g",))
        gc_detected = resolve_config_profile(
            parsed=parser.parse({"settings.ini": "[Graphics]\nFPSLimit=0\nVSync=false\n"})
        ).to_dict()
        gc_manual_equiv = resolve_config_profile(
            tags={"fps_limit": "none", "vsync": "off"}
        ).to_dict()
        self.assertEqual(
            extract_grouping_settings(gc_detected),
            extract_grouping_settings(gc_manual_equiv),
        )

    def test_layer_conflicts_and_thermal_context_warnings_in_compare_groups(self):
        parser = KeyValueIniConfigParser(supported_game_ids=("g",))
        parsed = parser.parse({"settings.ini": "[Graphics]\nFPSLimit=0\nVSync=false\n"})

        gc_equiv = resolve_config_profile(
            tags={"fps_limit": "none", "vsync": "off"},
            parsed=parsed,
        ).to_dict()
        self.assertEqual(find_layer_conflicts(gc_equiv), [])

        gc_conflict = resolve_config_profile(
            tags={"fps_limit": "72", "vsync": "off"},
            parsed=parsed,
        ).to_dict()
        conflicts = find_layer_conflicts(gc_conflict)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["setting"], "fps_limit")
        self.assertEqual(conflicts[0]["manual"], 72)
        self.assertEqual(conflicts[0]["detected"], 0)
        self.assertEqual(conflicts[0]["layer"], "detected")

        s_a = _make_session(
            "sa",
            game_config=gc_conflict,
            tags={"gpu_driver": "999.00"},
            samples_path=Path("sa/samples.csv"),
        )
        s_a.metrics["gpu_temp_celsius"] = [60.0] * len(s_a.timestamps_ms)
        s_a.metrics["gpu_throttle_reasons"] = [0.0] * len(s_a.timestamps_ms)

        s_b = _make_session(
            "sb",
            game_config=gc_conflict,
            tags={"gpu_driver": "999.00"},
            samples_path=Path("sb/samples.csv"),
        )
        s_b.metrics["gpu_temp_celsius"] = [70.0] * len(s_b.timestamps_ms)
        s_b.metrics["gpu_throttle_reasons"] = [float(0x20)] * len(s_b.timestamps_ms)

        report = compare_groups([s_a], [s_b], mode="pair")
        self.assertEqual(report["context_status"], "indeterminate")
        self.assertTrue(len(report["context_details"]["layer_conflicts"]) >= 2)
        self.assertTrue(
            any(
                item["setting"] == "gpu_driver" and item["layer"] == "metadata.json"
                for item in report["context_details"]["layer_conflicts"]
            )
        )
        self.assertEqual(
            report["context_details"]["thermal_context"]["thermal_throttling_sessions"],
            ["sb"],
        )
        self.assertEqual(
            report["context_details"]["thermal_context"]["start_temp_gap_c"],
            10.0,
        )
        self.assertTrue(any("layer conflicts" in line.lower() for line in report["limits"]))
        self.assertTrue(any("thermal throttling" in line.lower() for line in report["limits"]))
        self.assertTrue(any("initial gpu temperature" in line.lower() for line in report["limits"]))


if __name__ == "__main__":
    unittest.main()
