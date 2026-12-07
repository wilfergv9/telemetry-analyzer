"""Shared CSV loading and discovery helpers for Telemetry Analyzer session tools."""

import csv
import math
import sys
from pathlib import Path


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
