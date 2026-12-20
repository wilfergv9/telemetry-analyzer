"""Cross-session discovery, grouping, fingerprinting diff, and statistical comparison."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from tools.config_profile import find_layer_conflicts
from tools.diagnostics import _percentile, compute_overview
from tools.session_io import (
    ConfigFingerprint,
    Session,
    config_fingerprint,
    game_id,
    load_session,
)

_MAD_NORMAL_SCALE = 1.4826
_MAD_MULTIPLIER = 2.0
_BASELINE_MIN_REFERENCES = 5
_BASELINE_MIN_REL_DIFF_PCT = 2.0
_THERMAL_THROTTLE_MASK = 0x20 | 0x40
_START_TEMP_GAP_WARN_C = 5.0
_FRAME_COMPARISON_STATS = (
    "fps_avg",
    "fps_1_low",
    "fps_0_1_low",
    "frametime_p50",
    "frametime_p95",
    "frametime_max",
    "stutter_count",
)


def discover_sessions(sessions_dir: str | Path = "sessions") -> list[Session]:
    """Load folder sessions matching session_*/samples.csv, ignoring auxiliary folders."""
    base = Path(sessions_dir)
    if not base.is_dir():
        return []

    sample_paths = sorted(
        path for path in base.glob("session_*/samples.csv")
        if path.is_file()
    )
    return [load_session(path, sessions_dir=base) for path in sample_paths]


def group_sessions_by_game(sessions: list[Session]) -> dict[str, list[Session]]:
    """Group sessions by canonical game_id in sorted key order."""
    grouped: dict[str, list[Session]] = {}
    for session in sessions:
        gid = game_id(session).game_id
        grouped.setdefault(gid, []).append(session)
    return {gid: grouped[gid] for gid in sorted(grouped)}


def _session_sort_key(session: Session) -> tuple[int, int, str]:
    if session.timestamps_ms:
        return (0, session.timestamps_ms[0], session.session_id)
    return (1, 0, session.session_id)


def group_sessions_by_config(
    sessions: list[Session],
) -> list[tuple[ConfigFingerprint, list[Session]]]:
    """Group sessions by configuration fingerprint and order groups chronologically."""
    grouped: dict[ConfigFingerprint, list[Session]] = {}
    for session in sessions:
        fp = config_fingerprint(session)
        grouped.setdefault(fp, []).append(session)

    ordered: list[tuple[ConfigFingerprint, list[Session]]] = []
    for fp, group in grouped.items():
        sorted_group = sorted(group, key=_session_sort_key)
        ordered.append((fp, sorted_group))

    ordered.sort(key=lambda item: _session_sort_key(item[1][0]))
    return ordered


def context_diff(fp_a: ConfigFingerprint, fp_b: ConfigFingerprint) -> list[dict[str, Any]]:
    """Return exact differences across hardware/OS context, tags, and parsed settings."""
    diffs: list[dict[str, Any]] = []
    for field_name in ("gpu_driver", "kernel", "distro", "compat_tool"):
        val_a = getattr(fp_a, field_name)
        val_b = getattr(fp_b, field_name)
        if val_a != val_b:
            diffs.append({"field": field_name, "a": val_a, "b": val_b})

    tags_a = dict(fp_a.tags)
    tags_b = dict(fp_b.tags)
    for key in sorted(set(tags_a) | set(tags_b)):
        val_a = tags_a.get(key)
        val_b = tags_b.get(key)
        if val_a != val_b:
            diffs.append({"field": f"tag.{key}", "a": val_a, "b": val_b})

    settings_a = dict(fp_a.game_settings)
    settings_b = dict(fp_b.game_settings)
    for key in sorted(set(settings_a) | set(settings_b)):
        val_a = settings_a.get(key)
        val_b = settings_b.get(key)
        if val_a != val_b:
            diffs.append({"field": f"setting.{key}", "a": val_a, "b": val_b})

    return diffs


def _session_game_config(session: Session) -> dict[str, Any] | None:
    if isinstance(session.game_config, dict):
        return session.game_config
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    raw = meta.get("game_config")
    return raw if isinstance(raw, dict) else None


def _collect_group_hash_map(sessions: list[Session]) -> dict[str, set[tuple[str | None, str | None]]]:
    by_file: dict[str, set[tuple[str | None, str | None]]] = {}
    for session in sessions:
        gc = _session_game_config(session)
        if not gc:
            continue
        for rec in gc.get("file_hashes") or []:
            if isinstance(rec, dict) and isinstance(rec.get("file_id"), str):
                by_file.setdefault(rec["file_id"], set()).add(
                    (rec.get("sha256_start"), rec.get("sha256_end"))
                )
    return by_file


def _first_valid_metric(session: Session, metric_name: str) -> float | None:
    values = session.metrics.get(metric_name)
    if not values:
        return None
    for val in values:
        if math.isfinite(val):
            return val
    return None


def _assess_thermal_context(
    sessions_a: list[Session],
    sessions_b: list[Session],
) -> dict[str, Any]:
    thermal_throttling_sessions: list[str] = []
    seen_throttle: set[str] = set()
    for session in list(sessions_a) + list(sessions_b):
        reasons = session.metrics.get("gpu_throttle_reasons")
        if not reasons:
            continue
        if any(math.isfinite(val) and (int(val) & _THERMAL_THROTTLE_MASK) != 0 for val in reasons):
            if session.session_id not in seen_throttle:
                seen_throttle.add(session.session_id)
                thermal_throttling_sessions.append(session.session_id)

    start_temps_a = [
        temp
        for session in sessions_a
        if (temp := _first_valid_metric(session, "gpu_temp_celsius")) is not None
    ]
    start_temps_b = [
        temp
        for session in sessions_b
        if (temp := _first_valid_metric(session, "gpu_temp_celsius")) is not None
    ]
    start_temp_gap_c: float | None = None
    if start_temps_a and start_temps_b:
        med_a = _percentile(sorted(start_temps_a), 50.0)
        med_b = _percentile(sorted(start_temps_b), 50.0)
        start_temp_gap_c = abs(med_b - med_a)

    return {
        "thermal_throttling_sessions": thermal_throttling_sessions,
        "start_temp_gap_c": start_temp_gap_c,
    }


def assess_comparison_context(
    sessions_a: list[Session],
    sessions_b: list[Session],
    ctx_diff: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assess identical vs indeterminate vs different context, confounders, and file hashes."""
    all_sessions = list(sessions_a) + list(sessions_b)
    fps = [config_fingerprint(s) for s in all_sessions]

    unknown_fields: list[str] = []
    for field_name in ("gpu_driver", "kernel", "distro", "compat_tool"):
        if not fps or any(getattr(fp, field_name) is None for fp in fps):
            unknown_fields.append(field_name)

    inferred_fields_set: set[str] = set()
    unknown_settings_set: set[str] = set()
    in_session_hash_changes: list[dict[str, str]] = []
    layer_conflicts: list[dict[str, Any]] = []

    for session, fp in zip(all_sessions, fps):
        gc = _session_game_config(session)
        if gc:
            raw_settings = gc.get("settings") or {}
            if isinstance(raw_settings, dict):
                for key, entry in raw_settings.items():
                    if not isinstance(entry, dict):
                        continue
                    eff = entry.get("effective") or {}
                    if not isinstance(eff, dict):
                        continue
                    st = eff.get("status")
                    if st == "unknown":
                        unknown_settings_set.add(f"setting.{key}")
                    elif st == "inferred":
                        inferred_fields_set.add(f"setting.{key}")

            for rec in gc.get("file_hashes") or []:
                if isinstance(rec, dict) and rec.get("changed_during_session") is True:
                    in_session_hash_changes.append(
                        {
                            "session_id": session.session_id,
                            "file_id": str(rec.get("file_id", "")),
                        }
                    )

            for conflict in find_layer_conflicts(gc, tags=session.tags):
                layer_conflicts.append(
                    {
                        "session_id": session.session_id,
                        **conflict,
                    }
                )

        for field_name in ("gpu_driver", "kernel", "distro", "compat_tool"):
            detected_val = getattr(fp, field_name)
            if detected_val is None:
                continue
            raw_tag = session.tags.get(field_name)
            if not isinstance(raw_tag, str):
                continue
            tag_val = raw_tag.strip()
            if tag_val and tag_val != detected_val:
                layer_conflicts.append(
                    {
                        "session_id": session.session_id,
                        "setting": field_name,
                        "manual": tag_val,
                        "detected": detected_val,
                        "layer": "metadata.json",
                    }
                )

    for key in sorted(unknown_settings_set):
        if key not in unknown_fields:
            unknown_fields.append(key)
    inferred_fields = sorted(inferred_fields_set)

    hashes_a = _collect_group_hash_map(sessions_a)
    hashes_b = _collect_group_hash_map(sessions_b)
    file_hash_diffs: list[dict[str, Any]] = []
    if sessions_a and sessions_b:
        for file_id in sorted(set(hashes_a) | set(hashes_b)):
            set_a = hashes_a.get(file_id, set())
            set_b = hashes_b.get(file_id, set())
            if set_a != set_b:
                file_hash_diffs.append(
                    {
                        "file_id": file_id,
                        "a": [list(pair) for pair in sorted(set_a, key=lambda p: (p[0] or "", p[1] or ""))],
                        "b": [list(pair) for pair in sorted(set_b, key=lambda p: (p[0] or "", p[1] or ""))],
                    }
                )

    thermal_context = _assess_thermal_context(sessions_a, sessions_b)

    if ctx_diff:
        context_status = "different"
    elif (
        not sessions_a
        or not sessions_b
        or unknown_fields
        or inferred_fields
        or file_hash_diffs
        or in_session_hash_changes
        or layer_conflicts
    ):
        context_status = "indeterminate"
    else:
        context_status = "identical"

    return {
        "context_status": context_status,
        "unknown_fields": unknown_fields,
        "inferred_fields": inferred_fields,
        "file_hash_diffs": file_hash_diffs,
        "in_session_hash_changes": in_session_hash_changes,
        "layer_conflicts": layer_conflicts,
        "thermal_context": thermal_context,
        "confounder_count": len(ctx_diff),
        "multiple_confounders": len(ctx_diff) >= 2,
    }


