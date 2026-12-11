"""Cross-session discovery, grouping, fingerprinting diff, and statistical comparison."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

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
    """Return exact differences across hardware/OS context and configuration tags."""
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

    return diffs


def _serialize_fingerprint(fp: ConfigFingerprint | None) -> dict[str, Any] | None:
    if fp is None:
        return None
    return {
        "gpu_driver": fp.gpu_driver,
        "kernel": fp.kernel,
        "distro": fp.distro,
        "compat_tool": fp.compat_tool,
        "tags": dict(fp.tags),
    }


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
    limits.extend(
        [
            "Per-core CPU usage is not collected, so single-thread CPU bottlenecks are not visible.",
            "Comparable sessions assume a similar in-game scene or benchmark.",
        ]
    )
    if included_short:
        limits.append(
            "Short sessions (< 5 min) were included; warm-up or transient effects may skew metrics."
        )

    return {
        "schema_version": 1,
        "mode": mode,
        "game_id": resolved_game_id,
        "display_name": display_name,
        "included_short_sessions": included_short,
        "excluded_short_sessions": list(excluded_short_ids or []),
        "evidence_level": _evidence_level(len(sessions_a), len(sessions_b)),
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
    limits.extend(
        [
            "Per-core CPU usage is not collected, so single-thread CPU bottlenecks are not visible.",
            "Comparable sessions assume a similar in-game scene or benchmark.",
        ]
    )
    if included_short:
        limits.append(
            "Short sessions (< 5 min) were included; warm-up or transient effects may skew metrics."
        )

    identity = game_id(target_session)
    return {
        "schema_version": 1,
        "mode": "baseline",
        "game_id": identity.game_id,
        "display_name": identity.display_name,
        "target_session_id": target_session.session_id,
        "fingerprint": _serialize_fingerprint(config_fingerprint(target_session)),
        "reference_session_ids": [ref.session_id for ref, _ in valid_refs],
        "reference_count": len(valid_refs),
        "included_short_sessions": included_short,
        "excluded_short_sessions": excluded_short,
        "metric_comparisons": metric_comparisons,
        "limits": limits,
    }
