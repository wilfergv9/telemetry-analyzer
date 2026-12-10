"""Helpers for evaluating sustained telemetry conditions."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import pairwise
from math import ceil, floor, isfinite, isnan
from typing import Any, Callable

from tools.session_io import FrameSeries, Session, SessionEvent, session_time_window


_MIN_DURATION_MS = 10_000
_MAX_GAP_MS = 2_000
_R4_METRIC = "process_rss_mb"
_R4_MIN_DURATION_MS = 60_000
_R4_SLOPE_THRESHOLD_MB_PER_MIN = 10.0
_OVERVIEW_SHORT_SESSION_MS = 300_000
_OVERVIEW_MIN_TAIL_SAMPLES = 20
_OVERVIEW_THRESHOLDS: dict[str, tuple[tuple[str, float], ...]] = {
    "gpu_usage_percent": (("80", 80.0), ("90", 90.0), ("95", 95.0)),
    "vram_used_percent": (("80", 80.0), ("90", 90.0)),
    "cpu_temp_celsius": (("80", 80.0), ("90", 90.0)),
    "gpu_temp_celsius": (("75", 75.0), ("83", 83.0)),
}
_STUTTER_FLOOR_MS = 33.33
_STUTTER_MEDIAN_MULTIPLIER = 2.0
_FRAMES_MIN_1_LOW = 100
_FRAMES_MIN_0_1_LOW = 1000
_FRAME_WINDOW_MARGIN_MS = 250
_FPS_DROP_RATIO = 0.85
_FPS_DROP_MIN_FRAMES = 15


@dataclass(frozen=True)
class _ThresholdRule:
    rule: str
    metric: str
    threshold: float
    hypothesis: str
    caveats: tuple[str, ...]


_R1 = _ThresholdRule(
    rule="R1",
    metric="gpu_usage_percent",
    threshold=95,
    hypothesis="Possible GPU-bound limitation",
    caveats=(
        "GPU saturation alone does not confirm a performance drop or GPU-bound behavior.",
        "CPU usage below 80% is not an independent corroborating signal.",
    ),
)
_R2 = _ThresholdRule(
    rule="R2",
    metric="vram_used_percent",
    threshold=90,
    hypothesis="VRAM nearly full; possible stutter",
    caveats=(
        "High VRAM use alone does not prove pressure or stutter.",
        "A value at or above 95% does not raise confidence without an independent signal.",
    ),
)
_R3A = _ThresholdRule(
    rule="R3a",
    metric="cpu_temp_celsius",
    threshold=90,
    hypothesis="Possible CPU thermal limiting",
    caveats=("Thermal limits depend on the hardware model; throttle data is not available.",),
)
_R3B = _ThresholdRule(
    rule="R3b",
    metric="gpu_temp_celsius",
    threshold=83,
    hypothesis="Possible GPU thermal limiting",
    caveats=("Thermal limits depend on the hardware model; throttle data is not available.",),
)


def find_sustained_windows(
    timestamps_ms: list[int],
    values: list[float],
    predicate: Callable[[float], bool],
    min_duration_ms: int,
    max_gap_ms: int = 0,
) -> list[tuple[int, int]]:
    """Return inclusive index spans, merging short valid gaps before duration filtering."""
    if len(timestamps_ms) != len(values):
        raise ValueError("timestamps_ms and values must have the same length")
    if min_duration_ms < 0:
        raise ValueError("min_duration_ms must not be negative")
    if max_gap_ms < 0:
        raise ValueError("max_gap_ms must not be negative")
    if any(current < previous for previous, current in pairwise(timestamps_ms)):
        raise ValueError("timestamps_ms must be in non-decreasing order")

    sustained: list[tuple[int, int]] = []
    active_start: int | None = None
    merged_start: int | None = None
    merged_end: int | None = None

    def finish_active(end: int) -> None:
        nonlocal active_start, merged_start, merged_end
        if active_start is None:
            return

        if merged_start is None:
            merged_start = active_start
            merged_end = end
        elif (
            max_gap_ms > 0
            and timestamps_ms[active_start] - timestamps_ms[merged_end] <= max_gap_ms
        ):
            merged_end = end
        else:
            finish_merged()
            merged_start = active_start
            merged_end = end
        active_start = None

    def finish_merged() -> None:
        nonlocal merged_start, merged_end
        if merged_start is not None and merged_end is not None:
            duration = timestamps_ms[merged_end] - timestamps_ms[merged_start]
            if duration >= min_duration_ms:
                sustained.append((merged_start, merged_end))
        merged_start = None
        merged_end = None

    for index, value in enumerate(values):
        if isnan(value):
            finish_active(index - 1)
            finish_merged()
        elif predicate(value):
            if active_start is None:
                active_start = index
        else:
            finish_active(index - 1)

    finish_active(len(values) - 1)
    finish_merged()
    return sustained


def _rule_result(
    rule: str,
    status: str,
    findings: list[dict[str, Any]] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    rule_status: dict[str, Any] = {"rule": rule, "status": status}
    if reason:
        rule_status["reason"] = reason
    return {"rule_status": rule_status, "findings": findings or []}


def _evaluate_threshold_rule(session: Session, rule: _ThresholdRule) -> dict[str, Any]:
    values = session.metrics.get(rule.metric)
    if values is None:
        return _rule_result(
            rule.rule,
            "insufficient_data",
            reason=f"Required metric '{rule.metric}' is missing.",
        )

    valid_windows = find_sustained_windows(
        session.timestamps_ms,
        values,
        predicate=lambda _: True,
        min_duration_ms=_MIN_DURATION_MS,
        max_gap_ms=0,
    )
    if not valid_windows:
        return _rule_result(
            rule.rule,
            "insufficient_data",
            reason=f"No continuous valid-data span of {_MIN_DURATION_MS} ms for '{rule.metric}'.",
        )

    windows = find_sustained_windows(
        session.timestamps_ms,
        values,
        predicate=lambda value: value >= rule.threshold,
        min_duration_ms=_MIN_DURATION_MS,
        max_gap_ms=_MAX_GAP_MS,
    )
    findings: list[dict[str, Any]] = []
    for start_index, end_index in windows:
        evidence_values = values[start_index : end_index + 1]
        findings.append(
            {
                "rule": rule.rule,
                "hypothesis": rule.hypothesis,
                "confidence": "low",
                "start_ms": session.timestamps_ms[start_index],
                "end_ms": session.timestamps_ms[end_index],
                "evidence": {
                    "metric": rule.metric,
                    "threshold": {"operator": ">=", "value": rule.threshold},
                    "min": min(evidence_values),
                    "avg": sum(evidence_values) / len(evidence_values),
                    "max": max(evidence_values),
                    "sample_count": len(evidence_values),
                },
                "caveats": [
                    *rule.caveats,
                    "The reported range may include valid below-threshold gaps of up to 2 s; its minimum can be below the threshold.",
                ],
            }
        )
    return _rule_result(rule.rule, "evaluated", findings)


def _frames_in_session_window(session: Session) -> FrameSeries | None:
    """Restrict loaded frames to the session [start_ms, end_ms] time window."""
    frames = session.frames
    if frames is None or not frames.frametimes_ms:
        return None
    if len(frames.timestamps_ms) != len(frames.frametimes_ms):
        raise ValueError("frames.timestamps_ms and frames.frametimes_ms must have the same length")

    window = session_time_window(session)
    if window is None:
        return None

    window_start_ms, window_end_ms = window
    kept_ts: list[int] = []
    kept_ft: list[float] = []
    for ts, ft in zip(frames.timestamps_ms, frames.frametimes_ms):
        if window_start_ms <= ts <= window_end_ms:
            kept_ts.append(ts)
            kept_ft.append(ft)

    if not kept_ts:
        return None
    return FrameSeries(timestamps_ms=kept_ts, frametimes_ms=kept_ft)


def _corroborate_with_frames(session: Session, findings: list[dict[str, Any]]) -> None:
    if not findings:
        return

    scoped_frames = _frames_in_session_window(session)
    if scoped_frames is None:
        return

    frames_summary = compute_frames_summary(scoped_frames)
    if frames_summary is None:
        return

    stutter_threshold_ms = frames_summary["stutter_threshold_ms"]
    session_fps_avg = frames_summary["fps_avg"]
    timestamps = scoped_frames.timestamps_ms
    frametimes = scoped_frames.frametimes_ms

    for finding in findings:
        left = bisect_left(timestamps, finding["start_ms"] - _FRAME_WINDOW_MARGIN_MS)
        right = bisect_right(timestamps, finding["end_ms"] + _FRAME_WINDOW_MARGIN_MS)
        window_ft = frametimes[left:right]
        if not window_ft:
            continue

        window_sum = sum(window_ft)
        if window_sum <= 0.0:
            continue

        window_fps_avg = (1000.0 * len(window_ft)) / window_sum
        window_stutters = sum(1 for ft in window_ft if ft >= stutter_threshold_ms)
        has_fps_drop = (
            len(window_ft) >= _FPS_DROP_MIN_FRAMES
            and session_fps_avg > 0.0
            and window_fps_avg <= _FPS_DROP_RATIO * session_fps_avg
        )

        if window_stutters > 0 or has_fps_drop:
            finding["confidence"] = "medium"
            finding["evidence"].update(
                {
                    "frames_in_window": len(window_ft),
                    "window_stutters": window_stutters,
                    "window_fps_avg": window_fps_avg,
                    "session_fps_avg": session_fps_avg,
                    "stutter_threshold_ms": stutter_threshold_ms,
                }
            )
            finding["caveats"].append(
                "Confidence promoted from low to medium because frames.csv shows "
                "corroborating stutters or FPS drop within this window."
            )


def evaluate_r1(session: Session) -> dict[str, Any]:
    result = _evaluate_threshold_rule(session, _R1)
    _corroborate_with_frames(session, result["findings"])
    return result


def evaluate_r2(session: Session) -> dict[str, Any]:
    result = _evaluate_threshold_rule(session, _R2)
    _corroborate_with_frames(session, result["findings"])
    return result


def evaluate_r3a(session: Session) -> dict[str, Any]:
    return _evaluate_threshold_rule(session, _R3A)


def evaluate_r3b(session: Session) -> dict[str, Any]:
    return _evaluate_threshold_rule(session, _R3B)


def _linear_regression_slope_mb_per_min(
    timestamps_ms: list[int],
    values: list[float],
) -> float | None:
    if len(timestamps_ms) < 2:
        return None

    start_ms = timestamps_ms[0]
    t_mins = [(ts - start_ms) / 60_000.0 for ts in timestamps_ms]
    n = len(t_mins)
    mean_t = sum(t_mins) / n
    mean_y = sum(values) / n
    var_t = sum((t - mean_t) ** 2 for t in t_mins)
    if var_t == 0.0:
        return None

    cov_ty = sum((t - mean_t) * (y - mean_y) for t, y in zip(t_mins, values))
    return cov_ty / var_t


def evaluate_r4(session: Session) -> dict[str, Any]:
    if not _has_target_process(session):
        return _rule_result("R4", "not_applicable", reason="No target process was monitored.")

    values = session.metrics.get(_R4_METRIC)
    if values is None:
        return _rule_result(
            "R4",
            "insufficient_data",
            reason=f"Required metric '{_R4_METRIC}' is missing.",
        )

    valid_windows = find_sustained_windows(
        session.timestamps_ms,
        values,
        predicate=lambda _: True,
        min_duration_ms=_R4_MIN_DURATION_MS,
        max_gap_ms=0,
    )
    if not valid_windows:
        return _rule_result(
            "R4",
            "insufficient_data",
            reason=f"No continuous valid-data span of {_R4_MIN_DURATION_MS} ms for '{_R4_METRIC}'.",
        )

    findings: list[dict[str, Any]] = []
    for start_index, end_index in valid_windows:
        window_timestamps = session.timestamps_ms[start_index : end_index + 1]
        window_values = values[start_index : end_index + 1]
        slope_mb_per_min = _linear_regression_slope_mb_per_min(window_timestamps, window_values)
        if slope_mb_per_min is None:
            continue

        start_mb = window_values[0]
        end_mb = window_values[-1]
        net_gain_mb = end_mb - start_mb
        if slope_mb_per_min >= _R4_SLOPE_THRESHOLD_MB_PER_MIN and net_gain_mb > 0:
            findings.append(
                {
                    "rule": "R4",
                    "hypothesis": "Possible memory leak",
                    "confidence": "low",
                    "start_ms": session.timestamps_ms[start_index],
                    "end_ms": session.timestamps_ms[end_index],
                    "evidence": {
                        "metric": _R4_METRIC,
                        "slope_mb_per_min": slope_mb_per_min,
                        "net_gain_mb": net_gain_mb,
                        "start_mb": start_mb,
                        "end_mb": end_mb,
                        "sample_count": len(window_values),
                    },
                    "caveats": [
                        "Games also load assets progressively; sustained memory growth does not prove a leak.",
                    ],
                }
            )
    return _rule_result("R4", "evaluated", findings)


def _has_target_process(session: Session) -> bool:
    if session.metadata is not None and "target_process" in session.metadata:
        target_process = session.metadata["target_process"]
        return isinstance(target_process, dict) and target_process.get("pid") is not None

    return any(
        not isnan(value)
        for metric in ("process_threads", "process_rss_mb")
        for value in session.metrics.get(metric, [])
    )


def _summarize_r5_metrics(
    session: Session,
    sample_indexes: list[int],
) -> dict[str, dict[str, float | int]]:
    summaries: dict[str, dict[str, float | int]] = {}
    for metric, values in session.metrics.items():
        valid = [values[index] for index in sample_indexes if not isnan(values[index])]
        if valid:
            summaries[metric] = {
                "min": min(valid),
                "avg": sum(valid) / len(valid),
                "max": max(valid),
                "sample_count": len(valid),
            }
    return summaries


def _last_sample(session: Session, event: SessionEvent) -> dict[str, Any] | None:
    index = next(
        (
            index
            for index in range(len(session.timestamps_ms) - 1, -1, -1)
            if session.timestamps_ms[index] <= event.timestamp_ms
        ),
        None,
    )
    if index is None:
        return None

    return {
        "timestamp_ms": session.timestamps_ms[index],
        "metrics": {
            metric: None if isnan(values[index]) else values[index]
            for metric, values in session.metrics.items()
        },
    }


def evaluate_r5(session: Session) -> dict[str, Any]:
    process_exit = next((event for event in session.events if event.event == "process_exit"), None)
    if process_exit is None:
        if not _has_target_process(session):
            return {
                "rule_status": {
                    "rule": "R5",
                    "status": "not_applicable",
                    "reason": "No target process was monitored.",
                },
                "pre_exit_summary": None,
            }
        return {
            "rule_status": {
                "rule": "R5",
                "status": "no_exit_event",
                "reason": "The target process has no process_exit event.",
            },
            "pre_exit_summary": None,
        }

    window_start_ms = process_exit.timestamp_ms - _MIN_DURATION_MS
    if session.timestamps_ms:
        window_start_ms = max(window_start_ms, session.timestamps_ms[0])
    window_start_ms = min(window_start_ms, process_exit.timestamp_ms)
    actual_window_ms = process_exit.timestamp_ms - window_start_ms

    sample_indexes = [
        index
        for index, timestamp in enumerate(session.timestamps_ms)
        if window_start_ms <= timestamp <= process_exit.timestamp_ms
    ]
    caveats = ["The exit code is unknown; this cannot distinguish a crash from a normal exit."]
    if not sample_indexes:
        caveats.append("No samples were available in the 10 s before process_exit.")

    return {
        "rule_status": {"rule": "R5", "status": "evaluated"},
        "pre_exit_summary": {
            "rule": "R5",
            "event": process_exit.event,
            "event_timestamp_ms": process_exit.timestamp_ms,
            "start_ms": window_start_ms,
            "end_ms": process_exit.timestamp_ms,
            "window_duration_ms": actual_window_ms,
            "metrics": _summarize_r5_metrics(session, sample_indexes),
            "last_sample": _last_sample(session, process_exit),
            "caveats": caveats,
        },
    }


def _percentile(sorted_values: list[float], q: float) -> float:
    """Compute a quantile using standard R-7 / NumPy linear interpolation."""
    if not sorted_values:
        raise ValueError("sorted_values must not be empty")
    if not 0.0 <= q <= 100.0:
        raise ValueError("q must be between 0 and 100")

    pos = (len(sorted_values) - 1) * (q / 100.0)
    lower = floor(pos)
    upper = ceil(pos)
    if lower == upper:
        return sorted_values[lower]
    return sorted_values[lower] + (pos - lower) * (sorted_values[upper] - sorted_values[lower])


def compute_frames_summary(frames: FrameSeries | None) -> dict[str, Any] | None:
    """Summarize frame pacing, time-weighted FPS, low percentiles, and stutters."""
    if frames is None or not frames.frametimes_ms:
        return None
    if len(frames.timestamps_ms) != len(frames.frametimes_ms):
        raise ValueError("frames.timestamps_ms and frames.frametimes_ms must have the same length")
    if any(not isfinite(ft) or ft <= 0.0 for ft in frames.frametimes_ms):
        raise ValueError("frames.frametimes_ms values must be finite and positive")

    n = len(frames.frametimes_ms)
    total_ms = sum(frames.frametimes_ms)
    if total_ms <= 0.0:
        return None

    sorted_ft = sorted(frames.frametimes_ms)
    frametime_p50 = _percentile(sorted_ft, 50.0)
    stutter_threshold_ms = max(_STUTTER_FLOOR_MS, _STUTTER_MEDIAN_MULTIPLIER * frametime_p50)

    fps_1_low: float | None = None
    if n >= _FRAMES_MIN_1_LOW:
        k_1 = max(1, round(n * 0.01))
        slowest_1 = sorted_ft[-k_1:]
        fps_1_low = 1000.0 / (sum(slowest_1) / len(slowest_1))

    fps_0_1_low: float | None = None
    if n >= _FRAMES_MIN_0_1_LOW:
        k_0_1 = max(1, round(n * 0.001))
        slowest_0_1 = sorted_ft[-k_0_1:]
        fps_0_1_low = 1000.0 / (sum(slowest_0_1) / len(slowest_0_1))

    return {
        "frame_count": n,
        "fps_avg": (1000.0 * n) / total_ms,
        "fps_1_low": fps_1_low,
        "fps_0_1_low": fps_0_1_low,
        "frametime_p50": frametime_p50,
        "frametime_p95": _percentile(sorted_ft, 95.0) if n >= _OVERVIEW_MIN_TAIL_SAMPLES else None,
        "frametime_max": sorted_ft[-1],
        "stutter_threshold_ms": stutter_threshold_ms,
        "stutter_count": sum(1 for ft in sorted_ft if ft >= stutter_threshold_ms),
    }


def compute_overview(session: Session) -> dict[str, Any]:
    """Summarize session duration, sample counts, quantiles, and threshold shares."""
    if any(current < previous for previous, current in pairwise(session.timestamps_ms)):
        raise ValueError("timestamps_ms must be in non-decreasing order")

    sample_count = len(session.timestamps_ms)
    duration_ms = session.timestamps_ms[-1] - session.timestamps_ms[0] if sample_count >= 2 else 0
    is_short = duration_ms < _OVERVIEW_SHORT_SESSION_MS

    metrics_overview: dict[str, dict[str, Any]] = {}
    for metric_name, values in session.metrics.items():
        valid = sorted(value for value in values if not isnan(value))
        if not valid:
            continue

        valid_count = len(valid)
        has_tail = valid_count >= _OVERVIEW_MIN_TAIL_SAMPLES
        entry: dict[str, Any] = {
            "valid_samples": valid_count,
            "p5": _percentile(valid, 5.0) if has_tail else None,
            "p50": _percentile(valid, 50.0),
            "p95": _percentile(valid, 95.0) if has_tail else None,
            "max": valid[-1],
        }
        thresholds = _OVERVIEW_THRESHOLDS.get(metric_name)
        if thresholds is not None:
            entry["pct_above"] = {
                label: (sum(1 for value in valid if value >= threshold) * 100.0) / valid_count
                for label, threshold in thresholds
            }
        metrics_overview[metric_name] = entry

    return {
        "duration_ms": duration_ms,
        "sample_count": sample_count,
        "is_short": is_short,
        "metrics": metrics_overview,
        "frames": compute_frames_summary(_frames_in_session_window(session)),
    }


def analyze_session(session: Session) -> dict[str, Any]:
    evaluations = [
        evaluate_r1(session),
        evaluate_r2(session),
        evaluate_r3a(session),
        evaluate_r3b(session),
        evaluate_r4(session),
    ]
    r5 = evaluate_r5(session)
    return {
        "schema_version": 1,
        "session": session.session_id,
        "session_start_ms": session.timestamps_ms[0] if session.timestamps_ms else None,
        "overview": compute_overview(session),
        "rule_status": [evaluation["rule_status"] for evaluation in evaluations]
        + [r5["rule_status"]],
        "findings": [
            finding
            for evaluation in evaluations
            for finding in evaluation["findings"]
        ],
        "pre_exit_summary": r5["pre_exit_summary"],
    }