def _append_per_core_cpu_limit(limits: list[str], overviews: list[dict[str, Any]]) -> None:
    if not overviews:
        limits.append(
            "Per-core CPU usage is not collected, so single-thread CPU bottlenecks are not visible."
        )
        return
    with_core = sum(
        1 for ov in overviews if "cpu_max_core_percent" in (ov.get("metrics") or {})
    )
    if with_core == 0:
        limits.append(
            "Per-core CPU usage is not collected, so single-thread CPU bottlenecks are not visible."
        )
    elif with_core < len(overviews):
        limits.append(
            f"Per-core CPU usage (cpu_max_core_percent) was available for {with_core}/{len(overviews)} sessions; "
            "it reflects system-wide /proc/stat (not per-process threads) and can be affected by background tasks, "
            "hybrid P/E cores, or rapid thread migration across cores."
        )
    else:
        limits.append(
            "Per-core CPU usage (cpu_max_core_percent) is system-wide (/proc/stat), not per-process, "
            "and can be affected by background tasks, hybrid P/E cores, or rapid thread migration across cores."
        )


def _append_fast_frame_limit(
    limits: list[str],
    sessions: list[Session],
    overviews: list[dict[str, Any]],
) -> None:
    flagged: list[str] = []
    for session, overview in zip(sessions, overviews):
        frames = overview.get("frames")
        if isinstance(frames, dict) and frames.get("fast_frame_warning"):
            share = frames.get("fast_frame_share_pct", 0.0)
            flagged.append(f"{session.session_id} ({share:.1f}%)")
    if flagged:
        limits.append(
            f"Fast-frame burst (< 5 ms) detected in {', '.join(flagged)}; "
            "menu, pause, or loading transitions may inflate fps_avg and lower frametime_p50."
        )


