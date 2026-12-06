"""The US GNP price-level index on the 1968 base of Ohlson's O-score."""

from datetime import date
from decimal import Decimal

from macro.price_levels import PriceLevel, rebased_index

# Values of FRED (A001RD3A086NBEA, 2017 = 100), read on 2026-12-05.
OBSERVATIONS = [
    (date(1968, 1, 1), Decimal("18.246")),
    (date(2023, 1, 1), Decimal("122.361")),
    (date(2024, 1, 1), Decimal("125.496")),
    (date(2025, 1, 1), Decimal("128.801")),
]


def test_a_year_on_the_1968_base():
    level = rebased_index(OBSERVATIONS, 2025)
    assert level.year == 2025
    assert level.index == Decimal("128.801") / Decimal("18.246") * 100
    assert round(level.index) == 706


def test_1968_is_100():
    assert rebased_index(OBSERVATIONS, 1968).index == 100


def test_a_year_not_published_yet_takes_the_year_before_and_says_which():
    level = rebased_index(OBSERVATIONS, 2026)
    assert (level.year, level.index) == (2025, Decimal("128.801") / Decimal("18.246") * 100)
    assert level.reason is None
    assert (
        level.warning
        == level.note
        == ("GNP price-level index of 2026 not published yet: the one of 2025 taken")
    )


def test_a_year_published_has_no_warning():
    assert rebased_index(OBSERVATIONS, 2025).note is None


def test_not_further_back_than_one_year():
    level = rebased_index(OBSERVATIONS, 2027)
    assert level == PriceLevel(
        None, None, "no GNP price-level index for 2027 nor the 1 year(s) before"
    )


def test_without_1968_or_without_anything():
    assert rebased_index(OBSERVATIONS[1:], 2025).reason == (
        "no GNP price-level index for 1968, its base year"
    )
    assert rebased_index([], 2025).reason == (
        "no GNP price-level index stored: load it with scripts/load_short_rates.py --source fred"
    )
