import math
import tempfile
import unittest
from pathlib import Path

from tools.session_io import Session, SessionEvent, latest_session, load_session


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


if __name__ == "__main__":
    unittest.main()
