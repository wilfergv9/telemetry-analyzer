"""Read, update, and display per-session tags in tags.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tools.session_io import load_tags, save_tags, validate_tag_key, validate_tag_value


def _parse_assignment(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise ValueError(f"Invalid tag '{raw}': expected key=value.")
    key, value = raw.split("=", 1)
    return validate_tag_key(key), validate_tag_value(key, value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage tags.json inside a Telemetry Analyzer session folder."
    )
    parser.add_argument("session_dir", help="path to the session folder")
    parser.add_argument(
        "assignments",
        nargs="*",
        help="tag assignments in key=value form (keys matching [a-z0-9][a-z0-9_.-]*)",
    )
    parser.add_argument(
        "--remove",
        action="append",
        default=[],
        metavar="KEY",
        help="remove a tag key if present (may be repeated)",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="print the current tags.json contents as JSON",
    )
    args = parser.parse_args(argv)

    if not args.assignments and not args.remove and not args.show:
        parser.error("Provide at least one key=value tag, --remove, or --show.")

    session_dir = Path(args.session_dir)
    if not session_dir.is_dir():
        sys.exit(f"Session directory does not exist: '{session_dir}'.")
    if not (session_dir / "samples.csv").is_file():
        sys.exit(f"Not a valid session directory (missing 'samples.csv'): '{session_dir}'.")

    try:
        removals = [validate_tag_key(key) for key in args.remove]
        updates = [_parse_assignment(item) for item in args.assignments]
    except ValueError as exc:
        sys.exit(str(exc))

    tags_path = session_dir / "tags.json"
    try:
        tags = load_tags(tags_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        sys.exit(f"Failed to read '{tags_path}': {exc}")

    if removals or updates:
        updated = dict(tags)
        for key in removals:
            updated.pop(key, None)
        for key, value in updates:
            updated[key] = value
        if updated != tags:
            try:
                save_tags(tags_path, updated)
            except (OSError, ValueError) as exc:
                sys.exit(f"Failed to write '{tags_path}': {exc}")
            tags = updated

    if args.show:
        print(json.dumps(dict(sorted(tags.items())), indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