def _append_context_limits(
    limits: list[str],
    ctx_diff: list[dict[str, Any]],
    context_details: dict[str, Any],
) -> None:
    if context_details["multiple_confounders"]:
        changed_fields = ", ".join(item["field"] for item in ctx_diff)
        limits.append(
            f"Multiple configuration variables changed simultaneously ({changed_fields}); "
            "performance differences reflect the combined setup and cannot be isolated to a single variable."
        )
    layer_conflicts = context_details.get("layer_conflicts") or []
    if layer_conflicts:
        conflict_desc = ", ".join(
            f"{item['session_id']}:{item['setting']} (manual={item['manual']!r} vs detected={item['detected']!r})"
            for item in layer_conflicts
        )
        limits.append(
            f"Configuration layer conflicts detected ({conflict_desc}); "
            "manual overrides disagree with detected values."
        )
    thermal_context = context_details.get("thermal_context") or {}
    throttling_sessions = thermal_context.get("thermal_throttling_sessions") or []
    if throttling_sessions:
        limits.append(
            f"GPU thermal throttling (NVML 0x20/0x40) was observed in ({', '.join(throttling_sessions)}); "
            "thermal drift may confound performance comparisons."
        )
    start_temp_gap_c = thermal_context.get("start_temp_gap_c")
    if start_temp_gap_c is not None and start_temp_gap_c >= _START_TEMP_GAP_WARN_C:
        limits.append(
            f"Initial GPU temperature differs by {start_temp_gap_c:.1f} °C between groups "
            f"(>= {_START_TEMP_GAP_WARN_C:.1f} °C); warm-up state may bias results."
        )
    if context_details["in_session_hash_changes"]:
        changed_desc = ", ".join(
            f"{item['session_id']}:{item['file_id']}"
            for item in context_details["in_session_hash_changes"]
        )
        limits.append(
            f"Game configuration file hash changed during session ({changed_desc}); "
            "in-game settings edits may affect metrics."
        )
    if context_details["file_hash_diffs"]:
        hash_files = ", ".join(item["file_id"] for item in context_details["file_hash_diffs"])
        limits.append(
            f"Game configuration file hashes differ between groups ({hash_files}); "
            "unparsed in-game parameters may differ."
        )
    if context_details["context_status"] == "indeterminate":
        reasons: list[str] = []
        if context_details["unknown_fields"]:
            reasons.append("unknown fields: " + ", ".join(context_details["unknown_fields"]))
        if context_details["inferred_fields"]:
            reasons.append("inferred fields: " + ", ".join(context_details["inferred_fields"]))
        if layer_conflicts:
            reasons.append(f"{len(layer_conflicts)} layer conflict(s)")
        detail = f" ({'; '.join(reasons)})" if reasons else ""
        limits.append(
            f"Configuration equivalence is indeterminate{detail}; identical conditions cannot be assumed."
        )


