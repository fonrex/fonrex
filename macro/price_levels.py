"""The US GNP price-level index on the base of Ohlson's O-score (1968 = 100).

The index is kept as FRED publishes it (``GNP_DEFLATOR_SERIES`` of
``macro/short_rates.py``: annual, 2017 = 100). Ohlson (1980) deflates the total assets
of the size term by the GNP price-level index with 1968 = 100: the index of a year is
rebased with the 1968 value of the same series, never of another one. A year not
published yet (the BEA publishes a year some nine months after its end) takes the last
year published at most ``CARRY_YEARS`` before it, and says which.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

BASE_YEAR = 1968
CARRY_YEARS = 1
_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class PriceLevel:
    """The index of a year on the 1968 base and the year it was read for, or why there is
    none (``reason``); ``warning`` says when the index of an earlier year was taken."""

    index: Decimal | None
    year: int | None
    reason: str | None = None
    warning: str | None = None

    @property
    def note(self) -> str | None:
        """What a reader of the score must know about the index: why it is missing, or
        that it is the one of an earlier year."""
        return self.reason or self.warning


def rebased_index(observations: Iterable[tuple[date, Decimal]], year: int) -> PriceLevel:
    """The index of ``year`` with 1968 = 100, from the stored observations of FRED."""
    by_year = {period.year: value for period, value in observations}
    if not by_year:
        return PriceLevel(
            None,
            None,
            "no GNP price-level index stored: load it with "
            "scripts/load_short_rates.py --source fred",
        )
    base = by_year.get(BASE_YEAR)
    if base is None or base <= 0:
        return PriceLevel(None, None, f"no GNP price-level index for {BASE_YEAR}, its base year")
    for candidate in range(year, year - CARRY_YEARS - 1, -1):
        value = by_year.get(candidate)
        if value is not None:
            warning = None
            if candidate != year:
                warning = (
                    f"GNP price-level index of {year} not published yet: "
                    f"the one of {candidate} taken"
                )
            return PriceLevel(value / base * _HUNDRED, candidate, warning=warning)
    return PriceLevel(
        None,
        None,
        f"no GNP price-level index for {year} nor the {CARRY_YEARS} year(s) before",
    )
