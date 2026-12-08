import pytest

from scripts.staging.capacity_envelope import CUTOFF_MS, DWELL_MS, model, offer_ms
from scripts.staging.validate import DURATION_SECONDS, PAIR_COUNT, _offsets


def test_matches_fixed_staging_offers():
    assert CUTOFF_MS == 1000 * DURATION_SECONDS
    assert PAIR_COUNT == 300
    for caller in range(5):
        assert [offer_ms(caller, seq) for seq in range(60)] == [
            round(1000 * offset) for offset in _offsets(caller, False)
        ]


def test_only_two_offers_must_finish_late_at_zero_overhead():
    for uneven in (False, True):
        assert [
            (caller, seq)
            for caller in range(5)
            for seq in range(60)
            if offer_ms(caller, seq, uneven=uneven) + DWELL_MS > CUTOFF_MS
        ] == [(3, 59), (4, 59)]
        assert offer_ms(4, 58, uneven=uneven) == (58_840 if uneven else 58_800)


@pytest.mark.parametrize("uneven", [False, True])
@pytest.mark.parametrize(
    ("overhead", "on_time"),
    [(0, 298), (100, 298), (150, 298), (151, 297), (350, 297), (351, 296)],
)
def test_includes_equality_at_cutoff(overhead, on_time, uneven):
    assert model(overhead, uneven=uneven) == {"on_time": on_time, "late": 300 - on_time}


@pytest.mark.parametrize("overhead", [600, 700])
def test_serial_contention_accounts_for_missed_offers(overhead):
    counts = model(overhead)
    assert counts["missed"] > 0
    assert sum(counts.values()) == PAIR_COUNT
