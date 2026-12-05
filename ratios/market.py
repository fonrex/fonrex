"""The share price, exchange rate and number of shares of a fiscal year end, without I/O.

* **Price**: the traded close (not adjusted for dividends) of the last session at or
  before the fiscal year end, at most ``PRICE_DAYS`` days before; in the major unit of
  the currency of the listing (``unit_factor``: 0.01 for a price in pence).
* **Exchange rate**: units of the currency of the statements for one unit of the
  currency of the listing, of the day of the price or of the last day before it within
  ``FX_DAYS`` days. ``fx`` is ``None`` when the two currencies are the same.
* **Shares**: the diluted weighted average number of shares of the fiscal year, else the
  basic one (said by ``shares_kind``).
* **Share splits.** The stored closes are adjusted for the splits that came after them,
  the number of shares of an old filing is not: the market value of a year before a split
  would be wrong by its ratio. A number of shares that jumps by ``SPLIT_RATIO`` or more
  between two consecutive fiscal years (up or down) is taken for a split: the years before
  it get no market figure (``share_split_suspected``). A large issue of shares (a merger)
  reads the same way: the figure is left out rather than risked.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal

from ratios.inputs import ONE, MarketInputs
from ratios.reasons import Reason

PRICE_DAYS = 7
FX_DAYS = 7
SPLIT_RATIO = Decimal("1.8")


def last_on_or_before(values: Mapping[date, Decimal], day: date, days: int) -> date | None:
    """The last date of ``values`` at or before ``day``, at most ``days`` days before."""
    first = day - timedelta(days=days)
    candidates = [moment for moment in values if first <= moment <= day]
    return max(candidates) if candidates else None


def split_suspected_years(shares: Mapping[date, Decimal]) -> set[date]:
    """The fiscal year ends before a jump of the number of shares that looks like a split.

    ``shares``: the number of shares of each fiscal year end.
    """
    ends = sorted(end for end, count in shares.items() if count > 0)
    suspected: set[date] = set()
    for earlier, later in zip(ends, ends[1:], strict=False):
        ratio = shares[later] / shares[earlier]
        if ratio >= SPLIT_RATIO or ratio <= ONE / SPLIT_RATIO:
            suspected.update(end for end in ends if end <= earlier)
    return suspected


def market_inputs(
    closes: Mapping[date, Decimal],
    period_end: date,
    *,
    unit_factor: Decimal = ONE,
    fx: Mapping[date, Decimal] | None = None,
    shares_diluted: Decimal | None = None,
    shares_basic: Decimal | None = None,
    split_suspected: bool = False,
) -> MarketInputs:
    """The market figures of the fiscal year ending on ``period_end``."""
    shares, kind = (
        (shares_diluted, "diluted") if shares_diluted is not None else (shares_basic, "basic")
    )
    price_day = last_on_or_before(closes, period_end, PRICE_DAYS)
    if price_day is None:
        return MarketInputs(None, None, shares, kind, reason=Reason.NO_PRICE)
    price = closes[price_day] * unit_factor
    if split_suspected:
        return MarketInputs(price, price_day, shares, kind, reason=Reason.SHARE_SPLIT_SUSPECTED)
    rate: Decimal | None = ONE
    if fx is not None:
        rate_day = last_on_or_before(fx, price_day, FX_DAYS)
        rate = fx[rate_day] if rate_day is not None else None
    return MarketInputs(price, price_day, shares, kind, fx_rate=rate)