def _serialize_fingerprint(fp: ConfigFingerprint | None) -> dict[str, Any] | None:
    if fp is None:
        return None
    payload: dict[str, Any] = {
        "gpu_driver": fp.gpu_driver,
        "kernel": fp.kernel,
        "distro": fp.distro,
        "compat_tool": fp.compat_tool,
        "tags": dict(fp.tags),
    }
    if fp.game_settings:
        payload["game_settings"] = {key: json_val for key, json_val in fp.game_settings}
    return payload


def _evidence_level(count_a: int, count_b: int) -> str:
    min_count = min(count_a, count_b)
    max_count = max(count_a, count_b)
    if min_count == 0:
        return "overview_only"
    if min_count >= 5:
        return "stable"
    if min_count >= 3:
        return "reduced_sample"
    if max_count >= 3:
        return "provisional"
    return "indicative"


def _group_stat_summary(values: list[float]) -> dict[str, Any]:
    count = len(values)
    if count == 0:
        return {
            "count": 0,
            "median": None,
            "min": None,
            "max": None,
            "mad": None,
            "spread_method": "none",
            "interval": None,
        }

    ordered = sorted(values)
    median = _percentile(ordered, 50.0)
    min_val = ordered[0]
    max_val = ordered[-1]
    abs_devs = sorted(abs(value - median) for value in ordered)
    mad = _percentile(abs_devs, 50.0)

    if count < 3:
        spread_method = "none"
        interval = None
    elif count <= 4 or mad == 0.0:
        spread_method = "min_max"
        interval = [min_val, max_val]
    else:
        spread_method = "median_mad"
        half_width = _MAD_MULTIPLIER * _MAD_NORMAL_SCALE * mad
        interval = [max(0.0, median - half_width), median + half_width]

    return {
        "count": count,
        "median": median,
        "min": min_val,
        "max": max_val,
        "mad": mad,
        "spread_method": spread_method,
        "interval": interval,
    }


