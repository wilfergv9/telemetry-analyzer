#!/usr/bin/env python3
"""Plot a Telemetry Analyzer session CSV as stacked panels sharing the time axis.

Usage:
    python3 -m tools.plot_session                              # latest session in sessions/
    python3 -m tools.plot_session sessions/session_20261203/   # a session directory
    python3 -m tools.plot_session sessions/some.csv            # a specific CSV file
    python3 -m tools.plot_session -o report.png                # choose the output path

Empty CSV fields mean N/D (no data) and are drawn as gaps, never as zeros.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import matplotlib.pyplot as plt

from tools.session_io import SessionEvent, load_session, valid_values

# (CSV column, panel title, line color, fixed y-limits or None)
PANELS = [
    ("cpu_usage_percent", "CPU usage (%)", "tab:blue", (0, 100)),
    ("cpu_temp_celsius", "CPU temperature (°C)", "tab:red", None),
    ("ram_used_mb", "RAM used (MB)", "tab:green", None),
    ("swap_used_mb", "Swap used (MB)", "tab:gray", None),
    ("gpu_usage_percent", "GPU usage (%)", "tab:cyan", (0, 100)),
    ("gpu_temp_celsius", "GPU temperature (°C)", "tab:brown", None),
    ("vram_used_mb", "VRAM used (MB)", "tab:olive", None),
    ("process_rss_mb", "Process memory (MB)", "tab:purple", None),
    ("process_threads", "Process threads", "tab:orange", None),
]

# Panels with these prefixes are only drawn when their column exists and has data
# (no PID monitored, no NVIDIA GPU, or an older CSV without GPU/swap columns).
OPTIONAL_PREFIXES = ("process_", "gpu_", "vram_", "swap_")


def summary(values: list[float], unit: str, label: str) -> str:
    valid = valid_values(values)
    if not valid:
        return f"{label} N/D"
    return f"{label} avg {sum(valid) / len(valid):.1f}{unit} max {max(valid):.1f}{unit}"


def find_process_end_seconds(
    timestamps: list[int],
    seconds: list[float],
    metrics: dict[str, list[float]],
    events: list[SessionEvent],
) -> float | None:
    """Prefer process_exit events; fall back to process_threads -> N/D for legacy CSVs."""
    for event in events:
        if event.event == "process_exit":
            return (event.timestamp_ms - timestamps[0]) / 1000.0

    process_values = metrics.get("process_threads", [])
    valid_indexes = [index for index, value in enumerate(process_values) if not math.isnan(value)]
    if valid_indexes and valid_indexes[-1] < len(seconds) - 1:
        return seconds[valid_indexes[-1] + 1]
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Plot a session CSV.")
    parser.add_argument(
        "session_path",
        nargs="?",
        help="session folder or CSV (default: newest in sessions/)",
    )
    parser.add_argument("-o", "--output", help="output PNG (default: inside the session folder)")
    args = parser.parse_args()

    try:
        session = load_session(args.session_path, sessions_dir="sessions")
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))

    timestamps = session.timestamps_ms
    data = session.metrics
    if len(timestamps) < 2:
        sys.exit(f"'{session.samples_path}' needs at least 2 samples to draw a plot.")

    seconds = [(t - timestamps[0]) / 1000.0 for t in timestamps]
    count = len(seconds)

    # Optional panels (process, GPU) are only drawn when they have data; core panels always are.
    panels = [
        panel for panel in PANELS
        if not panel[0].startswith(OPTIONAL_PREFIXES) or valid_values(data.get(panel[0], []))
    ]

    fig, axes = plt.subplots(
        len(panels), 1, sharex=True, squeeze=False,
        figsize=(10, 2.2 * len(panels) + 1.2),
    )

    for ax, (column, title, color, limits) in zip(axes.flatten(), panels):
        values = data.get(column, [math.nan] * count)
        marker = "o" if count <= 60 else None
        ax.plot(seconds, values, color=color, linewidth=1.5, marker=marker, markersize=3, label="Aggregate" if column == "cpu_usage_percent" else None)
        if column == "cpu_usage_percent" and valid_values(data.get("cpu_max_core_percent", [])):
            ax.plot(
                seconds,
                data["cpu_max_core_percent"],
                color="tab:cyan",
                linewidth=1.1,
                linestyle="--",
                alpha=0.85,
                label="Max core",
            )
            ax.legend(loc="upper right", fontsize=8)
        ax.set_ylabel(title, fontsize=9)
        ax.grid(True, alpha=0.3)
        if limits:
            ax.set_ylim(*limits)
        if not valid_values(values):
            ax.text(0.5, 0.5, "N/D (no data)", transform=ax.transAxes,
                    ha="center", va="center", color="gray")

    end_time = find_process_end_seconds(timestamps, seconds, data, session.events)
    if end_time is not None:
        for ax in axes.flatten():
            ax.axvline(end_time, color="gray", linestyle="--", linewidth=1)
        axes.flatten()[0].text(
            end_time, 1.02, " process ended",
            transform=axes.flatten()[0].get_xaxis_transform(),
            fontsize=8, color="gray", va="bottom",
        )

    axes.flatten()[-1].set_xlabel("Time since first sample (s)")
    summaries = [
        summary(data.get("cpu_usage_percent", []), "%", "CPU"),
        summary(data.get("cpu_temp_celsius", []), "°C", "Temp"),
        summary(data.get("ram_used_mb", []), " MB", "RAM"),
    ]
    if valid_values(data.get("gpu_usage_percent", [])):
        summaries.append(summary(data["gpu_usage_percent"], "%", "GPU"))
    fig.suptitle(
        f"{session.session_id}  |  {count} samples, {seconds[-1]:.1f} s\n" + "   ".join(summaries),
        fontsize=10,
    )
    fig.tight_layout()

    output = Path(args.output) if args.output else session.samples_path.with_suffix(".png")
    fig.savefig(output, dpi=130)
    print(f"Saved {output}")


if __name__ == "__main__":
    main()
