"""Helpers for evaluating sustained telemetry conditions."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import pairwise
from math import ceil, floor, isfinite, isnan
from typing import Any, Callable

from tools.session_io import (
    MAX_FRAMETIME_MS,
    FrameSeries,
    Session,
    SessionEvent,
    is_valid_frametime_ms,
    max_valid_frametime_ms,
    session_time_window,
)


RULES_VERSION = "1.4"
_MIN_DURATION_MS = 10_000
_MAX_GAP_MS = 2_000
_R4_METRIC = "process_rss_mb"
_R4_MIN_DURATION_MS = 60_000
_R4_SLOPE_THRESHOLD_MB_PER_MIN = 10.0
_R4_STABILIZATION_MIN_DURATION_MS = 180_000
_R4_LATE_SLOPE_STABILIZED_MB_PER_MIN = 5.0
_R6_METRIC = "cpu_max_core_percent"
_R6_THRESHOLD = 90.0
_R6_GPU_HEADROOM_MAX = 85.0
_R7_SWAP_GROWTH_MB = 64.0
_OVERVIEW_SHORT_SESSION_MS = 300_000
_OVERVIEW_MIN_TAIL_SAMPLES = 20
_OVERVIEW_THRESHOLDS: dict[str, tuple[tuple[str, float], ...]] = {
    "gpu_usage_percent": (("80", 80.0), ("90", 90.0), ("95", 95.0)),
    "vram_used_percent": (("80", 80.0), ("90", 90.0)),
    "cpu_temp_celsius": (("80", 80.0), ("90", 90.0)),
    "gpu_temp_celsius": (("75", 75.0), ("83", 83.0)),
    "cpu_max_core_percent": (("85", 85.0), ("95", 95.0)),
    "ram_used_percent": (("80", 80.0), ("90", 90.0)),
}
_STUTTER_FLOOR_MS = 33.33
_STUTTER_MEDIAN_MULTIPLIER = 2.0
_FRAMES_MIN_1_LOW = 100
_FRAMES_MIN_0_1_LOW = 1000
_FRAME_WINDOW_MARGIN_MS = 250
_FPS_DROP_RATIO = 0.85
_FPS_DROP_MIN_FRAMES = 15
_STUTTER_MIN_COUNT = 2
_STUTTER_MIN_PER_MIN = 1.0
_STUTTER_MIN_FRAME_SHARE = 0.001
_FAST_FRAME_THRESHOLD_MS = 5.0
_ULTRA_FAST_FRAME_THRESHOLD_MS = 2.0
_FAST_FRAME_WARN_MIN_COUNT = 50
_FAST_FRAME_WARN_MIN_SHARE_PCT = 1.0
NON_CONTINUOUS_METRICS = frozenset({"gpu_throttle_reasons"})
NVML_THROTTLE_SW_POWER_CAP = 0x04
NVML_THROTTLE_SW_THERMAL = 0x20
NVML_THROTTLE_HW_THERMAL = 0x40
NVML_THROTTLE_THERMAL_MASK = NVML_THROTTLE_SW_THERMAL | NVML_THROTTLE_HW_THERMAL
_R3B_NO_THROTTLE_CAVEAT = "Thermal limits depend on the hardware model; throttle data is not available."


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
    caveats=(_R3B_NO_THROTTLE_CAVEAT,),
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
        qualifying_values = [v for v in evidence_values if v >= rule.threshold]
        bridged_gaps = 0
        bridged_duration_ms = 0
        gap_start: int | None = None
        for idx in range(start_index, end_index + 1):
            if values[idx] < rule.threshold:
                if gap_start is None:
                    gap_start = idx
            elif gap_start is not None:
                bridged_gaps += 1
                bridged_duration_ms += (
                    session.timestamps_ms[idx] - session.timestamps_ms[gap_start - 1]
                )
                gap_start = None

        range_min = min(evidence_values)
        qualifying_min = min(qualifying_values) if qualifying_values else range_min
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
                    "min": range_min,
                    "range_min": range_min,
                    "qualifying_min": qualifying_min,
                    "avg": sum(evidence_values) / len(evidence_values),
                    "max": max(evidence_values),
                    "sample_count": len(evidence_values),
                    "qualifying_samples": len(qualifying_values),
                    "bridged_gaps": bridged_gaps,
                    "bridged_duration_ms": bridged_duration_ms,
                },
                "caveats": [
                    *rule.caveats,
                    "The reported range may include valid below-threshold gaps of up to 2 s; its minimum can be below the threshold.",
                ],
            }
        )
    return _rule_result(rule.rule, "evaluated", findings)


def _sanitize_session_frames(session: Session) -> tuple[FrameSeries | None, int]:
    """Restrict loaded frames to the session window and drop anomalous frametime outliers."""
    frames = session.frames
    if frames is None or not frames.frametimes_ms:
        return None, 0
    if len(frames.timestamps_ms) != len(frames.frametimes_ms):
        raise ValueError("frames.timestamps_ms and frames.frametimes_ms must have the same length")

    window = session_time_window(session)
    if window is None:
        return None, 0

    window_start_ms, window_end_ms = window
    cap_ms = max_valid_frametime_ms(window_end_ms - window_start_ms)
    kept_ts: list[int] = []
    kept_ft: list[float] = []
    dropped_anomalous = 0
    for ts, ft in zip(frames.timestamps_ms, frames.frametimes_ms):
        if not (window_start_ms <= ts <= window_end_ms):
            continue
        if not is_valid_frametime_ms(ft, max_frametime_ms=cap_ms):
            dropped_anomalous += 1
            continue
        kept_ts.append(ts)
        kept_ft.append(ft)

    if not kept_ts:
        return None, dropped_anomalous
    return FrameSeries(timestamps_ms=kept_ts, frametimes_ms=kept_ft), dropped_anomalous


def _frames_in_session_window(session: Session) -> FrameSeries | None:
    """Restrict loaded frames to the sanitized session [start_ms, end_ms] time window."""
    scoped_frames, _ = _sanitize_session_frames(session)
    return scoped_frames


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

        frames_in_window = len(window_ft)
        window_fps_avg = (1000.0 * frames_in_window) / window_sum
        window_stutters = sum(1 for ft in window_ft if ft >= stutter_threshold_ms)
        window_duration_min = (finding["end_ms"] - finding["start_ms"]) / 60_000.0
        stutters_per_min = (
            window_stutters / window_duration_min if window_duration_min > 0.0 else 0.0
        )
        stutter_frame_share = window_stutters / frames_in_window
        has_stutter_corroboration = (
            window_stutters >= _STUTTER_MIN_COUNT
            and (
                stutters_per_min >= _STUTTER_MIN_PER_MIN
                or stutter_frame_share >= _STUTTER_MIN_FRAME_SHARE
            )
        )
        has_fps_drop = (
            frames_in_window >= _FPS_DROP_MIN_FRAMES
            and session_fps_avg > 0.0
            and window_fps_avg <= _FPS_DROP_RATIO * session_fps_avg
        )

        if has_stutter_corroboration or has_fps_drop:
            finding["confidence"] = "medium"
            finding["evidence"].update(
                {
                    "frames_in_window": frames_in_window,
                    "window_stutters": window_stutters,
                    "stutters_per_min": stutters_per_min,
                    "stutter_frame_share": stutter_frame_share,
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


def _corroborate_r3b_with_throttle(session: Session, findings: list[dict[str, Any]]) -> None:
    if not findings:
        return

    reasons_col = session.metrics.get("gpu_throttle_reasons")
    clocks_col = session.metrics.get("gpu_clock_mhz")
    if reasons_col is None and clocks_col is None:
        return

    timestamps = session.timestamps_ms
    for finding in findings:
        left = bisect_left(timestamps, finding["start_ms"])
        right = bisect_right(timestamps, finding["end_ms"])

        if clocks_col is not None:
            valid_clocks = [
                value
                for value in clocks_col[left:right]
                if isfinite(value) and value >= 0.0
            ]
            if valid_clocks:
                finding["evidence"]["gpu_clock_mhz"] = {
                    "min": min(valid_clocks),
                    "avg": sum(valid_clocks) / len(valid_clocks),
                    "max": max(valid_clocks),
                    "sample_count": len(valid_clocks),
                }

        if reasons_col is None:
            continue

        valid_reasons = [
            int(value)
            for value in reasons_col[left:right]
            if isfinite(value) and value >= 0.0
        ]
        if not valid_reasons:
            continue

        throttle_samples = len(valid_reasons)
        thermal_throttle_samples = sum(
            1 for bits in valid_reasons if (bits & NVML_THROTTLE_THERMAL_MASK) != 0
        )
        power_cap_samples = sum(
            1 for bits in valid_reasons if (bits & NVML_THROTTLE_SW_POWER_CAP) != 0
        )
        thermal_throttle_pct = (thermal_throttle_samples * 100.0) / throttle_samples

        finding["evidence"].update(
            {
                "throttle_samples": throttle_samples,
                "thermal_throttle_samples": thermal_throttle_samples,
                "thermal_throttle_pct": thermal_throttle_pct,
                "power_cap_samples": power_cap_samples,
            }
        )
        finding["caveats"] = [
            caveat for caveat in finding["caveats"] if caveat != _R3B_NO_THROTTLE_CAVEAT
        ]
        if thermal_throttle_samples > 0:
            finding["confidence"] = "medium"
            finding["caveats"].append(
                "Confidence promoted from low to medium because NVML reported software or "
                "hardware thermal throttling during this high-temperature window."
            )
        else:
            finding["caveats"].append(
                "NVML throttle reasons were recorded in this window with no active thermal "
                "throttling bits (SW/HW thermal slowdown)."
            )


def evaluate_r3b(session: Session) -> dict[str, Any]:
    result = _evaluate_threshold_rule(session, _R3B)
    _corroborate_r3b_with_throttle(session, result["findings"])
    return result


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


def _segment_slopes_mb_per_min(
    timestamps_ms: list[int],
    values: list[float],
) -> dict[str, float | None]:
    """Compute OLS slopes across early, middle, and late thirds of a continuous span."""
    start_ms = timestamps_ms[0]
    duration_ms = timestamps_ms[-1] - start_ms
    first_cut = start_ms + (duration_ms / 3.0)
    second_cut = start_ms + (2.0 * duration_ms / 3.0)

    buckets: dict[str, tuple[list[int], list[float]]] = {
        "early": ([], []),
        "middle": ([], []),
        "late": ([], []),
    }
    for ts, val in zip(timestamps_ms, values):
        if ts <= first_cut:
            key = "early"
        elif ts <= second_cut:
            key = "middle"
        else:
            key = "late"
        buckets[key][0].append(ts)
        buckets[key][1].append(val)

    return {
        name: _linear_regression_slope_mb_per_min(seg_ts, seg_vals)
        for name, (seg_ts, seg_vals) in buckets.items()
    }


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
    stabilized_segments: dict[str, float | None] | None = None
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
            span_duration_ms = window_timestamps[-1] - window_timestamps[0]
            seg_slopes: dict[str, float | None] | None = None
            if span_duration_ms >= _R4_STABILIZATION_MIN_DURATION_MS:
                seg_slopes = _segment_slopes_mb_per_min(window_timestamps, window_values)
                late_slope = seg_slopes["late"]
                if late_slope is not None and late_slope < _R4_LATE_SLOPE_STABILIZED_MB_PER_MIN:
                    stabilized_segments = seg_slopes
                    continue

            evidence: dict[str, Any] = {
                "metric": _R4_METRIC,
                "slope_mb_per_min": slope_mb_per_min,
                "net_gain_mb": net_gain_mb,
                "start_mb": start_mb,
                "end_mb": end_mb,
                "sample_count": len(window_values),
            }
            if seg_slopes is not None:
                evidence["segment_slopes_mb_per_min"] = seg_slopes

            findings.append(
                {
                    "rule": "R4",
                    "hypothesis": "Possible memory leak",
                    "confidence": "low",
                    "start_ms": session.timestamps_ms[start_index],
                    "end_ms": session.timestamps_ms[end_index],
                    "evidence": evidence,
                    "caveats": [
                        "Games also load assets progressively; sustained memory growth does not prove a leak.",
                    ],
                }
            )

    if not findings and stabilized_segments is not None:
        return {
            "rule_status": {
                "rule": "R4",
                "status": "evaluated",
                "detail": "stabilized",
                "segment_slopes_mb_per_min": stabilized_segments,
            },
            "findings": [],
        }
    return _rule_result("R4", "evaluated", findings)


def evaluate_r6(session: Session) -> dict[str, Any]:
    """Detect sustained single-core CPU saturation (>= 90%) while GPU has headroom (< 85%)."""
    cpu_max_values = session.metrics.get(_R6_METRIC)
    if cpu_max_values is None:
        return _rule_result(
            "R6",
            "insufficient_data",
            reason=f"Required metric '{_R6_METRIC}' is missing.",
        )

    gpu_values = session.metrics.get("gpu_usage_percent")
    if gpu_values is None:
        return _rule_result(
            "R6",
            "insufficient_data",
            reason="Required metric 'gpu_usage_percent' is missing to confirm GPU headroom.",
        )

    effective_signal: list[float] = []
    for idx, cpu_val in enumerate(cpu_max_values):
        if isnan(cpu_val) or idx >= len(gpu_values) or isnan(gpu_values[idx]):
            effective_signal.append(float("nan"))
            continue
        if gpu_values[idx] >= _R6_GPU_HEADROOM_MAX:
            effective_signal.append(-1.0)
        else:
            effective_signal.append(cpu_val)

    valid_windows = find_sustained_windows(
        session.timestamps_ms,
        effective_signal,
        predicate=lambda _: True,
        min_duration_ms=_MIN_DURATION_MS,
        max_gap_ms=0,
    )
    if not valid_windows:
        return _rule_result(
            "R6",
            "insufficient_data",
            reason=(
                f"No continuous valid-data span of {_MIN_DURATION_MS} ms with both "
                f"'{_R6_METRIC}' and 'gpu_usage_percent'."
            ),
        )

    windows = find_sustained_windows(
        session.timestamps_ms,
        effective_signal,
        predicate=lambda value: value >= _R6_THRESHOLD,
        min_duration_ms=_MIN_DURATION_MS,
        max_gap_ms=_MAX_GAP_MS,
    )

    findings: list[dict[str, Any]] = []
    for start_index, end_index in windows:
        evidence_values = cpu_max_values[start_index : end_index + 1]
        qualifying_values = [
            cpu_max_values[idx]
            for idx in range(start_index, end_index + 1)
            if effective_signal[idx] >= _R6_THRESHOLD
        ]
        bridged_gaps = 0
        bridged_duration_ms = 0
        gap_start: int | None = None
        for idx in range(start_index, end_index + 1):
            if effective_signal[idx] < _R6_THRESHOLD:
                if gap_start is None:
                    gap_start = idx
            elif gap_start is not None:
                bridged_gaps += 1
                bridged_duration_ms += (
                    session.timestamps_ms[idx] - session.timestamps_ms[gap_start - 1]
                )
                gap_start = None

        gpu_window = [
            gpu_values[idx]
            for idx in range(start_index, end_index + 1)
        ]
        range_min = min(evidence_values)
        qualifying_min = min(qualifying_values) if qualifying_values else range_min
        evidence: dict[str, Any] = {
            "metric": _R6_METRIC,
            "threshold": {"operator": ">=", "value": _R6_THRESHOLD},
            "min": range_min,
            "range_min": range_min,
            "qualifying_min": qualifying_min,
            "avg": sum(evidence_values) / len(evidence_values),
            "max": max(evidence_values),
            "sample_count": len(evidence_values),
            "qualifying_samples": len(qualifying_values),
            "bridged_gaps": bridged_gaps,
            "bridged_duration_ms": bridged_duration_ms,
            "gpu_usage_avg": sum(gpu_window) / len(gpu_window),
            "gpu_usage_max": max(gpu_window),
        }
        caveats = [
            "Single-core CPU saturation with GPU headroom suggests a main-thread or single-core bottleneck, not a proven cause.",
            "cpu_max_core_percent is system-wide (/proc/stat), not per-process: background tasks (shader compile, browser, Wine helpers) or a saturated E-core on hybrid CPUs can trigger this rule, while rapid thread migration across cores within 250 ms can mask a single-thread limit.",
            "The reported range may include valid below-threshold gaps of up to 2 s; its minimum can be below the threshold.",
        ]

        findings.append(
            {
                "rule": "R6",
                "hypothesis": "Possible single-thread / CPU-core bottleneck",
                "confidence": "low",
                "start_ms": session.timestamps_ms[start_index],
                "end_ms": session.timestamps_ms[end_index],
                "evidence": evidence,
                "caveats": caveats,
            }
        )

    _corroborate_with_frames(session, findings)
    return _rule_result("R6", "evaluated", findings)


_R7 = _ThresholdRule(
    rule="R7",
    metric="ram_used_percent",
    threshold=90.0,
    hypothesis="Possible system RAM / swap pressure",
    caveats=(
        "High system RAM usage alone does not confirm paging stalls without active swap growth or frame-time degradation.",
    ),
)


def evaluate_r7(session: Session) -> dict[str, Any]:
    """Detect sustained system RAM pressure (>= 90%), corroborated by active swap growth or frames."""
    result = _evaluate_threshold_rule(session, _R7)
    findings = result["findings"]
    if not findings:
        return result

    swap_col = session.metrics.get("swap_used_mb")
    timestamps = session.timestamps_ms
    if swap_col is not None:
        for finding in findings:
            left = bisect_left(timestamps, finding["start_ms"])
            right = bisect_right(timestamps, finding["end_ms"])
            valid_swap = [
                value
                for value in swap_col[left:right]
                if isfinite(value) and value >= 0.0
            ]
            if valid_swap:
                start_mb = valid_swap[0]
                end_mb = valid_swap[-1]
                net_gain_mb = end_mb - start_mb
                finding["evidence"]["swap_used_mb"] = {
                    "start_mb": start_mb,
                    "end_mb": end_mb,
                    "max_mb": max(valid_swap),
                    "net_gain_mb": net_gain_mb,
                    "sample_count": len(valid_swap),
                }
                if net_gain_mb >= _R7_SWAP_GROWTH_MB:
                    finding["confidence"] = "medium"
                    finding["caveats"].append(
                        f"Confidence promoted to medium because swap_used_mb grew by "
                        f"{net_gain_mb:+.1f} MB (>= {_R7_SWAP_GROWTH_MB:.0f} MB) within this window."
                    )
                else:
                    finding["caveats"].append(
                        "Swap usage did not grow significantly (< 64 MB) in this window; "
                        "pre-existing idle swap pages alone do not prove active paging."
                    )

    _corroborate_with_frames(session, findings)
    return result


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
        if metric in NON_CONTINUOUS_METRICS:
            continue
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
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    target_process = meta.get("target_process")
    raw_exit_code = target_process.get("exit_code") if isinstance(target_process, dict) else None
    raw_exit_signal = target_process.get("exit_signal") if isinstance(target_process, dict) else None
    exit_code = (
        raw_exit_code
        if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool)
        else None
    )
    exit_signal = (
        raw_exit_signal
        if isinstance(raw_exit_signal, int) and not isinstance(raw_exit_signal, bool)
        else None
    )

    if exit_signal is not None:
        caveats = [
            f"The target process terminated due to signal {exit_signal}; pre-exit metrics are context only."
        ]
    elif exit_code is not None:
        if exit_code == 0:
            caveats = [
                "The target process exited normally with code 0; pre-exit metrics are context only."
            ]
        else:
            caveats = [
                f"The target process exited with non-zero code {exit_code}; pre-exit metrics may indicate a crash or error."
            ]
    else:
        caveats = ["The exit code is unknown; this cannot distinguish a crash from a normal exit."]
    if not sample_indexes:
        caveats.append("No samples were available in the 10 s before process_exit.")

    pre_exit_summary: dict[str, Any] = {
        "rule": "R5",
        "event": process_exit.event,
        "event_timestamp_ms": process_exit.timestamp_ms,
        "start_ms": window_start_ms,
        "end_ms": process_exit.timestamp_ms,
        "window_duration_ms": actual_window_ms,
        "metrics": _summarize_r5_metrics(session, sample_indexes),
        "last_sample": _last_sample(session, process_exit),
        "caveats": caveats,
    }
    if exit_code is not None:
        pre_exit_summary["exit_code"] = exit_code
    if exit_signal is not None:
        pre_exit_summary["exit_signal"] = exit_signal

    return {
        "rule_status": {"rule": "R5", "status": "evaluated"},
        "pre_exit_summary": pre_exit_summary,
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


def compute_frames_summary(
    frames: FrameSeries | None,
    *,
    max_frametime_ms: float = MAX_FRAMETIME_MS,
    dropped_anomalous_frames: int = 0,
) -> dict[str, Any] | None:
    """Summarize frame pacing, time-weighted FPS, low percentiles, and stutters."""
    if not isfinite(max_frametime_ms) or max_frametime_ms <= 0.0:
        raise ValueError("max_frametime_ms must be finite and positive")
    if frames is None or not frames.frametimes_ms:
        return None
    if len(frames.timestamps_ms) != len(frames.frametimes_ms):
        raise ValueError("frames.timestamps_ms and frames.frametimes_ms must have the same length")
    if any(not isfinite(ft) or ft <= 0.0 for ft in frames.frametimes_ms):
        raise ValueError("frames.frametimes_ms values must be finite and positive")

    valid_ft = [ft for ft in frames.frametimes_ms if ft <= max_frametime_ms]
    total_dropped = dropped_anomalous_frames + (len(frames.frametimes_ms) - len(valid_ft))
    if not valid_ft:
        return None

    n = len(valid_ft)
    total_ms = sum(valid_ft)
    if total_ms <= 0.0:
        return None

    sorted_ft = sorted(valid_ft)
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

    fast_frame_count = sum(1 for ft in sorted_ft if ft < _FAST_FRAME_THRESHOLD_MS)
    ultra_fast_frame_count = sum(1 for ft in sorted_ft if ft < _ULTRA_FAST_FRAME_THRESHOLD_MS)
    fast_frame_share_pct = (fast_frame_count * 100.0) / n
    fast_frame_warning = (
        fast_frame_count >= _FAST_FRAME_WARN_MIN_COUNT
        and fast_frame_share_pct >= _FAST_FRAME_WARN_MIN_SHARE_PCT
    )

    return {
        "frame_count": n,
        "dropped_anomalous_frames": total_dropped,
        "fps_avg": (1000.0 * n) / total_ms,
        "fps_1_low": fps_1_low,
        "fps_0_1_low": fps_0_1_low,
        "frametime_p50": frametime_p50,
        "frametime_p95": _percentile(sorted_ft, 95.0) if n >= _OVERVIEW_MIN_TAIL_SAMPLES else None,
        "frametime_max": sorted_ft[-1],
        "stutter_threshold_ms": stutter_threshold_ms,
        "stutter_count": sum(1 for ft in sorted_ft if ft >= stutter_threshold_ms),
        "fast_frame_count": fast_frame_count,
        "fast_frame_share_pct": fast_frame_share_pct,
        "ultra_fast_frame_count": ultra_fast_frame_count,
        "fast_frame_warning": fast_frame_warning,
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
        if metric_name in NON_CONTINUOUS_METRICS:
            continue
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

    scoped_frames, dropped_anomalous = _sanitize_session_frames(session)
    return {
        "duration_ms": duration_ms,
        "sample_count": sample_count,
        "is_short": is_short,
        "metrics": metrics_overview,
        "frames": compute_frames_summary(
            scoped_frames,
            dropped_anomalous_frames=dropped_anomalous,
        ),
    }


def analyze_session(session: Session) -> dict[str, Any]:
    evaluations = [
        evaluate_r1(session),
        evaluate_r2(session),
        evaluate_r3a(session),
        evaluate_r3b(session),
        evaluate_r4(session),
        evaluate_r6(session),
        evaluate_r7(session),
    ]
    r5 = evaluate_r5(session)
    return {
        "schema_version": 1,
        "rules_version": RULES_VERSION,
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
