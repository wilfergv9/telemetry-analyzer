"""Run session diagnostics and write Markdown and JSON reports."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from tools.diagnostics import analyze_session
from tools.html_report import write_html_report
from tools.import_mangohud import (
    DEFAULT_MANGOHUD_DIR_ENV,
    discover_mangohud_csv,
    import_mangohud_frames,
)
from tools.session_io import Session, load_session


def _output_paths(session: Session) -> tuple[Path, Path]:
    if session.samples_path.name == "samples.csv":
        return (
            session.session_dir / "analysis.json",
            session.session_dir / "analysis.md",
        )
    stem = session.samples_path.stem
    return (
        session.samples_path.with_name(f"{stem}_analysis.json"),
        session.samples_path.with_name(f"{stem}_analysis.md"),
    )


def _format_window(start_ms: int, end_ms: int, session_start_ms: int | None) -> str:
    duration_s = (end_ms - start_ms) / 1000.0
    if session_start_ms is None:
        return f"`{start_ms}`–`{end_ms}` ms ({duration_s:.1f} s)"
    rel_start = (start_ms - session_start_ms) / 1000.0
    rel_end = (end_ms - session_start_ms) / 1000.0
    return f"`+{rel_start:.1f} s`–`+{rel_end:.1f} s` ({duration_s:.1f} s)"


def _format_evidence(evidence: dict[str, Any]) -> str:
    if "threshold" in evidence:
        threshold = evidence["threshold"]
        bridged_gaps = evidence.get("bridged_gaps", 0)
        if bridged_gaps > 0:
            bridged_s = evidence.get("bridged_duration_ms", 0) / 1000.0
            q_min = evidence.get("qualifying_min", evidence["min"])
            r_min = evidence.get("range_min", evidence["min"])
            q_samples = evidence.get("qualifying_samples", evidence["sample_count"])
            base = (
                f"- Metric `{evidence['metric']}` (`{threshold['operator']} {threshold['value']}`): "
                f"qualifying_min `{q_min:.2f}`, range_min `{r_min:.2f}` "
                f"({bridged_gaps} bridged gap(s), `{bridged_s:.2f} s`), "
                f"avg `{evidence['avg']:.2f}`, max `{evidence['max']:.2f}` "
                f"({q_samples}/{evidence['sample_count']} qualifying samples)"
            )
        else:
            base = (
                f"- Metric `{evidence['metric']}` (`{threshold['operator']} {threshold['value']}`): "
                f"min `{evidence['min']:.2f}`, avg `{evidence['avg']:.2f}`, "
                f"max `{evidence['max']:.2f}` ({evidence['sample_count']} samples)"
            )
        extras: list[str] = []
        if "thermal_throttle_samples" in evidence:
            extras.append(
                f"NVML thermal throttle `{evidence['thermal_throttle_samples']}/{evidence['throttle_samples']}` "
                f"samples (`{evidence['thermal_throttle_pct']:.1f}%`), "
                f"power cap `{evidence['power_cap_samples']}` samples"
            )
        gpu_clock = evidence.get("gpu_clock_mhz")
        if isinstance(gpu_clock, dict):
            extras.append(
                f"GPU clock `{gpu_clock['min']:.0f}`/`{gpu_clock['avg']:.0f}`/`{gpu_clock['max']:.0f}` MHz "
                "(min/avg/max)"
            )
        if "gpu_usage_avg" in evidence:
            extras.append(
                f"GPU usage avg `{evidence['gpu_usage_avg']:.1f}%` "
                f"(max `{evidence['gpu_usage_max']:.1f}%`)"
            )
        swap_info = evidence.get("swap_used_mb")
        if isinstance(swap_info, dict):
            extras.append(
                f"Swap used `{swap_info['start_mb']:.0f}` -> `{swap_info['end_mb']:.0f}` MB "
                f"(net `{swap_info['net_gain_mb']:+.0f}` MB, max `{swap_info['max_mb']:.0f}` MB)"
            )
        if extras:
            return base + "\n- " + "; ".join(extras)
        return base
    if "slope_mb_per_min" in evidence:
        seg = evidence.get("segment_slopes_mb_per_min")
        seg_text = ""
        if isinstance(seg, dict):
            seg_text = (
                f"; segment slopes (MB/min): early `{_format_optional_stat(seg.get('early'))}`, "
                f"middle `{_format_optional_stat(seg.get('middle'))}`, "
                f"late `{_format_optional_stat(seg.get('late'))}`"
            )
        return (
            f"- Metric `{evidence['metric']}`: slope `{evidence['slope_mb_per_min']:.2f} MB/min`, "
            f"net gain `{evidence['net_gain_mb']:+.2f} MB` "
            f"(`{evidence['start_mb']:.2f}` -> `{evidence['end_mb']:.2f} MB`, "
            f"{evidence['sample_count']} samples{seg_text})"
        )
    return f"- Evidence: `{json.dumps(evidence, ensure_ascii=False)}`"


def _format_optional_stat(value: float | None) -> str:
    return "N/D" if value is None else f"{value:.2f}"


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and abs(value) != float("inf")
    )


def _format_optional_number(value: Any, precision: int, suffix: str = "") -> str:
    if not _is_finite_number(value):
        return "N/D"
    return f"{float(value):.{precision}f}{suffix}"


def _render_markdown(report: dict[str, Any], metadata: dict[str, Any] | None = None) -> str:
    session_start_ms = report.get("session_start_ms")
    lines = [
        f"# Session analysis: {report['session']}",
        "",
    ]
    if report.get("rules_version") is not None:
        lines.append(f"- Rules version: `{report['rules_version']}`")
        lines.append("")

    overview = report.get("overview")
    if overview is not None:
        duration_s = overview["duration_ms"] / 1000.0
        short_note = "; short session (< 5 min)" if overview["is_short"] else ""
        lines.extend(
            [
                "## Overview",
                "",
                f"- Duration: `{duration_s:.1f} s` ({overview['sample_count']} samples{short_note})",
                "",
            ]
        )
        overview_metrics = overview["metrics"]
        if overview_metrics:
            lines.extend(
                [
                    "| Metric | p5 | p50 | p95 | Max | Valid |",
                    "| --- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            threshold_lines: list[str] = []
            for metric, stats in overview_metrics.items():
                lines.append(
                    f"| `{metric}` | {_format_optional_stat(stats['p5'])} | "
                    f"{_format_optional_stat(stats['p50'])} | "
                    f"{_format_optional_stat(stats['p95'])} | "
                    f"{stats['max']:.2f} | {stats['valid_samples']} |"
                )
                pct_above = stats.get("pct_above")
                if pct_above:
                    shares = ", ".join(
                        f"`>={label}`: {pct:.1f}%" for label, pct in pct_above.items()
                    )
                    threshold_lines.append(f"  - `{metric}`: {shares}")
            if threshold_lines:
                lines.append("")
                lines.append("- Threshold shares (`pct_above`):")
                lines.extend(threshold_lines)
        else:
            lines.append("No valid metric samples.")

        frames = overview.get("frames")
        if frames is not None:
            lines.extend(
                [
                    "",
                    "### Frametime summary",
                    "",
                    (
                        f"- Frames: `{frames['frame_count']}` — "
                        f"FPS avg `{_format_optional_stat(frames['fps_avg'])}`, "
                        f"1% low `{_format_optional_stat(frames['fps_1_low'])}`, "
                        f"0.1% low `{_format_optional_stat(frames['fps_0_1_low'])}`"
                    ),
                    (
                        f"- Frametime (ms): p50 `{_format_optional_stat(frames['frametime_p50'])}`, "
                        f"p95 `{_format_optional_stat(frames['frametime_p95'])}`, "
                        f"max `{_format_optional_stat(frames['frametime_max'])}`"
                    ),
                    (
                        f"- Stutters (`>= {frames['stutter_threshold_ms']:.2f} ms`): "
                        f"`{frames['stutter_count']}`"
                    ),
                ]
            )
            if frames.get("dropped_anomalous_frames", 0) > 0:
                lines.append(
                    f"- Sanitized anomalous frames dropped: `{frames['dropped_anomalous_frames']}`"
                )
            if frames.get("fast_frame_warning"):
                lines.append(
                    f"- Warning: {frames['fast_frame_count']} fast frames (< 5 ms, "
                    f"{frames['fast_frame_share_pct']:.1f}% of frames; "
                    f"{frames['ultra_fast_frame_count']} < 2 ms) detected — menu, pause, "
                    "or loading transitions may inflate fps_avg and lower frametime_p50."
                )

        if isinstance(metadata, dict):
            self_overhead = metadata.get("engine_self_overhead")
            write_timing = metadata.get("write_timing")
            if isinstance(self_overhead, dict) or isinstance(write_timing, dict):
                lines.extend(
                    [
                        "",
                        "### Engine self-overhead",
                        "",
                    ]
                )
                if isinstance(self_overhead, dict):
                    cpu_pct = _format_optional_number(self_overhead.get("cpu_percent_of_wall"), 3, "%")
                    total_cpu = _format_optional_number(self_overhead.get("total_cpu_ms"), 2, " ms")
                    user_cpu = _format_optional_number(self_overhead.get("user_cpu_ms"), 2, " ms")
                    sys_cpu = _format_optional_number(self_overhead.get("system_cpu_ms"), 2, " ms")
                    rss_str = _format_optional_number(self_overhead.get("rss_mb"), 2, " MB")
                    peak_str = _format_optional_number(self_overhead.get("peak_rss_mb"), 2, " MB")
                    lines.append(
                        f"- Engine CPU: `{cpu_pct}` of wall time "
                        f"(`{total_cpu}` total: user `{user_cpu}`, sys `{sys_cpu}`)"
                    )
                    lines.append(f"- Engine RAM: RSS `{rss_str}`, peak RSS `{peak_str}`")
                if isinstance(write_timing, dict):
                    write_count = write_timing.get("write_count")
                    count_str = (
                        str(write_count)
                        if isinstance(write_count, int) and not isinstance(write_count, bool)
                        else "N/D"
                    )
                    avg_us = _format_optional_number(write_timing.get("avg_duration_us"), 1, " us")
                    max_us = _format_optional_number(write_timing.get("max_duration_us"), 1, " us")
                    raw_total = write_timing.get("total_duration_us")
                    total_ms = (
                        _format_optional_number(float(raw_total) / 1000.0, 3, " ms")
                        if _is_finite_number(raw_total)
                        else "N/D"
                    )
                    lines.append(
                        f"- CSV write+flush (`{count_str}` writes): "
                        f"avg `{avg_us}`, max `{max_us}`, total `{total_ms}`"
                    )
        lines.append("")

    lines.extend(
        [
            "## Rule status",
            "",
        ]
    )
    for status in report["rule_status"]:
        line = f"- `{status['rule']}`: `{status['status']}`"
        if "detail" in status:
            line += f" ({status['detail']})"
        if "segment_slopes_mb_per_min" in status:
            seg = status["segment_slopes_mb_per_min"]
            line += (
                f" — segment slopes (MB/min): early `{_format_optional_stat(seg.get('early'))}`, "
                f"middle `{_format_optional_stat(seg.get('middle'))}`, "
                f"late `{_format_optional_stat(seg.get('late'))}`"
            )
        if "reason" in status:
            line += f" — {status['reason']}"
        lines.append(line)

    lines.extend(["", "## Findings", ""])
    if not report["findings"]:
        lines.append("No findings.")
    for finding in report["findings"]:
        evidence = finding["evidence"]
        lines.extend(
            [
                f"### {finding['rule']}: {finding['hypothesis']}",
                "",
                f"- Confidence: `{finding['confidence']}`",
                f"- Window: {_format_window(finding['start_ms'], finding['end_ms'], session_start_ms)}",
                _format_evidence(evidence),
            ]
        )
        if finding["caveats"]:
            lines.append("- Caveats:")
            lines.extend(f"  - {caveat}" for caveat in finding["caveats"])
        lines.append("")

    pre_exit = report.get("pre_exit_summary")
    if pre_exit is not None:
        lines.extend(
            [
                "",
                "## Pre-exit context (R5)",
                "",
                f"- Event: `{pre_exit['event']}`",
                f"- Window: {_format_window(pre_exit['start_ms'], pre_exit['end_ms'], session_start_ms)}",
            ]
        )
        if pre_exit.get("exit_code") is not None:
            lines.append(f"- Exit code: `{pre_exit['exit_code']}`")
        if pre_exit.get("exit_signal") is not None:
            lines.append(f"- Terminated by signal: `{pre_exit['exit_signal']}`")
        lines.extend(
            [
                "",
                "| Metric | Min | Avg | Max | Samples |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for metric, stats in pre_exit["metrics"].items():
            lines.append(
                f"| `{metric}` | {stats['min']:.2f} | {stats['avg']:.2f} | "
                f"{stats['max']:.2f} | {stats['sample_count']} |"
            )
        if pre_exit["caveats"]:
            lines.extend(["", "Caveats:"])
            lines.extend(f"- {caveat}" for caveat in pre_exit["caveats"])

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Analyze a Telemetry Analyzer session.")
    parser.add_argument(
        "session_path",
        nargs="?",
        help="session folder or samples CSV (default: newest in sessions/)",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="print the JSON report without writing report files",
    )
    parser.add_argument(
        "--auto-import-mangohud",
        action="store_true",
        help=(
            "auto-discover and import frames.csv from --mangohud-dir when missing "
            "from a folder session"
        ),
    )
    parser.add_argument(
        "--mangohud-dir",
        metavar="DIR",
        help=(
            f"directory containing MangoHud CSV logs (implies --auto-import-mangohud; "
            f"default: ${DEFAULT_MANGOHUD_DIR_ENV} or ~/.local/share/mangohud-logs)"
        ),
    )
    parser.add_argument(
        "--html",
        action="store_true",
        help="also generate a self-contained interactive HTML report alongside analysis files",
    )
    args = parser.parse_args(argv)

    try:
        session = load_session(args.session_path)
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))

    if args.auto_import_mangohud or args.mangohud_dir is not None:
        frames_path = session.session_dir / "frames.csv"
        if session.samples_path.name == "samples.csv" and not frames_path.exists():
            try:
                mangohud_path = discover_mangohud_csv(session, args.mangohud_dir)
                frames_path, written_count, discarded, dropped_anomalous = import_mangohud_frames(
                    session, mangohud_path
                )
                session = load_session(session.session_dir)
            except (FileNotFoundError, OSError, ValueError) as exc:
                sys.exit(str(exc))
            status_stream = sys.stderr if args.no_write else sys.stdout
            import_notes: list[str] = []
            if discarded > 0:
                import_notes.append(f"discarded {discarded} out-of-window frames")
            if dropped_anomalous > 0:
                import_notes.append(f"dropped {dropped_anomalous} anomalous frames")
            suffix = f"; {'; '.join(import_notes)}" if import_notes else ""
            print(
                f"Auto-imported {frames_path} from {mangohud_path.name} "
                f"({written_count} frames{suffix})",
                file=status_stream,
            )

    report = analyze_session(session)
    json_report = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    if args.no_write:
        print(json_report)
        return

    json_path, markdown_path = _output_paths(session)
    json_path.write_text(json_report + "\n", encoding="utf-8")
    markdown_path.write_text(_render_markdown(report, metadata=session.metadata), encoding="utf-8")
    if args.html:
        html_path = write_html_report(session, report=report)
        print(f"Wrote {json_path}, {markdown_path}, and {html_path}")
    else:
        print(f"Wrote {json_path} and {markdown_path}")


if __name__ == "__main__":
    main()