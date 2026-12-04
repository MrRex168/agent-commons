"""Validate pair and failure accounting for the isolated C5 capacity probe."""

import argparse
import json
from pathlib import Path

from scripts.staging.validate import DEADLINE_MS, FUNCTIONAL_PAIR_COUNT, PAIR_COUNT

MISSES = {"missed_start_slot", "missed_previous_pair_overran", "missed_late_scheduler_wake"}
GET_OUTCOMES = {
    "completed",
    "completed_late",
    "get_failed",
    "submitted",
    "working",
    "rejected",
    "failed",
    "canceled",
    "input_required",
}


def reconcile(report: dict) -> dict[str, int | bool]:
    """Account for every scheduled pair and attempted SDK call."""
    counts = report["outcomes"]
    if any(
        outcome not in MISSES | GET_OUTCOMES | {"send_failed"}
        or type(count) is not int
        or count < 0
        for outcome, count in counts.items()
    ):
        raise ValueError("Invalid pair outcome")
    scheduled = report["scheduled_pairs"]
    if scheduled not in (FUNCTIONAL_PAIR_COUNT, PAIR_COUNT) or sum(counts.values()) != scheduled:
        raise ValueError("Pair outcomes do not match the schedule")
    gets = sum(counts.get(outcome, 0) for outcome in GET_OUTCOMES)
    calls = 2 * gets + counts.get("send_failed", 0)
    if calls != report["calls_attempted"]:
        raise ValueError("SDK calls do not match pair outcomes")

    failures = counts.get("send_failed", 0) + counts.get("get_failed", 0)
    attributed = report["sdk_failures"]
    if (
        any(type(row["count"]) is not int or row["count"] < 1 for row in attributed)
        or sum(row["count"] for row in attributed) != failures
    ):
        raise ValueError("SDK failures do not match stage attribution")

    completed = counts.get("completed", 0)
    required = FUNCTIONAL_PAIR_COUNT if scheduled == FUNCTIONAL_PAIR_COUNT else 297
    latency = report["successful_call_p95_ms"]
    return {
        "completed": completed,
        "attempted_calls": calls,
        "missed_schedules": sum(counts.get(outcome, 0) for outcome in MISSES),
        "sdk_failures": failures,
        "pair_and_latency_pass": completed >= required
        and latency is not None
        and latency <= DEADLINE_MS,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    with args.report.open("rb") as source:
        payload = source.read(256 * 1024 + 1)
    if len(payload) > 256 * 1024:
        raise SystemExit("Report exceeds the input size limit")
    print(json.dumps(reconcile(json.loads(payload))))


if __name__ == "__main__":
    main()
