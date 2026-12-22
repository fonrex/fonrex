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


def trailing_eps_end(last_balance: date | None, current_quarter_end: date | None) -> date | None:
    """Last day of the twelve months of the trailing EPS.

    The date of the last quarterly balance sheet, which a company publishing its results
    every half-year has for its half-years only: its quarter in progress may be the fourth
    one while its EPS stops in June. Without any, the quarter before the one in progress.
    """
    if last_balance is not None:
        return last_balance
    return None if current_quarter_end is None else _months_before(current_quarter_end, 3)


def year_before(year_end: date) -> date:
    """End of the fiscal year before the one ending on ``year_end``."""
    return _months_before(year_end, 12)


def reported_part(eps_end: date | None, current_year_end: date | None) -> Decimal | None:
    """Part of the current fiscal year covered by an EPS ending on ``eps_end`` (0 to 1).

    ``None`` when one of the dates is unknown.
    """
    if eps_end is None or current_year_end is None:
        return None
    year_start = year_before(current_year_end)
    part = Decimal((eps_end - year_start).days) / Decimal((current_year_end - year_start).days)
    return max(_ZERO, min(_ONE, part))


def next_year_growth(
    current_year: Decimal | None,
    next_year: Decimal | None,
    part: Decimal | None,
    *,
    current_eps: Decimal | None = None,
    last_year_was_a_loss: bool = False,
) -> NextYearGrowth | None:
    """The growth to apply to an EPS holding ``part`` of the current fiscal year.

    ``current_year`` and ``next_year`` are the analysts' growths ``0y`` and ``+1y``;
    ``None`` when they give neither. Yahoo measures a growth from the absolute value of the
    EPS of the year before: from -1.00 to -0.40 is +60 %. A growth alone does not tell a
    loss, so ``current_eps``, the EPS the analysts expect for ``0y``, tells the one of the
    current year, and ``last_year_was_a_loss`` the one of the year before.
    """
    if (current_eps is not None and current_eps <= _ZERO) or (
        current_year is not None and current_year <= -_ONE
    ):
        # Below -100 % the projected EPS would change sign from one year to the next.
        return NextYearGrowth(
            -_ONE,
            "The analysts expect no profit this fiscal year: a growth of -100 % is applied, "
            "and the value of the EPS model is not reliable.",
        )
    if current_year is None:
        return None if next_year is None else NextYearGrowth(next_year)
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
    if last_year_was_a_loss and current_year > _ONE:
        # From a loss to a profit, Yahoo's growth is always above 100 %; at or below it, the
        # analysts' own EPS of last year was a profit, whatever the published one.
        return NextYearGrowth(
            next_year if next_year is not None else _ZERO,
            "The last fiscal year was a loss: the growth of the current one, measured from "
            "it, is not used.",
        )

    current = _ONE + current_year
    warning = None
    if next_year is None and part > _ZERO:
        warning = "No analyst growth for the next fiscal year: its EPS is taken as unchanged."
    following = current * (_ONE + (next_year if next_year is not None else _ZERO))
    last_twelve = (_ONE - part) + part * current
    next_twelve = (_ONE - part) * current + part * following
    return NextYearGrowth(next_twelve / last_twelve - _ONE, warning)
