"""Shared session discovery and loading helpers for Telemetry Analyzer tools."""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SessionEvent:
    timestamp_ms: int
    event: str
    details: str


@dataclass(frozen=True)
class Session:
    session_id: str
    session_dir: Path
    samples_path: Path
    timestamps_ms: list[int]
    metrics: dict[str, list[float]]
    metadata: dict[str, Any] | None
    events: list[SessionEvent]


def to_float(text: str | None) -> float:
    """Convert empty or N/D CSV fields to NaN so downstream tools treat them as gaps."""
    cleaned = (text or "").strip()
    if not cleaned or cleaned.upper() == "N/D":
        return math.nan
    return float(cleaned)


def valid_values(values: list[float]) -> list[float]:
    return [value for value in values if not math.isnan(value)]


def latest_session(directory: str | Path = "sessions") -> Path:
    base = Path(directory)
    folder_files = sorted(
        path for path in base.glob("session_*/samples.csv")
        if path.is_file()
    )
    if folder_files:
        return folder_files[-1]

    legacy_files = sorted(
        path for path in base.glob("session_*.csv")
        if path.is_file() and not path.name.endswith("_events.csv")
    )
    if legacy_files:
        return legacy_files[-1]

    raise FileNotFoundError(f"No session files found in '{directory}'.")


def resolve_samples_path(
    path: str | Path | None = None,
    sessions_dir: str | Path = "sessions",
) -> Path:
    if path is None:
        return latest_session(sessions_dir)

    target = Path(path)
    if target.is_dir():
        csv_path = target / "samples.csv"
        if not csv_path.is_file():
            raise FileNotFoundError(f"No 'samples.csv' found in '{target}'.")
        return csv_path

    if target.is_file():
        return target

    raise FileNotFoundError(f"Session path does not exist: '{target}'.")


def load_metadata(metadata_path: Path) -> dict[str, Any] | None:
    if not metadata_path.is_file():
        return None
    with open(metadata_path, encoding="utf-8") as file:
        return json.load(file)


def load_events(events_path: Path) -> list[SessionEvent]:
    if not events_path.is_file():
        return []

    events: list[SessionEvent] = []
    with open(events_path, newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames:
            return []
        if "timestamp_ms" not in reader.fieldnames or "event" not in reader.fieldnames:
            raise ValueError(f"Invalid events header in '{events_path}'.")

        for line_num, row in enumerate(reader, start=2):
            raw_ts = (row.get("timestamp_ms") or "").strip()
            if not raw_ts:
                raise ValueError(f"Empty 'timestamp_ms' at line {line_num} in '{events_path}'.")
            events.append(
                SessionEvent(
                    timestamp_ms=int(raw_ts),
                    event=(row.get("event") or "").strip(),
                    details=(row.get("details") or "").strip(),
                )
            )
    return events


def load_session(
    path: str | Path | None = None,
    sessions_dir: str | Path = "sessions",
) -> Session:
    """Load samples.csv along with optional metadata.json and events.csv."""
    samples_path = resolve_samples_path(path, sessions_dir)
    timestamps_ms: list[int] = []

    with open(samples_path, newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        fieldnames = reader.fieldnames or []
        if "timestamp_ms" not in fieldnames:
            raise ValueError(f"Missing 'timestamp_ms' column in '{samples_path}'.")

        metric_names = [name for name in fieldnames if name != "timestamp_ms"]
        metrics: dict[str, list[float]] = {name: [] for name in metric_names}

        for line_num, row in enumerate(reader, start=2):
            raw_ts = (row.get("timestamp_ms") or "").strip()
            if not raw_ts:
                raise ValueError(f"Empty 'timestamp_ms' at line {line_num} in '{samples_path}'.")
            timestamps_ms.append(int(raw_ts))
            for name in metric_names:
                metrics[name].append(to_float(row.get(name)))

    is_folder_session = samples_path.name == "samples.csv"
    session_dir = samples_path.parent
    metadata = load_metadata(session_dir / "metadata.json") if is_folder_session else None
    events_path = (
        session_dir / "events.csv"
        if is_folder_session
        else samples_path.with_name(f"{samples_path.stem}_events.csv")
    )
    events = load_events(events_path)

    default_id = session_dir.name if is_folder_session else samples_path.stem
    session_id = str(metadata.get("session_id") or default_id) if metadata else default_id

    return Session(
        session_id=session_id,
        session_dir=session_dir,
        samples_path=samples_path,
        timestamps_ms=timestamps_ms,
        metrics=metrics,
        metadata=metadata,
        events=events,
    )
