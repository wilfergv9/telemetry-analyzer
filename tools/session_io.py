"""Shared session discovery and loading helpers for Telemetry Analyzer tools."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from tools.config_profile import (
    SessionConfigContext,
    extract_grouping_settings,
    load_game_config,
)


TAG_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
NON_CONFIG_TAG_KEYS = frozenset({"game", "notes"})
MAX_FRAMETIME_MS = 60_000.0
_MIN_SESSION_DURATION_CAP_MS = 1_000.0


def validate_tag_key(key: str) -> str:
    """Validate a tag key against [a-z0-9][a-z0-9_.-]* and return it unchanged."""
    if not isinstance(key, str) or not TAG_KEY_PATTERN.fullmatch(key):
        raise ValueError(
            f"Invalid tag key '{key}': expected characters matching [a-z0-9][a-z0-9_.-]*."
        )
    return key


def validate_tag_value(key: str, value: Any) -> str:
    """Validate a tag value is a non-empty string after stripping whitespace."""
    if not isinstance(value, str):
        raise ValueError(f"Tag '{key}' must have a string value.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Tag '{key}' cannot be empty; use --remove {key} to delete a tag.")
    return cleaned


@dataclass(frozen=True)
class SessionEvent:
    timestamp_ms: int
    event: str
    details: str


@dataclass(frozen=True)
class FrameSeries:
    timestamps_ms: list[int]
    frametimes_ms: list[float]


class GameIdentity(NamedTuple):
    game_id: str
    display_name: str


@dataclass(frozen=True)
class ConfigFingerprint:
    gpu_driver: str | None
    kernel: str | None
    distro: str | None
    compat_tool: str | None
    tags: tuple[tuple[str, str], ...]
    game_settings: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Session:
    session_id: str
    session_dir: Path
    samples_path: Path
    timestamps_ms: list[int]
    metrics: dict[str, list[float]]
    metadata: dict[str, Any] | None
    events: list[SessionEvent]
    tags: dict[str, str] = field(default_factory=dict)
    frames: FrameSeries | None = None
    game_config: dict[str, Any] | None = None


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


def load_tags(tags_path: Path) -> dict[str, str]:
    """Load and validate tags.json; return an empty dict if the file does not exist."""
    if not tags_path.is_file():
        return {}
    with open(tags_path, encoding="utf-8") as file:
        raw = json.load(file)
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in '{tags_path}'.")

    validated: dict[str, str] = {}
    for key, value in sorted(raw.items()):
        validate_tag_key(key)
        validated[key] = validate_tag_value(key, value)
    return validated


def save_tags(tags_path: Path, tags: dict[str, str]) -> None:
    """Write tags.json atomically using a temporary file and os.replace."""
    validated: dict[str, str] = {}
    for key, value in sorted(tags.items()):
        validate_tag_key(key)
        validated[key] = validate_tag_value(key, value)

    payload = json.dumps(validated, indent=2, ensure_ascii=False) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=tags_path.parent,
            prefix=f".{tags_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, tags_path)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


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


def max_valid_frametime_ms(session_duration_ms: int | float | None = None) -> float:
    """Return a conservative upper bound for physically plausible frametimes in ms."""
    if session_duration_ms is not None and math.isfinite(float(session_duration_ms)) and session_duration_ms > 0:
        return min(MAX_FRAMETIME_MS, max(_MIN_SESSION_DURATION_CAP_MS, float(session_duration_ms)))
    return MAX_FRAMETIME_MS


def is_valid_frametime_ms(value: float, *, max_frametime_ms: float = MAX_FRAMETIME_MS) -> bool:
    """Return True when value is finite, strictly positive, and within max_frametime_ms."""
    return math.isfinite(value) and 0.0 < value <= max_frametime_ms


def load_frames(frames_path: Path) -> FrameSeries | None:
    """Load and validate frames.csv; return None if the file does not exist."""
    if not frames_path.is_file():
        return None

    timestamps_ms: list[int] = []
    frametimes_ms: list[float] = []
    with open(frames_path, newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != ["timestamp_ms", "frametime_ms"]:
            raise ValueError(f"Invalid frames header in '{frames_path}'.")

        prev_ts: int | None = None
        for line_num, row in enumerate(reader, start=2):
            raw_ts = (row.get("timestamp_ms") or "").strip()
            raw_ft = (row.get("frametime_ms") or "").strip()
            if not raw_ts or not raw_ft:
                raise ValueError(f"Empty frame field at line {line_num} in '{frames_path}'.")

            try:
                ts = int(raw_ts)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid 'timestamp_ms' at line {line_num} in '{frames_path}'."
                ) from exc
            if prev_ts is not None and ts < prev_ts:
                raise ValueError(
                    f"Decreasing 'timestamp_ms' at line {line_num} in '{frames_path}'."
                )
            prev_ts = ts

            try:
                ft = float(raw_ft)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid 'frametime_ms' at line {line_num} in '{frames_path}'."
                ) from exc
            if not math.isfinite(ft) or ft <= 0.0:
                raise ValueError(
                    f"Non-positive or non-finite 'frametime_ms' at line {line_num} in '{frames_path}'."
                )

            timestamps_ms.append(ts)
            frametimes_ms.append(ft)

    return FrameSeries(timestamps_ms=timestamps_ms, frametimes_ms=frametimes_ms)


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
    tags = load_tags(session_dir / "tags.json") if is_folder_session else {}
    frames = load_frames(session_dir / "frames.csv") if is_folder_session else None
    game_config = load_game_config(session_dir / "game_config.json") if is_folder_session else None
    if game_config is None and isinstance(metadata, dict) and isinstance(metadata.get("game_config"), dict):
        game_config = metadata["game_config"]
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
        tags=tags,
        frames=frames,
        game_config=game_config,
    )


def _optional_str(mapping: Any, key: str) -> str | None:
    if not isinstance(mapping, dict):
        return None
    value = mapping.get(key)
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def game_id(session: Session) -> GameIdentity:
    """Resolve canonical game_id and display_name from tags and session metadata."""
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    target_process = meta.get("target_process")
    proc_name = (
        _optional_str(target_process, "primary_process_name")
        or _optional_str(target_process, "name")
    )

    raw_app_id = target_process.get("steam_app_id") if isinstance(target_process, dict) else None
    steam_app_id = str(raw_app_id).strip() if raw_app_id is not None else ""

    tag_game = session.tags.get("game")
    tag_override = tag_game.strip() if isinstance(tag_game, str) else ""

    if tag_override:
        return GameIdentity(tag_override, tag_override)
    if steam_app_id:
        resolved_id = f"steam:{steam_app_id}"
    elif proc_name:
        normalized = proc_name.lower()
        if normalized.endswith(".exe"):
            normalized = normalized[:-4]
        resolved_id = normalized or "unknown"
    else:
        resolved_id = "unknown"

    display_name = proc_name or resolved_id
    return GameIdentity(resolved_id, display_name)


def session_config_context(session: Session) -> SessionConfigContext:
    """Build structured identity context preserving steam_app_id and executable under overrides."""
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    target_process = meta.get("target_process")
    proc_name = (
        _optional_str(target_process, "primary_process_name")
        or _optional_str(target_process, "name")
    )
    raw_app_id = target_process.get("steam_app_id") if isinstance(target_process, dict) else None
    steam_app_id = str(raw_app_id).strip() if raw_app_id is not None else ""
    return SessionConfigContext(
        game_id=game_id(session).game_id,
        steam_app_id=steam_app_id or None,
        executable_name=proc_name,
    )


def config_fingerprint(session: Session) -> ConfigFingerprint:
    """Build a comparable configuration fingerprint from metadata.json, tags.json, and settings."""
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    config_tags = tuple(
        sorted(
            (key, value)
            for key, value in session.tags.items()
            if key not in NON_CONFIG_TAG_KEYS
        )
    )
    config_tag_keys = [key for key, _ in config_tags]
    game_config = session.game_config
    if game_config is None and isinstance(meta.get("game_config"), dict):
        game_config = meta["game_config"]
    return ConfigFingerprint(
        gpu_driver=_optional_str(meta.get("gpu"), "driver_version"),
        kernel=_optional_str(meta.get("system"), "kernel"),
        distro=_optional_str(meta.get("system"), "distro"),
        compat_tool=_optional_str(meta.get("target_process"), "compat_tool"),
        tags=config_tags,
        game_settings=extract_grouping_settings(game_config, exclude_keys=config_tag_keys),
    )


def _optional_int(mapping: Any, key: str) -> int | None:
    if not isinstance(mapping, dict):
        return None
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def session_time_window(session: Session) -> tuple[int, int] | None:
    """Return [start_ms, end_ms] from metadata.json, falling back to samples.csv bounds."""
    sample_bounds: tuple[int, int] | None = None
    if session.timestamps_ms:
        sample_bounds = (min(session.timestamps_ms), max(session.timestamps_ms))

    meta = session.metadata if isinstance(session.metadata, dict) else {}
    meta_start = _optional_int(meta, "started_at_ms")
    meta_end = _optional_int(meta, "ended_at_ms")

    start_ms = meta_start if meta_start is not None else (sample_bounds[0] if sample_bounds else None)
    end_ms = meta_end if meta_end is not None else (sample_bounds[1] if sample_bounds else None)
    if start_ms is None or end_ms is None:
        return None
    if start_ms > end_ms:
        return sample_bounds
    return (start_ms, end_ms)


def same_configuration(a: Session, b: Session) -> bool:
    """Return True when two sessions share the exact same configuration fingerprint."""
    return config_fingerprint(a) == config_fingerprint(b)
