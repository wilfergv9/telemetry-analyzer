#!/usr/bin/env python3
"""Plot a Telemetry Analyzer session CSV as stacked panels sharing the time axis.

Usage:
    python3 tools/plot_session.py                              # latest session in sessions/
    python3 tools/plot_session.py sessions/session_20261203/   # a session directory
    python3 tools/plot_session.py sessions/some.csv            # a specific CSV file
    python3 tools/plot_session.py -o report.png                # choose the output path

Empty CSV fields mean N/D (no data) and are drawn as gaps, never as zeros.
"""

import argparse
import csv
import math
import sys
from pathlib import Path

import matplotlib.pyplot as plt

# (CSV column, panel title, line color, fixed y-limits or None)
PANELS = [
    ("cpu_usage_percent", "CPU usage (%)", "tab:blue", (0, 100)),
    ("cpu_temp_celsius", "CPU temperature (°C)", "tab:red", None),
    ("ram_used_mb", "RAM used (MB)", "tab:green", None),
    ("gpu_usage_percent", "GPU usage (%)", "tab:cyan", (0, 100)),
    ("gpu_temp_celsius", "GPU temperature (°C)", "tab:brown", None),
    ("vram_used_mb", "VRAM used (MB)", "tab:olive", None),
    ("process_rss_mb", "Process memory (MB)", "tab:purple", None),
    ("process_threads", "Process threads", "tab:orange", None),
]

# Panels with these prefixes are only drawn when their column exists and has data
# (no PID monitored, no NVIDIA GPU, or an older CSV without GPU columns).
OPTIONAL_PREFIXES = ("process_", "gpu_", "vram_")


def to_float(text):
    """Empty field -> NaN (N/D); matplotlib draws NaN as a gap in the line."""
    return float(text) if text.strip() else math.nan


def load_session(path):
    """Read the CSV into a dict: column name -> list of floats (NaN for N/D)."""
    with open(path, newline="") as file:
        reader = csv.DictReader(file)
        columns = {name: [] for name in reader.fieldnames or []}
        for row in reader:
            for name in columns:
                columns[name].append(to_float(row[name]))
    return columns


def valid_values(values):
    return [v for v in values if not math.isnan(v)]


def summary(values, unit, label):
    valid = valid_values(values)
    if not valid:
        return f"{label} N/D"
    return f"{label} avg {sum(valid) / len(valid):.1f}{unit} max {max(valid):.1f}{unit}"


def latest_session(directory):
    base = Path(directory)
    folder_files = sorted(
        path for path in base.glob("session_*/samples.csv")
        if path.is_file()
    )
    if folder_files:
        return folder_files[-1]  # folder names contain the date, so the last one is the newest

    legacy_files = sorted(
        path for path in base.glob("session_*.csv")
        if path.is_file() and not path.name.endswith("_events.csv")
    )
    if legacy_files:
        return legacy_files[-1]

    sys.exit(f"No session files found in '{directory}'.")


def main():
    parser = argparse.ArgumentParser(description="Plot a session CSV.")
    parser.add_argument("csv_path", nargs="?", help="session folder or CSV (default: newest in sessions/)")
    parser.add_argument("-o", "--output", help="output PNG (default: inside the session folder)")
    args = parser.parse_args()

    if args.csv_path:
        csv_path = Path(args.csv_path)
        if csv_path.is_dir():
            csv_path = csv_path / "samples.csv"
    else:
        csv_path = latest_session("sessions")
    data = load_session(csv_path)
    timestamps = data.get("timestamp_ms", [])
    if len(timestamps) < 2:
        sys.exit(f"'{csv_path}' needs at least 2 samples to draw a plot.")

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
        ax.plot(seconds, values, color=color, linewidth=1.5, marker=marker, markersize=3)
        ax.set_ylabel(title, fontsize=9)
        ax.grid(True, alpha=0.3)
        if limits:
            ax.set_ylim(*limits)
        if not valid_values(values):
            ax.text(0.5, 0.5, "N/D (no data)", transform=ax.transAxes,
                    ha="center", va="center", color="gray")

    # Mark the moment the monitored process disappears (its columns go from data to N/D).
    process_values = data.get("process_threads", [])
    valid_indexes = [i for i, v in enumerate(process_values) if not math.isnan(v)]
    if valid_indexes and valid_indexes[-1] < count - 1:
        end_time = seconds[valid_indexes[-1] + 1]
        for ax in axes.flatten():
            ax.axvline(end_time, color="gray", linestyle="--", linewidth=1)
        axes.flatten()[0].text(end_time, 1.02, " process ended", transform=axes.flatten()[0].get_xaxis_transform(),
                               fontsize=8, color="gray", va="bottom")

    axes.flatten()[-1].set_xlabel("Time since first sample (s)")
    summaries = [
        summary(data["cpu_usage_percent"], "%", "CPU"),
        summary(data["cpu_temp_celsius"], "°C", "Temp"),
        summary(data["ram_used_mb"], " MB", "RAM"),
    ]
    if valid_values(data.get("gpu_usage_percent", [])):
        summaries.append(summary(data["gpu_usage_percent"], "%", "GPU"))
    session_label = (
        csv_path.parent.name
        if csv_path.name == "samples.csv" and csv_path.parent.name
        else csv_path.name
    )
    fig.suptitle(
        f"{session_label}  |  {count} samples, {seconds[-1]:.1f} s\n" + "   ".join(summaries),
        fontsize=10,
    )
    fig.tight_layout()

    output = Path(args.output) if args.output else csv_path.with_suffix(".png")
    fig.savefig(output, dpi=130)
    print(f"Saved {output}")


if __name__ == "__main__":
    main()
