from copy import deepcopy

import pytest

from scripts.staging.native_capacity_evidence import reconcile


@pytest.fixture
def report():
    return {
        "scheduled_pairs": 300,
        "calls_attempted": 592,
        "outcomes": {
            "completed": 294,
            "completed_late": 1,
            "get_failed": 1,
            "missed_start_slot": 4,
        },
        "sdk_failures": [{"phase": "get", "stage": "sdk_protected_refresh", "count": 1}],
        "successful_call_p95_ms": 250,
    }


def test_failed_late_and_unsent_pairs_all_count_against_gate(report):
    assert reconcile(report) == {
        "completed": 294,
        "attempted_calls": 592,
        "missed_schedules": 4,
        "sdk_failures": 1,
        "pair_and_latency_pass": False,
    }


@pytest.mark.parametrize("removed", ["pair", "attempt", "failure"])
def test_incomplete_accounting_is_rejected(report, removed):
    tampered = deepcopy(report)
    if removed == "pair":
        tampered["outcomes"].pop("completed_late")
    elif removed == "attempt":
        tampered["calls_attempted"] -= 1
    else:
        tampered["sdk_failures"].clear()
    with pytest.raises(ValueError):
        reconcile(tampered)
