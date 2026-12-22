"""The growth the analysts expect over the twelve months that follow an EPS.

The EPS model of the DCF starts from the trailing EPS (the last twelve months), while the
analysts give their growth by fiscal year: ``0y`` from the last fiscal year to the current
one, ``+1y`` from the current one to the next. Applying ``0y`` to a trailing EPS that
already covers nine months of the current year counts most of that change twice.

With ``part`` the part of the current fiscal year already in the EPS, the EPS of the last
twelve months and of the next twelve are read on the analysts' own path, the last fiscal
year being 1:

    current = 1 + g0                 following = current × (1 + g1)
    last twelve months = (1 - part) + part × current
    next twelve months = (1 - part) × current + part × following

and the growth is the ratio of the two, less 1: ``g0`` when nothing of the year is
reported, ``g1`` when all of it is. Only growth rates are used, never the estimated EPS:
the analysts' EPS is adjusted, the trailing EPS is as published.
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

_ONE = Decimal(1)
_ZERO = Decimal(0)


@dataclass(frozen=True)
class NextYearGrowth:
    """A growth over the next twelve months, and what the reader must know about it."""

    value: Decimal
    warning: str | None = None


def _months_before(day: date, months: int) -> date:
    """``day`` moved back by calendar months; a month end stays a month end."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    last = monthrange(year, month + 1)[1]
    is_month_end = day.day == monthrange(day.year, day.month)[1]
    return date(year, month + 1, last if is_month_end else min(day.day, last))


def trailing_eps_end(current_quarter_end: date | None) -> date | None:
    """Last day of the trailing twelve months: the quarter before the one in progress."""
    return None if current_quarter_end is None else _months_before(current_quarter_end, 3)


def reported_part(eps_end: date | None, current_year_end: date | None) -> Decimal | None:
    """Part of the current fiscal year covered by an EPS ending on ``eps_end`` (0 to 1).

    ``None`` when one of the dates is unknown.
    """
    if eps_end is None or current_year_end is None:
        return None
    year_start = _months_before(current_year_end, 12)
    part = Decimal((eps_end - year_start).days) / Decimal((current_year_end - year_start).days)
    return max(_ZERO, min(_ONE, part))


def next_year_growth(
    current_year: Decimal | None, next_year: Decimal | None, part: Decimal | None
) -> NextYearGrowth | None:
    """The growth to apply to an EPS holding ``part`` of the current fiscal year.

    ``current_year`` and ``next_year`` are the analysts' growths ``0y`` and ``+1y``;
    ``None`` when they give neither.
    """
    if current_year is None:
        return None if next_year is None else NextYearGrowth(next_year)
    current = _ONE + current_year
    if current <= _ZERO:
        # Tested before the dates: the growth of the next year is measured from that loss.
        return NextYearGrowth(
            current_year,
            "The analysts expect no profit this fiscal year: their growth cannot be read on "
            "the trailing EPS, and the value of the EPS model is not reliable.",
        )
    if part is None:
        if next_year is not None:
            # The year after cannot be in the trailing EPS: nothing is counted twice.
            return NextYearGrowth(
                next_year,
                "Dates of the analyst estimates unknown: growth of the next fiscal year used.",
            )
        return NextYearGrowth(
            current_year,
            "Dates of the analyst estimates unknown: the growth of the current fiscal year "
            "may already be in the trailing EPS.",
        )

    warning = None
    if next_year is None and part > _ZERO:
        warning = "No analyst growth for the next fiscal year: its EPS is taken as unchanged."
    following = current * (_ONE + (next_year if next_year is not None else _ZERO))
    last_twelve = (_ONE - part) + part * current
    next_twelve = (_ONE - part) * current + part * following
    return NextYearGrowth(next_twelve / last_twelve - _ONE, warning)
