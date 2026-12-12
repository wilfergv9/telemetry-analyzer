"""Package a standalone MangoHud CSV (Group A, without telemetry_engine) into a session folder."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.import_mangohud import _infer_start_ms, _parse_mangohud_csv, _write_frames_atomic
from tools.session_io import (
    Session,
    config_fingerprint,
    game_id,
    load_session,
    max_valid_frametime_ms,
    save_tags,
    validate_tag_key,
    validate_tag_value,
)


def _write_text_atomic(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _default_control_dir(sessions_dir: Path, start_ms: int, requested_name: str | None) -> Path:
    if requested_name is not None:
        cleaned = requested_name.strip()
        if not cleaned.startswith("session_") or "/" in cleaned or "\\" in cleaned:
            raise ValueError(
                f"Invalid session folder name '{requested_name}': must start with 'session_'."
            )
        return sessions_dir / cleaned

    dt = datetime.fromtimestamp(start_ms / 1000.0)
    base_name = f"session_{dt.strftime('%Y%m%d_%H%M%S')}_control"
    candidate = sessions_dir / base_name
    suffix = 1
    while candidate.exists():
        candidate = sessions_dir / f"{base_name}_{suffix}"
        suffix += 1
    return candidate


def _build_control_metadata(
    reference: Session,
    *,
    session_id: str,
    started_at_ms: int,
    ended_at_ms: int,
) -> dict[str, Any]:
    ref_meta = reference.metadata if isinstance(reference.metadata, dict) else {}
    ref_tp = ref_meta.get("target_process")
    target_process: dict[str, Any] | None = None
    if isinstance(ref_tp, dict):
        target_process = {
            "pid": None,
            "name": ref_tp.get("name"),
            "exited": False,
            "steam_app_id": ref_tp.get("steam_app_id"),
            "compat_tool": ref_tp.get("compat_tool"),
            "launch_mode": "control_mangohud",
            "exit_code": None,
            "exit_signal": None,
        }

    metadata: dict[str, Any] = {
        "schema_version": 1,
        "session_id": session_id,
        "started_at_ms": started_at_ms,
        "ended_at_ms": ended_at_ms,
        "duration_ms": ended_at_ms - started_at_ms,
        "stop_reason": "control_no_engine",
        "sample_interval_ms": None,
        "samples_collected": 0,
        "system": deepcopy(ref_meta.get("system")) if isinstance(ref_meta.get("system"), dict) else {},
        "gpu": deepcopy(ref_meta.get("gpu")) if isinstance(ref_meta.get("gpu"), dict) else None,
        "target_process": target_process,
    }
    return metadata


def package_control_session(
    reference: Session,
    mangohud_path: Path,
    *,
    sessions_dir: Path,
    session_name: str | None = None,
    start_ms: int | None = None,
    extra_tags: dict[str, str] | None = None,
    force: bool = False,
) -> tuple[Path, int, int]:
    """Create a session_* control folder from a MangoHud CSV aligned to a reference session."""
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

    duration_ms = max(0, timestamps_ms[-1] - timestamps_ms[0])
    cap_ms = max_valid_frametime_ms(duration_ms)
    kept_ts: list[int] = []
    kept_ft: list[float] = []
    duration_anomalous = 0
    for ts, ft in zip(timestamps_ms, frametimes_ms):
        if ft > cap_ms:
            duration_anomalous += 1
            continue
        kept_ts.append(ts)
        kept_ft.append(ft)

    if not kept_ts:
        raise ValueError(
            f"All frame(s) in '{mangohud_path}' exceeded plausible frametime cap ({cap_ms:g} ms)."
        )

    session_dir = _default_control_dir(sessions_dir, kept_ts[0], session_name)
    if session_dir.exists() and not force:
        raise ValueError(f"'{session_dir}' already exists; pass --force to overwrite.")
    session_dir.mkdir(parents=True, exist_ok=True)

    started_at_ms = kept_ts[0]
    ended_at_ms = kept_ts[-1]
    samples_content = (
        f"timestamp_ms\n{started_at_ms}\n{ended_at_ms}\n"
        if ended_at_ms > started_at_ms
        else f"timestamp_ms\n{started_at_ms}\n"
    )
    _write_text_atomic(session_dir / "samples.csv", samples_content)

    metadata = _build_control_metadata(
        reference,
        session_id=session_dir.name,
        started_at_ms=started_at_ms,
        ended_at_ms=ended_at_ms,
    )
    _write_text_atomic(
        session_dir / "metadata.json",
        json.dumps(metadata, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
    )

    if isinstance(reference.game_config, dict) and isinstance(
        reference.game_config.get("settings"), dict
    ):
        cloned_cfg: dict[str, Any] = {"settings": deepcopy(reference.game_config["settings"])}
        if isinstance(reference.game_config.get("parser"), dict):
            cloned_cfg["parser"] = deepcopy(reference.game_config["parser"])
        _write_text_atomic(
            session_dir / "game_config.json",
            json.dumps(cloned_cfg, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )

    tags = dict(reference.tags)
    tags["engine"] = "off"
    if extra_tags:
        for key, value in extra_tags.items():
            tags[validate_tag_key(key)] = validate_tag_value(key, value)
    save_tags(session_dir / "tags.json", tags)

    _write_frames_atomic(session_dir / "frames.csv", kept_ts, kept_ft)
    return session_dir, len(kept_ft), parsed_anomalous + duration_anomalous


def _parse_extra_tags(items: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"Invalid tag '{raw}': expected key=value.")
        key, value = raw.split("=", 1)
        parsed[validate_tag_key(key)] = validate_tag_value(key, value)
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Package a standalone MangoHud CSV (control group without telemetry_engine) into a "
            "session_* folder using a Group B session as context/fingerprint template."
        )
    )
    parser.add_argument(
        "reference_session",
        help="path to a reference Group B session folder (used for system/GPU/target_process metadata)",
    )
    parser.add_argument(
        "mangohud_csv",
        help="path to the raw per-frame MangoHud CSV log for the control run",
    )
    parser.add_argument(
        "--sessions-dir",
        default="sessions_overhead",
        help="target root folder where session_* will be created (default: sessions_overhead)",
    )
    parser.add_argument(
        "--name",
        help="explicit session_* folder name (default: session_YYYYMMDD_HHMMSS_control)",
    )
    parser.add_argument(
        "--start-ms",
        type=int,
        help="override epoch start timestamp in milliseconds for the first valid frame",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="additional tag override for the control session (may be repeated)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing target directory if --name already exists",
    )
    args = parser.parse_args(argv)

    try:
        extra_tags = _parse_extra_tags(args.tag)
        reference = load_session(args.reference_session)
        session_dir, written_frames, dropped_anomalous = package_control_session(
            reference,
            Path(args.mangohud_csv),
            sessions_dir=Path(args.sessions_dir),
            session_name=args.name,
            start_ms=args.start_ms,
            extra_tags=extra_tags,
            force=args.force,
        )
        packaged = load_session(session_dir, sessions_dir=args.sessions_dir)
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as exc:
        sys.exit(str(exc))

    ref_fp = config_fingerprint(reference)
    pkg_fp = config_fingerprint(packaged)
    note = f"; dropped {dropped_anomalous} anomalous frames" if dropped_anomalous > 0 else ""
    print(f"Created control session {session_dir} ({written_frames} frames{note})")
    print(f"  game_id={game_id(packaged).game_id} | tags={dict(pkg_fp.tags)}")
    if reference.tags.get("engine") != "on" and ref_fp.tags == pkg_fp.tags:
        print(
            "  Note: reference session does not have 'engine=on'; run "
            f"python3 -m tools.tag_session {reference.session_dir} engine=on"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
