"""CLI for discovering, listing, and comparing Telemetry Analyzer sessions."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.comparison import (
    compare_groups,
    discover_sessions,
    group_sessions_by_config,
    group_sessions_by_game,
)
from tools.diagnostics import compute_overview
from tools.session_io import ConfigFingerprint, Session, game_id, load_session


def _format_fingerprint_brief(fp: ConfigFingerprint) -> str:
    parts = [
        f"driver={fp.gpu_driver or 'N/D'}",
        f"kernel={fp.kernel or 'N/D'}",
        f"distro={fp.distro or 'N/D'}",
        f"compat={fp.compat_tool or 'N/D'}",
    ]
    if fp.tags:
        tag_str = ", ".join(f"{k}={v}" for k, v in fp.tags)
        parts.append(f"tags=[{tag_str}]")
    return " | ".join(parts)


def _discover_or_exit(sessions_dir: Path) -> list[Session]:
    try:
        return discover_sessions(sessions_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        sys.exit(f"Failed to load sessions from '{sessions_dir}': {exc}")


def _format_config_lines(
    sessions: list[Session],
    *,
    include_short: bool = False,
) -> tuple[list[tuple[ConfigFingerprint, list[Session]]], list[str], list[str]]:
    all_overviews = {s.samples_path: compute_overview(s) for s in sessions}
    excluded_short: list[str] = []
    selected: list[Session] = []
    for session in sessions:
        if all_overviews[session.samples_path]["is_short"] and not include_short:
            excluded_short.append(session.session_id)
        else:
            selected.append(session)

    configs = group_sessions_by_config(selected)
    all_by_fp = dict(group_sessions_by_config(sessions))
    lines: list[str] = []
    for idx, (fp, _) in enumerate(configs):
        full_group = all_by_fp[fp]
        short_count = sum(1 for s in full_group if all_overviews[s.samples_path]["is_short"])
        valid_count = len(full_group) - short_count
        lines.append(
            f"  [{idx}] valid={valid_count}, short={short_count} — {_format_fingerprint_brief(fp)}"
        )
    return configs, excluded_short, lines


def _list_sessions(sessions_dir: Path, *, include_short: bool = False) -> int:
    sessions = _discover_or_exit(sessions_dir)
    if not sessions:
        print(f"No sessions found in '{sessions_dir}'.")
        return 0

    overviews = {s.samples_path: compute_overview(s) for s in sessions}
    by_game = group_sessions_by_game(sessions)
    for gid, game_sessions in by_game.items():
        display = game_id(game_sessions[0]).display_name
        short_total = sum(1 for s in game_sessions if overviews[s.samples_path]["is_short"])
        valid_total = len(game_sessions) - short_total
        label = f"{gid} ({display})" if display != gid else gid
        print(f"{label} — valid={valid_total}, short={short_total}")

        all_configs = group_sessions_by_config(game_sessions)
        if include_short:
            for idx, (fp, group) in enumerate(all_configs):
                group_short = sum(1 for s in group if overviews[s.samples_path]["is_short"])
                group_valid = len(group) - group_short
                print(
                    f"  [{idx}] valid={group_valid}, short={group_short} — {_format_fingerprint_brief(fp)}"
                )
        else:
            eligible = [
                s for s in game_sessions if not overviews[s.samples_path]["is_short"]
            ]
            eligible_configs = group_sessions_by_config(eligible)
            eligible_fps = {fp for fp, _ in eligible_configs}
            all_by_fp = dict(all_configs)
            for idx, (fp, _) in enumerate(eligible_configs):
                full_group = all_by_fp[fp]
                group_short = sum(1 for s in full_group if overviews[s.samples_path]["is_short"])
                group_valid = len(full_group) - group_short
                print(
                    f"  [{idx}] valid={group_valid}, short={group_short} — {_format_fingerprint_brief(fp)}"
                )
            for fp, full_group in all_configs:
                if fp not in eligible_fps:
                    print(
                        f"  [-] valid=0, short={len(full_group)} — {_format_fingerprint_brief(fp)}"
                    )
    return 0


def _format_num(value: float | None, suffix: str = "") -> str:
    if value is None:
        return "N/D"
    return f"{value:.2f}{suffix}"


def _format_signed(value: float | None, suffix: str = "") -> str:
    if value is None:
        return "N/D"
    return f"{value:+.2f}{suffix}"


def _render_markdown(report: dict[str, Any]) -> str:
    title = report["game_id"]
    if report["display_name"] != report["game_id"]:
        title = f"{report['game_id']} ({report['display_name']})"

    group_a = report["groups"]["a"]
    group_b = report["groups"]["b"]
    lines = [
        f"# Session comparison: {title}",
        "",
        f"- Mode: `{report['mode']}`",
        f"- Evidence level: `{report['evidence_level']}`",
        f"- Group A ({group_a['session_count']}): {', '.join(f'`{sid}`' for sid in group_a['session_ids'])}",
        f"- Group B ({group_b['session_count']}): {', '.join(f'`{sid}`' for sid in group_b['session_ids'])}",
    ]
    if report["included_short_sessions"]:
        included = ", ".join(f"`{sid}`" for sid in report["included_short_sessions"])
        lines.append(f"- Warning: short sessions (< 5 min) included: {included}")
    if report["excluded_short_sessions"]:
        excluded = ", ".join(f"`{sid}`" for sid in report["excluded_short_sessions"])
        lines.append(f"- Excluded short sessions (< 5 min): {excluded}")

    lines.extend(["", "## Context diff", ""])
    if not report["context_diff"]:
        lines.append("Identical configuration context.")
    else:
        lines.extend(
            [
                "| Field | A | B |",
                "| --- | --- | --- |",
            ]
        )
        for diff in report["context_diff"]:
            val_a = diff["a"] if diff["a"] is not None else "N/D"
            val_b = diff["b"] if diff["b"] is not None else "N/D"
            lines.append(f"| `{diff['field']}` | `{val_a}` | `{val_b}` |")

    lines.extend(["", "## Metric comparison", ""])
    if not report["metric_diffs"]:
        lines.append("No metrics available to compare.")
    else:
        lines.extend(
            [
                "| Metric | Stat | A | B | Delta | Rel % | Verdict |",
                "| --- | --- | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for row in report["metric_diffs"]:
            lines.append(
                f"| `{row['metric']}` | `{row['stat']}` | "
                f"{_format_num(row['a']['median'])} | "
                f"{_format_num(row['b']['median'])} | "
                f"{_format_signed(row['abs_diff'])} | "
                f"{_format_signed(row['rel_diff_pct'], '%')} | "
                f"`{row['verdict']}` |"
            )

    lines.extend(["", "## Limits", ""])
    lines.extend(f"- {limit}" for limit in report["limits"])
    return "\n".join(lines).rstrip() + "\n"


def _write_report(
    report: dict[str, Any],
    json_report: str,
    output_dir: Path,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_game_id = re.sub(r"[^A-Za-z0-9_.-]", "_", report["game_id"]) or "unknown"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"{safe_game_id}_{stamp}"
    json_path = output_dir / f"{stem}.json"
    markdown_path = output_dir / f"{stem}.md"
    json_path.write_text(json_report + "\n", encoding="utf-8")
    markdown_path.write_text(_render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover, group, and compare Telemetry Analyzer sessions."
    )
    parser.add_argument(
        "sessions",
        nargs="*",
        help="two session paths for explicit pair comparison (session_a session_b)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="list discovered games and numbered configurations",
    )
    parser.add_argument(
        "--game",
        metavar="GAME_ID",
        help="compare configurations for a specific game_id",
    )
    parser.add_argument(
        "--configs",
        nargs=2,
        type=int,
        metavar=("IDX_A", "IDX_B"),
        help="configuration indexes to compare when using --game",
    )
    parser.add_argument(
        "--sessions-dir",
        default="sessions",
        help="root directory containing session_* folders (default: sessions)",
    )
    parser.add_argument(
        "--include-short",
        action="store_true",
        help="include short sessions (< 5 min) in the comparison",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="print JSON report to stdout without writing files",
    )
    parser.add_argument(
        "--output-dir",
        help="directory for output reports (default: <sessions-dir>/_comparisons)",
    )
    args = parser.parse_args(argv)

    sessions_dir = Path(args.sessions_dir)
    if args.list:
        if args.game or args.sessions or args.configs is not None:
            parser.error("--list cannot be combined with --game, --configs, or positional sessions.")
        return _list_sessions(sessions_dir, include_short=args.include_short)

    if args.game and args.sessions:
        parser.error("Use either --game or two positional session paths, not both.")
    if args.configs is not None and not args.game:
        parser.error("--configs requires --game.")

    if args.game:
        all_sessions = _discover_or_exit(sessions_dir)
        by_game = group_sessions_by_game(all_sessions)
        game_sessions = by_game.get(args.game)
        if not game_sessions:
            sys.exit(f"No sessions found for game '{args.game}' in '{sessions_dir}'.")

        configs, excluded_short, config_lines = _format_config_lines(
            game_sessions, include_short=args.include_short
        )
        if len(configs) < 2:
            short_hint = (
                f" ({len(excluded_short)} short session(s) excluded; pass --include-short to include them)"
                if excluded_short
                else ""
            )
            sys.exit(
                f"Game '{args.game}' has only {len(configs)} configuration(s) available to compare{short_hint}."
            )

        if args.configs is None:
            if len(configs) == 2:
                idx_a, idx_b = 0, 1
            else:
                listing = "\n".join(config_lines)
                sys.exit(
                    f"Game '{args.game}' has {len(configs)} configurations; specify --configs A B:\n{listing}"
                )
        else:
            idx_a, idx_b = args.configs
            if idx_a == idx_b:
                sys.exit("--configs indexes must be different.")
            if not (0 <= idx_a < len(configs) and 0 <= idx_b < len(configs)):
                sys.exit(f"--configs indexes must be between 0 and {len(configs) - 1}.")

        report = compare_groups(
            configs[idx_a][1],
            configs[idx_b][1],
            mode="configs",
            include_short=args.include_short,
            excluded_short_ids=excluded_short,
        )
    elif len(args.sessions) == 2:
        try:
            session_a = load_session(args.sessions[0], sessions_dir=sessions_dir)
            session_b = load_session(args.sessions[1], sessions_dir=sessions_dir)
        except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as exc:
            sys.exit(str(exc))

        if session_a.samples_path.resolve() == session_b.samples_path.resolve():
            sys.exit(f"Cannot compare a session with itself: '{session_a.samples_path}'.")

        gid_a = game_id(session_a).game_id
        gid_b = game_id(session_b).game_id
        if gid_a != gid_b:
            sys.exit(f"Cannot compare sessions from different games: '{gid_a}' vs '{gid_b}'.")

        short_ids = [
            s.session_id for s in (session_a, session_b) if compute_overview(s)["is_short"]
        ]
        if short_ids and not args.include_short:
            joined = ", ".join(short_ids)
            sys.exit(
                f"Short session(s) (< 5 min) cannot be compared by default ({joined}); "
                "pass --include-short to override."
            )

        try:
            report = compare_groups(
                [session_a],
                [session_b],
                mode="pair",
                include_short=args.include_short,
            )
        except ValueError as exc:
            sys.exit(str(exc))
    else:
        parser.error("Provide --list, --game GAME_ID, or two session paths (session_a session_b).")

    json_report = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    if args.no_write:
        print(json_report)
        return 0

    output_dir = Path(args.output_dir) if args.output_dir else sessions_dir / "_comparisons"
    json_path, markdown_path = _write_report(report, json_report, output_dir)
    print(f"Wrote {json_path} and {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
