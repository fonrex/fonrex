"""Reads the checked figures of a provider answer, and says which ones are comparable.

The checks name a figure as ``FIELD_RANGES`` does (``pe_ratio``). A scraped provider
returns it under that name; Yahoo returns the keys of ``yfinance`` (``trailingPE``),
which ``fmt=raw`` keeps. Read under the name of the checks only, Yahoo's figures were
never checked: ``PROVIDER_FIELD_KEYS`` gives the keys they are found under.

Two figures of the same name are not always the same quantity: an estimate for the
current fiscal year is not a trailing figure, an amount in pence is not an amount in
pounds. ``quantity_of`` tells them apart, so that a consensus never mixes them.
"""

from __future__ import annotations

from decimal import Decimal
from typing import SupportsFloat

from monitoring.units import to_ratio

YAHOO = "YahooFinance"

# Checked field -> keys of the provider holding it, the first known one being read. All
# of them are cleared when the figure is rejected: ``eps`` is a copy of ``trailingEps``
# made by ``YFinanceProvider``. Every Yahoo figure that the rendered document serves and
# that has a range must be here (tests/test_yahoo_validation.py).
PROVIDER_FIELD_KEYS: dict[str, dict[str, tuple[str, ...]]] = {
    YAHOO: {
        "pe_ratio": ("trailingPE",),
        "pe_forward": ("forwardPE",),
        "pb_ratio": ("priceToBook",),
        "ps_ratio": ("priceToSalesTrailing12Months",),
        "peg_ratio": ("pegRatio",),
        "ev_ebitda": ("enterpriseToEbitda",),
        "price": ("currentPrice", "regularMarketPrice"),
        "target_price": ("targetMeanPrice",),
        "dividend_yield": ("dividendYield",),
        "dividend_rate": ("dividendRate",),
        "roe": ("returnOnEquity",),
        "roa": ("returnOnAssets",),
        # The net margin, under the name the scraped providers give it
        "profit_margin": ("profitMargins",),
        "operating_margin": ("operatingMargins",),
        "gross_margin": ("grossMargins",),
        "quarterly_revenue_growth_yoy": ("revenueGrowth",),
        "quarterly_earnings_growth_yoy": ("earningsGrowth",),
        "eps": ("trailingEps", "eps", "epsTrailingTwelveMonths"),
        "eps_forward": ("forwardEps", "epsForward"),
        "beta": ("beta",),
        "short_percent_float": ("shortPercentOfFloat",),
        "payout_ratio": ("payoutRatio", "payout_ratio"),
        "week_52_high": ("fiftyTwoWeekHigh",),
        "week_52_low": ("fiftyTwoWeekLow",),
    },
}

# Key of Yahoo -> checked field
YAHOO_CHECKED_FIELDS: dict[str, str] = {
    key: field for field, keys in PROVIDER_FIELD_KEYS[YAHOO].items() for key in keys
}

# Figures that are not the trailing ones their name suggests: compared only with the
# figures of the same nature.
_ESTIMATE = "estimate of the current fiscal year"
_QUARTER = "last quarter"
OTHER_QUANTITIES: dict[str, dict[str, str]] = {
    "Boursorama": dict.fromkeys(("pe_ratio", "eps", "dividend_yield"), _ESTIMATE),
    "ZoneBourse": dict.fromkeys(
        ("pe_ratio", "eps", "dividend_yield", "operating_margin", "profit_margin"), _ESTIMATE
    ),
    "GoogleFinance": dict.fromkeys(("operating_margin", "profit_margin"), _QUARTER),
}

_PER_SHARE_FIELDS = frozenset({"eps", "eps_trailing", "eps_forward", "dividend_rate"})
# Amounts: the same figure only in the same currency
AMOUNT_FIELDS = _PER_SHARE_FIELDS | {"price", "target_price", "week_52_high", "week_52_low"}

# Yahoo quotes London in pence but gives the earnings and the dividend per share in
# pounds (ULVR.L on 2026-12-27: 5111 GBp, EPS 3.69, P/E 13.85).
_MAJOR_UNITS = {"GBX": "GBP", "ZAC": "ZAR", "ILA": "ILS"}


class CheckedAnswer(dict[str, object]):
    """The answer of a provider, with the figures the consensus removed from it.

    ``outliers`` (checked field -> ratio) is no key of the answer: ``fmt=raw`` does not
    show it. A stored figure is compared with these values too: when two sources disagree
    both are cleared, and nothing would be left to judge the stored one by.
    """

    def __init__(self, answer: dict[str, object], outliers: dict[str, Decimal]) -> None:
        super().__init__(answer)
        self.outliers = outliers


def _value(obj: object, key: str) -> object:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def to_number(value: object) -> Decimal | None:
    """A value as a ``Decimal``; ``None`` when it is not a number (text, boolean, NaN)."""
    if isinstance(value, bool) or not isinstance(value, (str, SupportsFloat)):
        return None
    try:
        number = Decimal(str(float(value)))
    except (ValueError, TypeError):
        return None
    return None if number.is_nan() else number


def field_keys(provider: str, field: str) -> tuple[str, ...]:
    """The keys under which a provider returns a checked field."""
    keys = PROVIDER_FIELD_KEYS.get(provider)
    return (field,) if keys is None else keys.get(field, ())


def read_figure(provider: str, obj: object, field: str) -> Decimal | None:
    """A checked field of a provider answer, in the unit of the ranges (ratio)."""
    for key in field_keys(provider, field):
        number = to_number(_value(obj, key))
        if number is not None:
            return to_ratio(provider, field, number)
    return None


def clear_figure(provider: str, obj: object, field: str) -> None:
    """Set a rejected field to ``None`` under every key of the answer that holds it."""
    for key in field_keys(provider, field):
        if isinstance(obj, dict):
            if key in obj:
                obj[key] = None
        elif hasattr(obj, key):
            setattr(obj, key, None)


def _currency(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    code = value.strip()
    return "GBX" if code == "GBp" else code.upper()


def quantity_of(provider: str, obj: object, field: str) -> tuple[str, str | None] | None:
    """What a figure measures: its nature and, for an amount, its currency.

    Two figures of a field are compared only when both are equal. ``None`` for an amount
    whose currency is not given: it is compared with nothing, since two such amounts may
    be in pence and in pounds.
    """
    nature = OTHER_QUANTITIES.get(provider, {}).get(field, "trailing")
    if field not in AMOUNT_FIELDS:
        return nature, None
    currency = _currency(_value(obj, "currency"))
    if currency is None:
        return None
    if provider == YAHOO and field in _PER_SHARE_FIELDS:
        currency = _MAJOR_UNITS.get(currency, currency)
    return nature, currency
