"""Helpers for evaluating sustained telemetry conditions."""

from itertools import pairwise
from math import isnan
from typing import Callable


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
