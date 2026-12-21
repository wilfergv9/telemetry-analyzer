import json
import math
import tempfile
import unittest
from pathlib import Path

from tools.session_io import (
    ConfigFingerprint,
    Session,
    SessionEvent,
    config_fingerprint,
    game_id,
    latest_session,
    load_session,
    same_configuration,
)


class LoadSessionTests(unittest.TestCase):
    def test_loads_folder_session_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_folder"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,cpu_usage_percent,process_threads\n"
                "1000,42.5,8\n"
                "1250,N/D,N/D\n",
                encoding="utf-8",
            )
            (session_dir / "metadata.json").write_text(
                '{"session_id":"session-from-metadata"}',
                encoding="utf-8",
            )
            (session_dir / "events.csv").write_text(
                "timestamp_ms,event,details\n"
                "1500,process_exit,process ended\n",
                encoding="utf-8",
            )

            session = load_session(session_dir)

        self.assertIsInstance(session, Session)
        self.assertEqual(session.session_id, "session-from-metadata")
        self.assertEqual(session.timestamps_ms, [1000, 1250])
        self.assertEqual(session.metrics["cpu_usage_percent"][0], 42.5)
        self.assertTrue(math.isnan(session.metrics["cpu_usage_percent"][1]))
        self.assertEqual(
            session.events,
            [SessionEvent(1500, "process_exit", "process ended")],
        )

    def test_metadata_and_events_are_optional(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_minimal"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text(
                "timestamp_ms,ram_used_mb\n0,123.0\n",
                encoding="utf-8",
            )

            session = load_session(session_dir)

        self.assertEqual(session.session_id, "session_minimal")
        self.assertIsNone(session.metadata)
        self.assertEqual(session.events, [])

    def test_loads_legacy_event_sidecar(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            samples_path = Path(temp_dir) / "session_legacy.csv"
            samples_path.write_text(
                "timestamp_ms,ram_used_mb\n0,123.0\n",
                encoding="utf-8",
            )
            samples_path.with_name("session_legacy_events.csv").write_text(
                "timestamp_ms,event,details\n100,marker,legacy event\n",
                encoding="utf-8",
            )

            session = load_session(samples_path)

        self.assertEqual(session.session_id, "session_legacy")
        self.assertIsNone(session.metadata)
        self.assertEqual(session.events, [SessionEvent(100, "marker", "legacy event")])

    def test_rejects_empty_sample_timestamp(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            samples_path = Path(temp_dir) / "session_bad.csv"
            samples_path.write_text("timestamp_ms,cpu_usage_percent\n,42.5\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Empty 'timestamp_ms' at line 2"):
                load_session(samples_path)

    def test_latest_session_raises_when_no_sessions_exist(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(FileNotFoundError):
                latest_session(temp_dir)

    def test_loads_tags_when_present_and_defaults_to_empty(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tagged_dir = Path(temp_dir) / "session_tagged"
            tagged_dir.mkdir()
            (tagged_dir / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
            (tagged_dir / "tags.json").write_text(
                '{"proton":"GE-11","dlss":"on"}\n',
                encoding="utf-8",
            )

            legacy_dir = Path(temp_dir) / "session_no_tags"
            legacy_dir.mkdir()
            (legacy_dir / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")

            tagged = load_session(tagged_dir)
            untagged = load_session(legacy_dir)

        self.assertEqual(tagged.tags, {"dlss": "on", "proton": "GE-11"})
        self.assertEqual(untagged.tags, {})

    def test_rejects_invalid_tags_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for idx, content in enumerate(
                [
                    '{"BadKey":"1"}',
                    '{"-flag":"1"}',
                    '{"dlss":""}',
                    '{"dlss":"   "}',
                    '{"dlss":123}',
                ]
            ):
                session_dir = Path(temp_dir) / f"session_bad_tags_{idx}"
                session_dir.mkdir()
                (session_dir / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
                (session_dir / "tags.json").write_text(content, encoding="utf-8")

                with self.assertRaises(ValueError):
                    load_session(session_dir)

    def test_load_tags_strips_whitespace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = Path(temp_dir) / "session_trimmed_tags"
            session_dir.mkdir()
            (session_dir / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
            (session_dir / "tags.json").write_text('{"dlss":" on "}', encoding="utf-8")

            session = load_session(session_dir)

        self.assertEqual(session.tags, {"dlss": "on"})


def _make_session(
    metadata: dict | None = None,
    tags: dict[str, str] | None = None,
) -> Session:
    return Session(
        session_id="session_test",
        session_dir=Path("session_test"),
        samples_path=Path("session_test/samples.csv"),
        timestamps_ms=[0],
        metrics={},
        metadata=metadata,
        events=[],
        tags=tags or {},
    )


class GameIdTests(unittest.TestCase):
    def test_uses_steam_app_id_when_available(self):
        session = _make_session(
            metadata={
                "target_process": {
                    "pid": 123,
                    "name": "Game-Win64-Shipping.exe",
                    "steam_app_id": "1245620",
                }
            }
        )

        identity = game_id(session)
        gid, display_name = identity

        self.assertEqual(gid, "steam:1245620")
        self.assertEqual(display_name, "Game-Win64-Shipping.exe")
        self.assertEqual(identity.game_id, "steam:1245620")
        self.assertEqual(identity.display_name, "Game-Win64-Shipping.exe")

    def test_legacy_session_without_steam_app_id_normalizes_executable_name(self):
        win_session = _make_session(
            metadata={"target_process": {"pid": 123, "name": "Game-Win64-Shipping.exe"}}
        )
        linux_session = _make_session(
            metadata={"target_process": {"pid": 456, "name": "vkcube"}}
        )

        self.assertEqual(game_id(win_session), ("game-win64-shipping", "Game-Win64-Shipping.exe"))
        self.assertEqual(game_id(linux_session), ("vkcube", "vkcube"))

    def test_missing_metadata_or_target_process_falls_back_to_unknown(self):
        self.assertEqual(game_id(_make_session(metadata=None)), ("unknown", "unknown"))
        self.assertEqual(
            game_id(_make_session(metadata={"target_process": None})),
            ("unknown", "unknown"),
        )

    def test_game_tag_overrides_steam_app_id_and_executable_name(self):
        session = _make_session(
            metadata={
                "target_process": {
                    "pid": 123,
                    "name": "Launcher.exe",
                    "steam_app_id": "999",
                }
            },
            tags={"game": "elden-ring"},
        )

        self.assertEqual(game_id(session), ("elden-ring", "elden-ring"))

    def test_prefers_primary_process_name_over_wrapper_name(self):
        session = _make_session(
            metadata={
                "target_process": {
                    "pid": 100,
                    "name": "reaper",
                    "primary_process_name": "SampleGame.exe",
                }
            }
        )
        self.assertEqual(game_id(session), ("samplegame", "SampleGame.exe"))

        with_steam = _make_session(
            metadata={
                "target_process": {
                    "pid": 100,
                    "name": "reaper",
                    "primary_process_name": "SampleGame.exe",
                    "steam_app_id": "3240220",
                }
            }
        )
        self.assertEqual(game_id(with_steam), ("steam:3240220", "SampleGame.exe"))

        with_tag = _make_session(
            metadata={
                "target_process": {
                    "pid": 100,
                    "name": "reaper",
                    "primary_process_name": "SampleGame.exe",
                    "steam_app_id": "3240220",
                }
            },
            tags={"game": "custom-game"},
        )
        self.assertEqual(game_id(with_tag), ("custom-game", "custom-game"))


class ConfigFingerprintTests(unittest.TestCase):
    def test_extracts_fingerprint_and_ignores_tag_insertion_order(self):
        session_a = _make_session(
            metadata={
                "gpu": {"vendor": "nvidia", "driver_version": "565.77"},
                "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
                "target_process": {
                    "pid": 100,
                    "name": "game.exe",
                    "compat_tool": "GE-Proton11-17-x86_64",
                },
            },
            tags={"preset": "high", "dlss": "quality"},
        )
        session_b = _make_session(
            metadata={
                "gpu": {"vendor": "nvidia", "driver_version": "565.77"},
                "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
                "target_process": {
                    "pid": 200,
                    "name": "game.exe",
                    "compat_tool": "GE-Proton11-17-x86_64",
                },
            },
            tags={"dlss": "quality", "preset": "high"},
        )

        fp_a = config_fingerprint(session_a)

        self.assertIsInstance(fp_a, ConfigFingerprint)
        self.assertEqual(fp_a.gpu_driver, "565.77")
        self.assertEqual(fp_a.kernel, "6.11.5")
        self.assertEqual(fp_a.distro, "Fedora Linux 41")
        self.assertEqual(fp_a.compat_tool, "GE-Proton11-17-x86_64")
        self.assertEqual(fp_a.tags, (("dlss", "quality"), ("preset", "high")))
        self.assertTrue(same_configuration(session_a, session_b))
        self.assertEqual({fp_a: 1}[config_fingerprint(session_b)], 1)

    def test_same_configuration_detects_differences_and_handles_legacy_sessions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            legacy_a = Path(temp_dir) / "session_legacy_a"
            legacy_a.mkdir()
            (legacy_a / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
            (legacy_a / "metadata.json").write_text(
                json.dumps(
                    {
                        "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
                        "gpu": {"driver_version": "565.77"},
                        "target_process": {"pid": 1, "name": "vkcube"},
                    }
                ),
                encoding="utf-8",
            )

            legacy_b = Path(temp_dir) / "session_legacy_b"
            legacy_b.mkdir()
            (legacy_b / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")
            (legacy_b / "metadata.json").write_text(
                json.dumps(
                    {
                        "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
                        "gpu": {"driver_version": "565.77"},
                        "target_process": {"pid": 2, "name": "vkcube", "compat_tool": None},
                    }
                ),
                encoding="utf-8",
            )

            no_meta = Path(temp_dir) / "session_no_meta"
            no_meta.mkdir()
            (no_meta / "samples.csv").write_text("timestamp_ms,ram_used_mb\n0,100.0\n", encoding="utf-8")

            s_a = load_session(legacy_a)
            s_b = load_session(legacy_b)
            s_c = load_session(no_meta)

        self.assertTrue(same_configuration(s_a, s_b))
        self.assertFalse(same_configuration(s_a, s_c))

        diff_driver = _make_session(
            metadata={"gpu": {"driver_version": "570.00"}, "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"}}
        )
        same_base = _make_session(
            metadata={"gpu": {"driver_version": "565.77"}, "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"}}
        )
        diff_tag = _make_session(
            metadata={"gpu": {"driver_version": "565.77"}, "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"}},
            tags={"dlss": "off"},
        )
        self.assertFalse(same_configuration(same_base, diff_driver))
        self.assertFalse(same_configuration(same_base, diff_tag))

    def test_same_configuration_ignores_non_config_tags_game_and_notes(self):
        base_meta = {
            "gpu": {"driver_version": "565.77"},
            "system": {"kernel": "6.11.5", "distro": "Fedora Linux 41"},
            "target_process": {"pid": 1, "name": "vkcube"},
        }
        session_plain = _make_session(metadata=base_meta, tags={"dlss": "quality"})
        session_annotated = _make_session(
            metadata=base_meta,
            tags={"dlss": "quality", "game": "my-game", "notes": "run 1"},
        )
        session_diff_game = _make_session(
            metadata=base_meta,
            tags={"dlss": "quality", "game": "other-game", "notes": "run 2"},
        )
        session_diff_config_tag = _make_session(
            metadata=base_meta,
            tags={"dlss": "off", "game": "my-game", "notes": "run 1"},
        )

        self.assertEqual(config_fingerprint(session_annotated).tags, (("dlss", "quality"),))
        self.assertEqual(session_annotated.tags["game"], "my-game")
        self.assertEqual(session_annotated.tags["notes"], "run 1")
        self.assertTrue(same_configuration(session_plain, session_annotated))
        self.assertTrue(same_configuration(session_annotated, session_diff_game))
        self.assertFalse(same_configuration(session_annotated, session_diff_config_tag))


if __name__ == "__main__":
    unittest.main()