def _compare_verdict(summary_a: dict[str, Any], summary_b: dict[str, Any]) -> str:
    if summary_a["count"] == 0 or summary_b["count"] == 0:
        return "insufficient_data"

    interval_a = summary_a["interval"]
    interval_b = summary_b["interval"]
    if interval_a is None and interval_b is None:
        return "indicative_only"
    if interval_a is not None and interval_b is not None:
        overlaps = interval_a[0] <= interval_b[1] and interval_b[0] <= interval_a[1]
        return "within_spread" if overlaps else "outside_spread"
    if interval_a is not None:
        median_b = summary_b["median"]
        return "within_spread" if interval_a[0] <= median_b <= interval_a[1] else "outside_spread"

    median_a = summary_a["median"]
    return "within_spread" if interval_b[0] <= median_a <= interval_b[1] else "outside_spread"


def _extract_frame_stat(overview: dict[str, Any], stat_name: str) -> float | None:
    frames = overview.get("frames")
    if frames is None:
        return None
    raw_val = frames.get(stat_name)
    if (
        raw_val is None
        or isinstance(raw_val, bool)
        or not isinstance(raw_val, (int, float))
    ):
        return None
    val = float(raw_val)
    return val if math.isfinite(val) else None


def compare_groups(
    sessions_a: list[Session],
    sessions_b: list[Session],
    *,
    mode: str,
    include_short: bool = False,
    excluded_short_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Compare two session groups across context and resource-usage overview quantiles."""
    if mode not in ("pair", "configs"):
        raise ValueError(f"Unsupported comparison mode: '{mode}'.")
    if mode == "pair" and len(sessions_a) == 1 and len(sessions_b) == 1:
        if sessions_a[0].samples_path.resolve() == sessions_b[0].samples_path.resolve():
            raise ValueError(
                f"Cannot compare a session with itself: '{sessions_a[0].samples_path}'."
            )
        gid_a = game_id(sessions_a[0]).game_id
        gid_b = game_id(sessions_b[0]).game_id
        if gid_a != gid_b:
            raise ValueError(
                f"Cannot compare sessions from different games: '{gid_a}' vs '{gid_b}'."
            )

    overviews_a = [compute_overview(session) for session in sessions_a]
    overviews_b = [compute_overview(session) for session in sessions_b]

    fp_a = config_fingerprint(sessions_a[0]) if sessions_a else None
    fp_b = config_fingerprint(sessions_b[0]) if sessions_b else None
    ctx_diff = context_diff(fp_a, fp_b) if (fp_a is not None and fp_b is not None) else []
    context_details = assess_comparison_context(sessions_a, sessions_b, ctx_diff)

    primary = sessions_a[0] if sessions_a else (sessions_b[0] if sessions_b else None)
    if primary is not None:
        identity = game_id(primary)
        resolved_game_id = identity.game_id
        display_name = identity.display_name
    else:
        resolved_game_id = "unknown"
        display_name = "unknown"

    included_short = [
        session.session_id
        for session, overview in zip(sessions_a + sessions_b, overviews_a + overviews_b)
        if overview["is_short"]
    ]

    metric_names: list[str] = []
    seen_metrics: set[str] = set()
    for overview in overviews_a + overviews_b:
        for metric_name in overview["metrics"]:
            if metric_name not in seen_metrics:
                seen_metrics.add(metric_name)
                metric_names.append(metric_name)

    metric_diffs: list[dict[str, Any]] = []
    for metric_name in metric_names:
        for stat_name in ("p50", "p95"):
            values_a = [
                overview["metrics"][metric_name][stat_name]
                for overview in overviews_a
                if metric_name in overview["metrics"]
                and overview["metrics"][metric_name][stat_name] is not None
            ]
            values_b = [
                overview["metrics"][metric_name][stat_name]
                for overview in overviews_b
                if metric_name in overview["metrics"]
                and overview["metrics"][metric_name][stat_name] is not None
            ]
            summary_a = _group_stat_summary(values_a)
            summary_b = _group_stat_summary(values_b)

            if summary_a["count"] == 0 or summary_b["count"] == 0:
                abs_diff = None
                rel_diff_pct = None
            else:
                abs_diff = summary_b["median"] - summary_a["median"]
                base_median = summary_a["median"]
                rel_diff_pct = (
                    (abs_diff / base_median) * 100.0 if base_median != 0.0 else None
                )

            metric_diffs.append(
                {
                    "metric": metric_name,
                    "stat": stat_name,
                    "a": summary_a,
                    "b": summary_b,
                    "abs_diff": abs_diff,
                    "rel_diff_pct": rel_diff_pct,
                    "verdict": _compare_verdict(summary_a, summary_b),
                }
            )

    has_comparable_frames = False
    for stat_name in _FRAME_COMPARISON_STATS:
        values_a = [
            val
            for overview in overviews_a
            if (val := _extract_frame_stat(overview, stat_name)) is not None
        ]
        values_b = [
            val
            for overview in overviews_b
            if (val := _extract_frame_stat(overview, stat_name)) is not None
        ]
        if not values_a and not values_b:
            continue

        summary_a = _group_stat_summary(values_a)
        summary_b = _group_stat_summary(values_b)

        if summary_a["count"] == 0 or summary_b["count"] == 0:
            abs_diff = None
            rel_diff_pct = None
        else:
            has_comparable_frames = True
            abs_diff = summary_b["median"] - summary_a["median"]
            base_median = summary_a["median"]
            rel_diff_pct = (
                (abs_diff / base_median) * 100.0 if base_median != 0.0 else None
            )

        metric_diffs.append(
            {
                "metric": "frames",
                "stat": stat_name,
                "a": summary_a,
                "b": summary_b,
                "abs_diff": abs_diff,
                "rel_diff_pct": rel_diff_pct,
                "verdict": _compare_verdict(summary_a, summary_b),
            }
        )

    frames_count_a = sum(
        1 for overview in overviews_a if overview.get("frames") is not None
    )
    frames_count_b = sum(
        1 for overview in overviews_b if overview.get("frames") is not None
    )

    limits: list[str] = []
    if frames_count_a == 0 and frames_count_b == 0:
        limits.append(
            "Without FPS or frame time, only resource usage is compared, not game performance."
        )
    elif not has_comparable_frames:
        limits.append(
            "Frame time data (frames.csv) is missing for one group, so FPS/frametime differences could not be compared."
        )
    elif frames_count_a < len(overviews_a) or frames_count_b < len(overviews_b):
        limits.append(
            f"Frame time data (frames.csv) was available for {frames_count_a}/{len(overviews_a)} group A sessions and {frames_count_b}/{len(overviews_b)} group B sessions."
        )
    _append_per_core_cpu_limit(limits, overviews_a + overviews_b)
    limits.append("Comparable sessions assume a similar in-game scene or benchmark.")
    if included_short:
        limits.append(
            "Short sessions (< 5 min) were included; warm-up or transient effects may skew metrics."
        )
    _append_fast_frame_limit(limits, sessions_a + sessions_b, overviews_a + overviews_b)
    _append_context_limits(limits, ctx_diff, context_details)

    return {
        "schema_version": 1,
        "mode": mode,
        "game_id": resolved_game_id,
        "display_name": display_name,
        "included_short_sessions": included_short,
        "excluded_short_sessions": list(excluded_short_ids or []),
        "evidence_level": _evidence_level(len(sessions_a), len(sessions_b)),
        "context_status": context_details["context_status"],
        "context_details": context_details,
        "context_diff": ctx_diff,
        "groups": {
            "a": {
                "fingerprint": _serialize_fingerprint(fp_a),
                "session_ids": [session.session_id for session in sessions_a],
                "session_count": len(sessions_a),
            },
            "b": {
                "fingerprint": _serialize_fingerprint(fp_b),
                "session_ids": [session.session_id for session in sessions_b],
                "session_count": len(sessions_b),
            },
        },
        "metric_diffs": metric_diffs,
        "limits": limits,
    }


def _is_same_session(session_a: Session, session_b: Session) -> bool:
    if session_a is session_b:
        return True
    try:
        return session_a.samples_path.resolve() == session_b.samples_path.resolve()
    except OSError:
        return session_a.session_id == session_b.session_id


def _classify_baseline(
    target_val: float | None,
    ref_summary: dict[str, Any],
) -> tuple[float | None, float | None, str]:
    if target_val is None or ref_summary["count"] == 0:
        return (None, None, "insufficient_data")

    ref_median = ref_summary["median"]
    abs_diff = target_val - ref_median
    rel_diff_pct = (abs_diff / ref_median) * 100.0 if ref_median != 0.0 else None

    if ref_summary["count"] < 3 or ref_summary["interval"] is None:
        return (abs_diff, rel_diff_pct, "insufficient_data")

    low, high = ref_summary["interval"]
    if target_val < low:
        status = "below_baseline"
    elif target_val > high:
        status = "above_baseline"
    else:
        status = "within_baseline"

    if (
        status != "within_baseline"
        and rel_diff_pct is not None
        and abs(rel_diff_pct) < _BASELINE_MIN_REL_DIFF_PCT
    ):
        status = "within_baseline"
    return (abs_diff, rel_diff_pct, status)


def evaluate_baseline(
    target_session: Session,
    reference_sessions: list[Session],
    *,
    include_short: bool = False,
    excluded_short_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate a target session against >= 5 historical sessions of the same configuration."""
    target_overview = compute_overview(target_session)
    if target_overview["is_short"] and not include_short:
        raise ValueError(
            f"Target session '{target_session.session_id}' is short (< 5 min); "
            "pass --include-short to evaluate it."
        )

    excluded_short: list[str] = []
    seen_excluded: set[str] = set()
    for sid in excluded_short_ids or []:
        if sid not in seen_excluded:
            seen_excluded.add(sid)
            excluded_short.append(sid)

    valid_refs: list[tuple[Session, dict[str, Any]]] = []
    for ref in reference_sessions:
        if _is_same_session(ref, target_session):
            continue
        overview = compute_overview(ref)
        if overview["is_short"] and not include_short:
            if ref.session_id not in seen_excluded:
                seen_excluded.add(ref.session_id)
                excluded_short.append(ref.session_id)
            continue
        valid_refs.append((ref, overview))

    valid_refs.sort(key=lambda item: _session_sort_key(item[0]))
    if len(valid_refs) < _BASELINE_MIN_REFERENCES:
        short_hint = (
            f" ({len(excluded_short)} short session(s) excluded; pass --include-short to include them)"
            if excluded_short
            else ""
        )
        raise ValueError(
            f"Baseline evaluation requires at least {_BASELINE_MIN_REFERENCES} reference sessions "
            f"with the same configuration, found {len(valid_refs)}{short_hint}."
        )

    included_short = [
        session.session_id
        for session, overview in [(target_session, target_overview), *valid_refs]
        if overview["is_short"]
    ]

    metric_comparisons: list[dict[str, Any]] = []
    for metric_name, target_entry in target_overview["metrics"].items():
        for stat_name in ("p50", "p95"):
            target_val = target_entry[stat_name]
            ref_values = [
                ov["metrics"][metric_name][stat_name]
                for _, ov in valid_refs
                if metric_name in ov["metrics"]
                and ov["metrics"][metric_name][stat_name] is not None
            ]
            ref_summary = _group_stat_summary(ref_values)
            abs_diff, rel_diff_pct, status = _classify_baseline(target_val, ref_summary)
            metric_comparisons.append(
                {
                    "metric": metric_name,
                    "stat": stat_name,
                    "target": target_val,
                    "reference": ref_summary,
                    "abs_diff": abs_diff,
                    "rel_diff_pct": rel_diff_pct,
                    "status": status,
                }
            )

    has_frame_comparison = False
    if target_overview.get("frames") is not None:
        for stat_name in _FRAME_COMPARISON_STATS:
            target_val = _extract_frame_stat(target_overview, stat_name)
            if target_val is None:
                continue
            ref_values = [
                val
                for _, ov in valid_refs
                if (val := _extract_frame_stat(ov, stat_name)) is not None
            ]
            if not ref_values:
                continue
            ref_summary = _group_stat_summary(ref_values)
            abs_diff, rel_diff_pct, status = _classify_baseline(target_val, ref_summary)
            if status != "insufficient_data":
                has_frame_comparison = True
            metric_comparisons.append(
                {
                    "metric": "frames",
                    "stat": stat_name,
                    "target": target_val,
                    "reference": ref_summary,
                    "abs_diff": abs_diff,
                    "rel_diff_pct": rel_diff_pct,
                    "status": status,
                }
            )

    ref_frames_count = sum(
        1 for _, ov in valid_refs if ov.get("frames") is not None
    )
    limits: list[str] = []
    if not has_frame_comparison:
        limits.append(
            "Without FPS or frame time, only resource usage is compared against baseline, not game performance."
        )
    elif ref_frames_count < len(valid_refs):
        limits.append(
            f"Frame time data (frames.csv) was available for {ref_frames_count}/{len(valid_refs)} reference sessions."
        )
    _append_per_core_cpu_limit(
        limits,
        [target_overview] + [ov for _, ov in valid_refs],
    )
    limits.append("Comparable sessions assume a similar in-game scene or benchmark.")
    if included_short:
        limits.append(
            "Short sessions (< 5 min) were included; warm-up or transient effects may skew metrics."
        )
    baseline_refs = [ref for ref, _ in valid_refs]
    baseline_overviews = [ov for _, ov in valid_refs]
    _append_fast_frame_limit(
        limits,
        [target_session] + baseline_refs,
        [target_overview] + baseline_overviews,
    )
    baseline_context = assess_comparison_context([target_session], baseline_refs, [])
    _append_context_limits(limits, [], baseline_context)

    identity = game_id(target_session)
    return {
        "schema_version": 1,
        "mode": "baseline",
        "game_id": identity.game_id,
        "display_name": identity.display_name,
        "target_session_id": target_session.session_id,
        "context_status": baseline_context["context_status"],
        "context_details": baseline_context,
        "fingerprint": _serialize_fingerprint(config_fingerprint(target_session)),
        "reference_session_ids": [ref.session_id for ref, _ in valid_refs],
        "reference_count": len(valid_refs),
        "included_short_sessions": included_short,
        "excluded_short_sessions": excluded_short,
        "metric_comparisons": metric_comparisons,
        "limits": limits,
    }
