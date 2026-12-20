"""Counterbalanced experiment scheduling helper (A-B-B-A, B-A-A-B, A-B-A-B)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from typing import Any

VALID_ORDERS = ("abba", "baab", "abab")


@dataclass(frozen=True)
class ScheduleSlot:
    slot: int
    arm: str
    arm_index: int
    label: str


def build_schedule(order: str, rounds: int) -> list[ScheduleSlot]:
    """Return an ordered list of A/B experiment slots for the given order and pair count."""
    if not isinstance(order, str):
        raise ValueError(f"Invalid order {order!r}: expected one of {', '.join(VALID_ORDERS)}.")
    normalized = order.strip().lower()
    if normalized not in VALID_ORDERS:
        raise ValueError(
            f"Invalid order '{order}': expected one of {', '.join(VALID_ORDERS)}."
        )
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise ValueError(f"Invalid rounds {rounds!r}: expected an integer >= 1.")

    slots: list[ScheduleSlot] = []
    arm_counts = {"A": 0, "B": 0}
    slot_num = 1
    for pair_idx in range(1, rounds + 1):
        if normalized == "abab":
            pair = ("A", "B")
        elif normalized == "abba":
            pair = ("A", "B") if pair_idx % 2 == 1 else ("B", "A")
        else:  # baab
            pair = ("B", "A") if pair_idx % 2 == 1 else ("A", "B")

        for arm in pair:
            arm_counts[arm] += 1
            arm_index = arm_counts[arm]
            slots.append(
                ScheduleSlot(
                    slot=slot_num,
                    arm=arm,
                    arm_index=arm_index,
                    label=f"{arm}{arm_index}",
                )
            )
            slot_num += 1

    return slots


def schedule_summary(order: str, rounds: int) -> dict[str, Any]:
    """Compute slot sequence and linear thermal-drift balance statistics."""
    normalized = order.strip().lower() if isinstance(order, str) else order
    slots = build_schedule(order, rounds)
    a_slots = [s.slot for s in slots if s.arm == "A"]
    b_slots = [s.slot for s in slots if s.arm == "B"]
    mean_slot_a = sum(a_slots) / len(a_slots)
    mean_slot_b = sum(b_slots) / len(b_slots)
    linear_drift_imbalance = mean_slot_b - mean_slot_a
    cancels_linear_drift = abs(linear_drift_imbalance) < 1e-9

    recommendation: str | None = None
    if normalized == "abab":
        recommendation = (
            "Alternating A-B order puts arm B +1.00 slot later on average; prefer "
            "--order abba with an even --rounds (2, 4, 6) to cancel linear thermal drift."
        )
    elif not cancels_linear_drift:
        recommendation = (
            f"Odd --rounds ({rounds}) cannot cancel linear drift to exactly 0 "
            f"(imbalance {linear_drift_imbalance:+.2f} slots); use an even --rounds "
            "(e.g. 2, 4, or 6) for exact 0.00 linear drift cancellation."
        )

    return {
        "order": normalized,
        "rounds": rounds,
        "total_slots": len(slots),
        "sequence": [s.label for s in slots],
        "slots": [asdict(s) for s in slots],
        "mean_slot_a": mean_slot_a,
        "mean_slot_b": mean_slot_b,
        "linear_drift_imbalance": linear_drift_imbalance,
        "cancels_linear_drift": cancels_linear_drift,
        "recommendation": recommendation,
    }


def format_schedule_text(summary: dict[str, Any]) -> str:
    """Format a schedule summary dictionary for terminal display."""
    sequence_str = " -> ".join(summary["sequence"])
    cancels = "yes" if summary["cancels_linear_drift"] else "no"
    lines = [
        f"Order: {summary['order']} ({summary['rounds']} pair(s), {summary['total_slots']} slots)",
        f"Sequence: {sequence_str}",
        (
            f"Mean slot (A vs B): {summary['mean_slot_a']:.2f} vs "
            f"{summary['mean_slot_b']:.2f}"
        ),
        (
            f"Linear drift imbalance (B - A): {summary['linear_drift_imbalance']:+.2f} "
            f"slot(s) (cancels linear drift: {cancels})"
        ),
    ]
    if summary.get("recommendation"):
        lines.append(f"Note: {summary['recommendation']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate counterbalanced A/B experiment schedules."
    )
    parser.add_argument(
        "--order",
        default="abba",
        help=f"slot ordering strategy: {', '.join(VALID_ORDERS)} (default: abba)",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=3,
        help="number of A/B pairs (default: 3; use even numbers for exact drift cancellation)",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("text", "tsv", "json"),
        default="text",
        help="output format (default: text)",
    )
    args = parser.parse_args(argv)

    try:
        summary = schedule_summary(args.order, args.rounds)
    except ValueError as exc:
        sys.exit(str(exc))

    if args.output_format == "tsv":
        for slot in summary["slots"]:
            print(f"{slot['slot']}\t{slot['arm']}\t{slot['arm_index']}\t{slot['label']}")
    elif args.output_format == "json":
        print(json.dumps(summary, indent=2, allow_nan=False))
    else:
        print(format_schedule_text(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
