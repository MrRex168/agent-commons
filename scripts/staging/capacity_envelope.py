"""Integer-millisecond model of the C7 disposable typed capacity probe."""

from collections import Counter

CALLERS = 5
CUTOFF_MS = 60_000
DWELL_MS = 450
MAX_START_SLIP_MS = 800


def offer_ms(caller: int, sequence: int, *, uneven: bool = False) -> int:
    return sequence * 1000 + caller * 200 + (40 if uneven and sequence % 2 == 0 else 0)


def model(overhead_ms: int, *, uneven: bool = False) -> Counter[str]:
    """Replay constant non-dwell overhead, with perfect wakeups and successful tasks."""
    if overhead_ms < 0:
        raise ValueError("Overhead must be nonnegative")
    outcomes: Counter[str] = Counter()
    for caller in range(CALLERS):
        previous_complete = 0
        for sequence in range(60):
            due = offer_ms(caller, sequence, uneven=uneven)
            start = max(due, previous_complete)
            if start > due + MAX_START_SLIP_MS:
                outcomes["missed"] += 1
                continue
            previous_complete = start + DWELL_MS + overhead_ms
            outcomes["on_time" if previous_complete <= CUTOFF_MS else "late"] += 1
    return outcomes
