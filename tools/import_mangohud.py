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

from tools.session_io import (
    MAX_FRAMETIME_MS,
    Session,
    is_valid_frametime_ms,
    load_session,
    max_valid_frametime_ms,
    resolve_samples_path,
    session_time_window,
)

DEFAULT_MANGOHUD_DIR_ENV = "TELEMETRY_MANGOHUD_DIR"
_FILENAME_TIMESTAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})")
_PROCESS_BOUNDARY_CHARS = frozenset({"_", "-", ".", " "})


def default_mangohud_dir() -> Path:
    """Return TELEMETRY_MANGOHUD_DIR when set, or ~/.local/share/mangohud-logs."""
    env_dir = os.environ.get(DEFAULT_MANGOHUD_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local" / "share" / "mangohud-logs"


def _target_process_stem(session: Session) -> str | None:
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    target_process = meta.get("target_process")
    if not isinstance(target_process, dict):
        return None
    raw_name = target_process.get("primary_process_name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raw_name = target_process.get("name")
    if not isinstance(raw_name, str):
        return None
    normalized = raw_name.strip().lower()
    if normalized.endswith(".exe"):
        normalized = normalized[:-4]
    return normalized or None


def _matches_process_stem(csv_path: Path, process_stem: str) -> bool:
    name_lower = csv_path.stem.lower()
    if not name_lower.startswith(process_stem):
        return False
    if len(name_lower) == len(process_stem):
        return True
    return name_lower[len(process_stem)] in _PROCESS_BOUNDARY_CHARS


def _parse_mangohud_csv(
    mangohud_path: Path,
    *,
    max_frametime_ms: float = MAX_FRAMETIME_MS,
) -> tuple[list[float], list[float], int]:
    """Parse a 3-line-header MangoHud CSV and return (relative_ms, frametimes_ms, anomalous_frames)."""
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
        anomalous_frames = 0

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

            if not math.isfinite(elapsed):
                continue
            # MangoHud emits a 0.0 frametime placeholder on the first log line; skip silently.
            if frametime == 0.0:
                continue
            if not is_valid_frametime_ms(frametime, max_frametime_ms=max_frametime_ms):
                anomalous_frames += 1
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
            f"No valid frames (0 < frametime <= {max_frametime_ms:g} ms) found in '{mangohud_path}'."
        )

    first_ns = raw_elapsed_ns[0]
    relative_ms = [(ns - first_ns) / 1_000_000.0 for ns in raw_elapsed_ns]
    return relative_ms, frametimes_ms, anomalous_frames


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


def discover_mangohud_csv(
    session: Session,
    logs_dir: str | Path | None = None,
) -> Path:
    """Find the unique raw MangoHud CSV in logs_dir matching the session window."""
    directory = Path(logs_dir).expanduser() if logs_dir is not None else default_mangohud_dir()
    if not directory.is_dir():
        raise FileNotFoundError(f"MangoHud logs directory does not exist: '{directory}'.")

    window = session_time_window(session)
    if window is None:
        raise ValueError(
            f"Session '{session.session_id}' has no timestamp bounds to match MangoHud logs."
        )
    window_start_ms, window_end_ms = window

    candidates: list[Path] = []
    for path in sorted(directory.glob("*.csv")):
        if not path.is_file() or path.name.lower().endswith("_summary.csv"):
            continue
        try:
            relative_ms, _, _ = _parse_mangohud_csv(path)
            start_ms = _infer_start_ms(path, relative_ms[-1])
        except (OSError, ValueError):
            continue

        if round(start_ms + relative_ms[-1]) < window_start_ms or round(start_ms) > window_end_ms:
            continue
        if any(window_start_ms <= round(start_ms + rel) <= window_end_ms for rel in relative_ms):
            candidates.append(path)

    if not candidates:
        raise ValueError(
            f"No MangoHud CSV logs in '{directory}' overlap session '{session.session_id}' "
            f"[{window_start_ms}, {window_end_ms}] ms."
        )

    process_stem = _target_process_stem(session)
    if process_stem is not None:
        matched = [path for path in candidates if _matches_process_stem(path, process_stem)]
        if matched:
            candidates = matched

    if len(candidates) > 1:
        names = ", ".join(path.name for path in candidates)
        raise ValueError(
            f"Multiple MangoHud CSV logs in '{directory}' match session '{session.session_id}': {names}"
        )

    return candidates[0]


def import_mangohud_frames(
    session: Session,
    mangohud_path: Path,
    *,
    start_ms: int | None = None,
    force: bool = False,
) -> tuple[Path, int, int, int]:
    """Parse, sanitize, trim to session bounds, and atomically write frames.csv."""
    if session.samples_path.name != "samples.csv":
        raise ValueError(f"Not a valid session directory (missing 'samples.csv'): '{session.session_dir}'.")

    frames_path = session.session_dir / "frames.csv"
    if frames_path.exists() and not force:
        raise ValueError(f"'{frames_path}' already exists; pass --force to overwrite.")

    if mangohud_path.name.lower().endswith("_summary.csv"):
        raise ValueError(
            f"Summary CSV '{mangohud_path}' is not supported; pass the per-frame MangoHud log instead."
        )
    if not mangohud_path.is_file():
        raise FileNotFoundError(f"MangoHud CSV file does not exist: '{mangohud_path}'.")

    relative_ms, frametimes_ms, parsed_anomalous = _parse_mangohud_csv(mangohud_path)
    resolved_start_ms = (
        start_ms if start_ms is not None else _infer_start_ms(mangohud_path, relative_ms[-1])
    )
    timestamps_ms = [round(resolved_start_ms + rel) for rel in relative_ms]

    discarded_frames = 0
    window_anomalous = 0
    window = session_time_window(session)
    if window is not None:
        window_start_ms, window_end_ms = window
        cap_ms = max_valid_frametime_ms(window_end_ms - window_start_ms)
        kept_ts: list[int] = []
        kept_ft: list[float] = []
        for ts, ft in zip(timestamps_ms, frametimes_ms):
            if not (window_start_ms <= ts <= window_end_ms):
                discarded_frames += 1
                continue
            if ft > cap_ms:
                window_anomalous += 1
                continue
            kept_ts.append(ts)
            kept_ft.append(ft)

        if not kept_ts:
            if window_anomalous > 0:
                raise ValueError(
                    f"All {window_anomalous} frame(s) inside session window "
                    f"[{window_start_ms}, {window_end_ms}] ms had anomalous frametime (> {cap_ms:g} ms)."
                )
            if not force:
                raise ValueError(
                    f"MangoHud log [{timestamps_ms[0]}, {timestamps_ms[-1]}] ms has 0 frames "
                    f"inside session window [{window_start_ms}, {window_end_ms}] ms. "
                    "Use --start-ms to align or --force to import anyway."
                )
            discarded_frames = 0
        else:
            timestamps_ms = kept_ts
            frametimes_ms = kept_ft

    discarded_anomalous = parsed_anomalous + window_anomalous
    _write_frames_atomic(frames_path, timestamps_ms, frametimes_ms)
    return frames_path, len(frametimes_ms), discarded_frames, discarded_anomalous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import frametimes from a MangoHud CSV log into a session's frames.csv."
    )
    parser.add_argument(
        "session_dir",
        nargs="?",
        help="path to the session folder (optional with --auto; defaults to newest in sessions/)",
    )
    parser.add_argument(
        "mangohud_csv",
        nargs="?",
        help="path to the raw MangoHud per-frame CSV log (omit when using --auto)",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="auto-discover the matching MangoHud CSV in --logs-dir",
    )
    parser.add_argument(
        "--logs-dir",
        metavar="DIR",
        help=(
            f"directory containing MangoHud CSV logs (requires --auto; default: "
            f"${DEFAULT_MANGOHUD_DIR_ENV} or ~/.local/share/mangohud-logs)"
        ),
    )
    parser.add_argument(
        "--sessions-dir",
        default="sessions",
        help="root directory used when resolving newest session with --auto (default: sessions)",
    )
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

    if args.auto and args.mangohud_csv is not None:
        parser.error("--auto cannot be combined with an explicit mangohud_csv path.")
    if not args.auto and args.logs_dir is not None:
        parser.error("--logs-dir requires --auto.")
    if not args.auto and (args.session_dir is None or args.mangohud_csv is None):
        parser.error("Provide <session_dir> <mangohud_csv>, or use --auto.")

    if args.session_dir is not None:
        session_dir = Path(args.session_dir)
        if not session_dir.is_dir() or not (session_dir / "samples.csv").is_file():
            sys.exit(f"Not a valid session directory (missing 'samples.csv'): '{session_dir}'.")
    else:
        try:
            samples_path = resolve_samples_path(None, sessions_dir=args.sessions_dir)
        except FileNotFoundError as exc:
            sys.exit(str(exc))
        if samples_path.name != "samples.csv":
            sys.exit(f"Newest session '{samples_path}' is not a folder-based session.")
        session_dir = samples_path.parent

    frames_path = session_dir / "frames.csv"
    if frames_path.exists() and not args.force:
        sys.exit(f"'{frames_path}' already exists; pass --force to overwrite.")

    try:
        session = load_session(session_dir, sessions_dir=args.sessions_dir)
        mangohud_path = (
            discover_mangohud_csv(session, args.logs_dir)
            if args.auto
            else Path(args.mangohud_csv)
        )
        frames_path, written_count, discarded_frames, discarded_anomalous = import_mangohud_frames(
            session,
            mangohud_path,
            start_ms=args.start_ms,
            force=args.force,
        )
    except (FileNotFoundError, OSError, ValueError) as exc:
        sys.exit(str(exc))

    if args.auto:
        print(f"Matched MangoHud log: {mangohud_path}")
    notes: list[str] = []
    if discarded_frames > 0:
        notes.append(f"discarded {discarded_frames} out-of-window frames")
    if discarded_anomalous > 0:
        notes.append(f"dropped {discarded_anomalous} anomalous frames")
    if notes:
        print(f"Wrote {frames_path} ({written_count} frames; {'; '.join(notes)})")
    else:
        print(f"Wrote {frames_path} ({written_count} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
