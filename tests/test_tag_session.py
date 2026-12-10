import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from tools.session_io import load_session
from tools.tag_session import main


class TagSessionCliTests(unittest.TestCase):
    def _create_session(self, root: Path, name: str = "session_test") -> Path:
        session_dir = root / name
        session_dir.mkdir()
        (session_dir / "samples.csv").write_text(
            "timestamp_ms,cpu_usage_percent\n0,10.0\n250,20.0\n",
            encoding="utf-8",
        )
        (session_dir / "events.csv").write_text(
            "timestamp_ms,event,details\n250,process_exit,pid=123\n",
            encoding="utf-8",
        )
        (session_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": name,
                    "target_process": {"pid": 123, "name": "game.exe"},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return session_dir

    def test_add_update_remove_and_show_tags(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))

            rc_add = main([str(session_dir), "dlss=quality", "rt=1", "gpu_cap=90.5", "preset=high"])
            self.assertEqual(rc_add, 0)

            tags_file = session_dir / "tags.json"
            self.assertEqual(
                json.loads(tags_file.read_text(encoding="utf-8")),
                {"dlss": "quality", "gpu_cap": "90.5", "preset": "high", "rt": "1"},
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc_update = main(
                    [
                        str(session_dir),
                        "--remove",
                        "rt",
                        "--remove",
                        "nonexistent",
                        "dlss=off",
                        "--show",
                    ]
                )
            self.assertEqual(rc_update, 0)
            self.assertEqual(
                json.loads(output.getvalue()),
                {"dlss": "off", "gpu_cap": "90.5", "preset": "high"},
            )
            self.assertEqual(load_session(session_dir).tags, {"dlss": "off", "gpu_cap": "90.5", "preset": "high"})

    def test_show_only_does_not_create_tags_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = main([str(session_dir), "--show"])

            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(output.getvalue()), {})
            self.assertFalse((session_dir / "tags.json").exists())

    def test_rejects_invalid_keys_or_syntax_without_leaving_temp_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))
            main([str(session_dir), "valid.key-1=ok"])

            for bad_args in (
                ["BadKey=1"],
                ["--", "-flag=1"],
                ["bad key=1"],
                ["bad/key=1"],
                ["missing_equals"],
                ["dlss="],
                ["dlss=   "],
                ["--remove", "InvalidKey"],
            ):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        main([str(session_dir), *bad_args])

            self.assertEqual(
                json.loads((session_dir / "tags.json").read_text(encoding="utf-8")),
                {"valid.key-1": "ok"},
            )
            tmp_leftovers = [p for p in session_dir.iterdir() if ".tmp" in p.name]
            self.assertEqual(tmp_leftovers, [])

    def test_trims_whitespace_in_tag_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))
            rc = main([str(session_dir), "dlss= on ", "notes=  first run  "])

            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads((session_dir / "tags.json").read_text(encoding="utf-8")),
                {"dlss": "on", "notes": "first run"},
            )

    def test_requires_samples_csv_in_session_dir(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            non_session_dir = Path(temp_dir) / "sessions"
            non_session_dir.mkdir()

            with self.assertRaises(SystemExit):
                main([str(non_session_dir), "dlss=on"])

            self.assertFalse((non_session_dir / "tags.json").exists())

    def test_remove_nonexistent_key_does_not_create_tags_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))
            rc = main([str(session_dir), "--remove", "missing"])

            self.assertEqual(rc, 0)
            self.assertFalse((session_dir / "tags.json").exists())

    def test_never_modifies_raw_session_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_dir = self._create_session(Path(temp_dir))
            tracked = [
                session_dir / "samples.csv",
                session_dir / "events.csv",
                session_dir / "metadata.json",
            ]
            before = {
                path: (path.read_bytes(), os.stat(path).st_mtime_ns)
                for path in tracked
            }

            main([str(session_dir), "game=elden-ring", "dlss=on"])
            main([str(session_dir), "--remove", "dlss", "notes=first run"])

            for path, (content, mtime_ns) in before.items():
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(os.stat(path).st_mtime_ns, mtime_ns)


if __name__ == "__main__":
    unittest.main()
