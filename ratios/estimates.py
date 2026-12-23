"""The valuation of a listing on the analysts' estimates, without input or output.

The current fiscal year and the next one (Yahoo's ``0y`` and ``+1y``) have no statements
yet: their EPS and revenue are the mean of the analysts' estimates, the share price is the
last stored close, and everything else comes from the last fiscal year published. These
figures are never mixed with those of the fiscal years: they answer in a block of their own.

    eps = estimated EPS, in its own currency (said when it is not the one of the statements)
    pe = last close / estimated EPS, kept when negative
    peg = pe / the growth in percent of the EPS the analysts give; none without growth
    market_cap = last close x shares of the last fiscal year
    ps = market cap / estimated revenue
    enterprise_value = market cap + net debt (+ minority interests) of the last fiscal year
    ev_sales = enterprise value / estimated revenue

* **The growth is the analysts' own** (their estimate over their figure of the year
  before). Their EPS is adjusted, the published one is not: dividing one by the other
  would take an exceptional item for growth, as in ``valuation/eps_growth.py``.
* **The net debt is not estimated**: Yahoo gives no estimate of it, nor of the EBITDA, the
  free cash flow or the dividend, so no ratio is given on them.
* **Currencies.** The price is converted to the currency of the EPS for ``pe``, to the one
  of the statements for the rest. An estimate of unknown currency gives no ratio.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from ratios.engine import PERCENT, Family, enterprise_value
from ratios.inputs import (
    AMOUNT,
    PER_SHARE,
    TIMES,
    Line,
    MarketInputs,
    Measure,
    Operands,
    YearInputs,
)
from ratios.reasons import Reason

YAHOO = "yahoo"
# A 52/53-week year next to the month end Yahoo gives to the same year.
SAME_YEAR_DAYS = 15


@dataclass(frozen=True)
class Estimate:
    """The analysts' estimates of a fiscal year (``earnings_trend``)."""

    period: str  # "0y" or "+1y", relative to the day of the reading
    period_end: date | None
    fetched_at: datetime | None
    eps: Decimal | None = None
    eps_growth: Decimal | None = None
    eps_currency: str | None = None
    eps_analysts: int | None = None
    revenue: Decimal | None = None
    revenue_currency: str | None = None
    revenue_analysts: int | None = None


@dataclass(frozen=True)
class DatedEstimate:
    """An estimate whose fiscal year is known."""

    period_end: date
    estimate: Estimate


def upcoming(
    estimates: Sequence[Estimate], last_published: date
) -> tuple[list[DatedEstimate], list[str]]:
    """The estimates of the fiscal years not published yet, furthest first, and why the
    others are left out."""
    kept: list[DatedEstimate] = []
    warnings: list[str] = []
    for estimate in estimates:
        end = estimate.period_end
        if end is None:
            warnings.append(f"Estimates {estimate.period} left out: stored without fiscal year end")
        elif end <= last_published + timedelta(days=SAME_YEAR_DAYS):
            warnings.append(
                f"Estimates {estimate.period} left out: the fiscal year {end} is published"
            )
        else:
            kept.append(DatedEstimate(end, estimate))
    return sorted(kept, key=lambda item: item.period_end, reverse=True), warnings


def estimated_valuation(
    dated: DatedEstimate,
    last: YearInputs,
    market: MarketInputs,
    eps_market: MarketInputs,
) -> Family:
    """The ratios of an estimated fiscal year.

    ``last``: the last fiscal year published; ``market``: the last close, converted to the
    currency of its statements; ``eps_market``: the same close in the currency of the EPS.
    """
    estimate = dated.estimate
    figures = {"eps": estimate.eps, "eps_growth": estimate.eps_growth, "revenue": estimate.revenue}
    expected = YearInputs(
        dated.period_end,
        last.currency,
        {name: Line(value, YAHOO) for name, value in figures.items() if value is not None},
    )

    def measure(unit: str, compute: Callable[[Operands], Decimal | None]) -> Measure:
        operands = Operands(unit)
        return operands.result(compute(operands))

    def eps(o: Operands) -> Decimal | None:
        if eps_market.reason is Reason.SHARE_SPLIT_SUSPECTED:
            o.stop(Reason.SHARE_SPLIT_SUSPECTED)  # estimated on the shares before the split
        if estimate.eps_currency is None:
            o.warn("currency of the estimated EPS unknown")
        elif estimate.eps_currency != last.currency:
            o.warn(f"EPS in {estimate.eps_currency}, the statements in {last.currency}")
        return o.line(expected, "eps")

    def pe(o: Operands) -> Decimal | None:
        earnings = o.line(expected, "eps")
        if estimate.eps_currency is None:
            o.stop(Reason.CURRENCY_UNKNOWN)
            return None
        known = o.market(eps_market)
        return o.divide(known.share_price, earnings) if known is not None else None

    def peg(o: Operands) -> Decimal | None:
        multiple, growth = pe(o), o.line(expected, "eps_growth")
        if growth is None or multiple is None:
            return None
        if growth <= 0 or multiple <= 0:
            o.stop(Reason.NON_POSITIVE_GROWTH)
            return None
        return multiple / (growth * PERCENT)

    def market_cap(o: Operands) -> Decimal | None:
        known = o.market(market)
        return known.market_cap if known is not None else None

    def value(o: Operands) -> Decimal | None:
        known = o.market(market)
        if known is None:
            return None
        o.warn(f"net debt of the fiscal year {last.period_end}, not estimated")
        return enterprise_value(o, last, known)

    def of_revenue(numerator: Callable[[Operands], Decimal | None]) -> Measure:
        def compute(o: Operands) -> Decimal | None:
            revenue = o.line(expected, "revenue")
            if estimate.revenue_currency is None:
                o.stop(Reason.CURRENCY_UNKNOWN)
            elif estimate.revenue_currency != last.currency:
                o.stop(Reason.CURRENCY_MISMATCH)
            return o.divide(numerator(o), revenue)

        return measure(TIMES, compute)

    return {
        "eps": measure(PER_SHARE, eps),
        "market_cap": measure(AMOUNT, market_cap),
        "pe": measure(TIMES, pe),
        "peg": measure(TIMES, peg),
        "ps": of_revenue(market_cap),
        "enterprise_value": measure(AMOUNT, value),
        "ev_sales": of_revenue(value),
    }
