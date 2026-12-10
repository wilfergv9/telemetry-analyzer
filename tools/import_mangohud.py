"""Import per-frame frametimes from a MangoHud CSV log into a session's frames.csv."""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from tools.session_io import load_session, session_time_window

_FILENAME_TIMESTAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})")


def _parse_mangohud_csv(mangohud_path: Path) -> tuple[list[float], list[float]]:
    """Parse a 3-line-header MangoHud CSV and return (relative_ms, frametimes_ms)."""
    with open(mangohud_path, newline="", encoding="utf-8") as file:
        reader = csv.reader(file)
        meta_header = next(reader, None)
        meta_values = next(reader, None)
        columns_row = next(reader, None)

        if (
            not meta_header
            or not any(cell.strip() for cell in meta_header)
            or not meta_values
            or not any(cell.strip() for cell in meta_values)
            or not columns_row
        ):
            raise ValueError(
                f"Invalid MangoHud CSV header in '{mangohud_path}': expected 3-line format."
            )

        columns = [cell.strip() for cell in columns_row]
        if "frametime" not in columns or "elapsed" not in columns:
            raise ValueError(
                f"Missing 'frametime' or 'elapsed' column in MangoHud header of '{mangohud_path}'."
            )

        ft_idx = columns.index("frametime")
        elapsed_idx = columns.index("elapsed")
        min_cols = max(ft_idx, elapsed_idx) + 1

        raw_elapsed_ns: list[float] = []
        frametimes_ms: list[float] = []
        prev_elapsed: float | None = None

        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            if len(row) < min_cols:
                continue

            try:
                frametime = float(row[ft_idx].strip())
                elapsed = float(row[elapsed_idx].strip())
            except ValueError:
                continue

            if not (math.isfinite(frametime) and math.isfinite(elapsed)):
                continue
            if frametime <= 0.0:
                continue
            if prev_elapsed is not None and elapsed < prev_elapsed:
                raise ValueError(
                    f"Decreasing 'elapsed' timestamp in MangoHud CSV '{mangohud_path}'."
                )
            prev_elapsed = elapsed

            raw_elapsed_ns.append(elapsed)
            frametimes_ms.append(frametime)

    if not frametimes_ms:
        raise ValueError(
            f"No valid frames (frametime > 0) found in '{mangohud_path}'."
        )

    first_ns = raw_elapsed_ns[0]
    relative_ms = [(ns - first_ns) / 1_000_000.0 for ns in raw_elapsed_ns]
    return relative_ms, frametimes_ms


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _infer_start_ms(mangohud_path: Path, total_elapsed_ms: float) -> int:
    """Anchor start timestamp from file mtime, falling back to filename timestamp."""
    mtime = _file_mtime(mangohud_path)
    if mtime is not None and mtime > 0:
        return round(mtime * 1000.0 - total_elapsed_ms)

    match = _FILENAME_TIMESTAMP_RE.search(mangohud_path.name)
    if match:
        parsed = datetime.strptime(match.group(1), "%Y-%m-%d_%H-%M-%S")
        return round(parsed.timestamp() * 1000.0)

    raise ValueError(
        f"Cannot determine start timestamp for '{mangohud_path}'; pass --start-ms explicitly."
    )


def _write_frames_atomic(
    frames_path: Path,
    timestamps_ms: list[int],
    frametimes_ms: list[float],
) -> None:
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=frames_path.parent,
            prefix=f".{frames_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write("timestamp_ms,frametime_ms\n")
            for ts, ft in zip(timestamps_ms, frametimes_ms):
                tmp_file.write(f"{ts},{ft:.3f}\n")
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, frames_path)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import frametimes from a MangoHud CSV log into a session's frames.csv."
    )
    parser.add_argument("session_dir", help="path to the session folder")
    parser.add_argument("mangohud_csv", help="path to the raw MangoHud per-frame CSV log")
    parser.add_argument(
        "--start-ms",
        type=int,
        help="override epoch start timestamp in milliseconds for the first valid frame",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing frames.csv and ignore timestamp overlap checks",
    )
    args = parser.parse_args(argv)

    session_dir = Path(args.session_dir)
    if not session_dir.is_dir() or not (session_dir / "samples.csv").is_file():
        sys.exit(f"Not a valid session directory (missing 'samples.csv'): '{session_dir}'.")

    frames_path = session_dir / "frames.csv"
    if frames_path.exists() and not args.force:
        sys.exit(f"'{frames_path}' already exists; pass --force to overwrite.")

    mangohud_path = Path(args.mangohud_csv)
    if mangohud_path.name.endswith("_summary.csv"):
        sys.exit(
            f"Summary CSV '{mangohud_path}' is not supported; pass the per-frame MangoHud log instead."
        )
    if not mangohud_path.is_file():
        sys.exit(f"MangoHud CSV file does not exist: '{mangohud_path}'.")

    try:
        session = load_session(session_dir)
        relative_ms, frametimes_ms = _parse_mangohud_csv(mangohud_path)
        start_ms = (
            args.start_ms
            if args.start_ms is not None
            else _infer_start_ms(mangohud_path, relative_ms[-1])
        )
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))

    timestamps_ms = [round(start_ms + rel) for rel in relative_ms]

    discarded_frames = 0
    window = session_time_window(session)
    if window is not None:
        window_start_ms, window_end_ms = window
        kept_ts: list[int] = []
        kept_ft: list[float] = []
        for ts, ft in zip(timestamps_ms, frametimes_ms):
            if window_start_ms <= ts <= window_end_ms:
                kept_ts.append(ts)
                kept_ft.append(ft)

        if not kept_ts:
            if not args.force:
                sys.exit(
                    f"MangoHud log [{timestamps_ms[0]}, {timestamps_ms[-1]}] ms has 0 frames "
                    f"inside session window [{window_start_ms}, {window_end_ms}] ms. "
                    "Use --start-ms to align or --force to import anyway."
                )
        else:
            discarded_frames = len(timestamps_ms) - len(kept_ts)
            timestamps_ms = kept_ts
            frametimes_ms = kept_ft

    try:
        _write_frames_atomic(frames_path, timestamps_ms, frametimes_ms)
    except OSError as exc:
        sys.exit(f"Failed to write '{frames_path}': {exc}")

    if discarded_frames > 0:
        print(
            f"Wrote {frames_path} ({len(frametimes_ms)} frames; "
            f"discarded {discarded_frames} out-of-window frames)"
        )
    else:
        print(f"Wrote {frames_path} ({len(frametimes_ms)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
