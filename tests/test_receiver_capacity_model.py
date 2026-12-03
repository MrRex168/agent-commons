"""Model receiver admission using the staging schedule and synthetic timings."""

from collections import defaultdict, deque
from heapq import heappop, heappush

import pytest

from agent_commons.config import Settings
from scripts.staging.validate import DURATION_SECONDS, _offsets


def completed_pairs(limit: int, *, uneven: bool) -> int:
    # Model successful protected refresh followed by receiver admission.
    # Arrival delay covers refresh and transport. Replies take a fixed 60 ms.
    def delay(now):
        return (40 if now // 1000 % 2 else 80) if uneven else 60

    pending = []
    for caller in range(5):
        for offset in _offsets(caller, functional=False):
            due = round(offset * 1000)
            heappush(pending, (due + delay(due), caller, "send"))

    fields = Settings.model_fields
    interval = 1000 / fields["preview_task_rate_per_grant"].default
    burst = fields["preview_task_burst_per_grant"].default
    next_slot = defaultdict(int)
    instance = deque()
    completed = 0
    while pending:
        now, caller, method = heappop(pending)
        if now >= DURATION_SECONDS * 1000:
            break
        if next_slot[caller] > now + (burst - 1) * interval:
            continue
        next_slot[caller] = max(now, next_slot[caller]) + interval
        while instance and instance[0] <= now - 1000:
            instance.popleft()
        if len(instance) >= limit:
            continue
        instance.append(now)
        reply = now + 60
        if method == "send":
            heappush(pending, (reply + delay(reply), caller, "get"))
        elif reply <= DURATION_SECONDS * 1000:
            completed += 1
    return completed


@pytest.mark.parametrize(
    "limit, fixed, uneven",
    [(10, 299, 270), (12, 299, 300), (14, 299, 300)],
)
def test_receiver_headroom_for_fixed_and_uneven_arrivals(limit, fixed, uneven):
    assert completed_pairs(limit, uneven=False) == fixed
    assert completed_pairs(limit, uneven=True) == uneven
