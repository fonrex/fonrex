"""What the ratio and score engines read, and how a figure that cannot be measured is told.

The engines (``ratios/engine.py``, ``scores/``) are pure: they read ``YearInputs`` and
``MarketInputs`` built by the reading port and compute in ``Decimal``. Conventions:

* **One line, one source.** Each line of a fiscal year carries its value, its source
  (``sec``, ``esef`` or ``yahoo``), the concept it was read from and whether it is
  derived (a sum or a difference of published lines, such as the income before tax of a
  filer that does not tag it). A figure built from lines of two statement sources says so
  (``mixed_sources``); one built from a derived line names it (``derived_inputs``).
* **Signs.** The port gives positive amounts for the capex, the dividends paid, the
  repurchases, the interest expense and the depreciation (``abs()``: Yahoo gives some of
  them negative, the SEC and the ESEF positive). The tax keeps its sign: a tax benefit is
  real.
* **Computed, never read from Yahoo's columns:** EBITDA = operating income + depreciation
  and amortization; free cash flow = operating cash flow - capex; cost of revenue = revenue
  - gross profit; working capital = current assets - current liabilities; net debt = total
  debt - cash - short-term investments. A short-term investment line that is not published
  counts as zero, with a warning: a company without any does not tag the line.
* **Balances.** A flow divided by a balance (returns, turnovers, days) takes the mean of
  the opening and closing balances: the first fiscal year has none
  (``no_previous_year``). Liquidity, solvency and valuation take the closing balance.
* **Days.** 365 a year.
* **Quarters.** Not served yet. The convention, when they are: the sum of the last four
  quarters for a flow, the last balance sheet for a balance, the mean of the five last
  quarterly balance sheets for an average.
* **Market figures.** The traded close (not adjusted for dividends) of the last session at
  or before the fiscal year end, in the major unit of its currency, times the exchange rate
  to the currency of the statements, times the diluted weighted average number of shares of
  the year (the basic one when the diluted is not published, said in a warning).
* **No default value.** A figure that cannot be measured is ``None`` with a ``Reason``,
  never ``NaN`` and never zero. The answers turn the ``Decimal`` into ``float``: Pydantic
  writes a ``Decimal`` as a string in JSON.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ratios.reasons import Reason

DAYS_PER_YEAR = Decimal(365)
ZERO = Decimal(0)
ONE = Decimal(1)

# Units of a figure, as written in the answers.
RATIO = "ratio"  # 0.12 for 12 %
TIMES = "times"
DAYS = "days"
AMOUNT = "amount"  # in the currency of the statements
PER_SHARE = "per_share"  # for one share, in the currency of the statements (an estimate: its own)
SCORE = "score"
PROBABILITY = "probability"
FLAG = "flag"  # 1 or 0

# The source of the share price, beside the statement sources.
PRICES = "prices"

# When several reasons stop a figure, the first of this order is given.
_REASON_ORDER = (
    Reason.UNCLASSIFIED_BALANCE_SHEET,
    Reason.FINANCIAL_COMPANY,
    Reason.LINE_NOT_PUBLISHED,
    Reason.CONCEPT_CHANGED,
    Reason.NO_PREVIOUS_YEAR,
    Reason.NO_PRICE,
    Reason.NO_SHARES,
    Reason.NO_FX_RATE,
    Reason.SHARE_SPLIT_SUSPECTED,
    Reason.CURRENCY_UNKNOWN,
    Reason.CURRENCY_MISMATCH,
    Reason.NON_POSITIVE_INCOME_BEFORE_TAX,
    Reason.NON_POSITIVE_AMOUNT,
    Reason.NON_POSITIVE_GROWTH,
    Reason.ZERO_DENOMINATOR,
    Reason.MISSING_COMPONENTS,
)


@dataclass(frozen=True)
class Line:
    """A line of a fiscal year and where it comes from."""

    value: Decimal
    source: str
    concept: str | None = None
    derived: bool = False


@dataclass(frozen=True)
class ConceptChange:
    """A line read from one concept the year before and from another this year."""

    previous: str | None
    current: str | None


@dataclass(frozen=True)
class YearInputs:
    """The lines of one fiscal year, in the currency of its statements."""

    period_end: date
    currency: str
    lines: Mapping[str, Line]
    #: True: current and non-current totals are published; False: a balance sheet
    #: without them (bank, insurer, presentation by liquidity); None: not known.
    classified_balance_sheet: bool | None = None
    #: A bank or an insurer: the distress and manipulation models do not apply.
    financial_company: bool = False
    #: The lines read from another concept than in the fiscal year before.
    concept_changes: Mapping[str, ConceptChange] = field(default_factory=dict)

    def value(self, name: str) -> Decimal | None:
        line = self.lines.get(name)
        return line.value if line is not None else None


@dataclass(frozen=True)
class MarketInputs:
    """The share price and the number of shares of a fiscal year end.

    ``price`` is in the major unit of the currency of the listing; ``fx_rate`` is the
    number of units of the currency of the statements for one unit of that currency
    (1 when they are the same). ``reason`` says why there is no market figure.
    """

    price: Decimal | None
    price_date: date | None
    shares: Decimal | None
    shares_kind: str = "diluted"
    fx_rate: Decimal | None = ONE
    reason: Reason | None = None

    @property
    def blocking_reason(self) -> Reason | None:
        if self.reason is not None:
            return self.reason
        if self.price is None:
            return Reason.NO_PRICE
        if self.shares is None or self.shares <= 0:
            return Reason.NO_SHARES
        if self.fx_rate is None:
            return Reason.NO_FX_RATE
        return None

    @property
    def share_price(self) -> Decimal | None:
        """The price in the currency of the statements."""
        if self.blocking_reason is not None:
            return None
        assert self.price is not None and self.fx_rate is not None
        return self.price * self.fx_rate

    @property
    def market_cap(self) -> Decimal | None:
        price = self.share_price
        if price is None:
            return None
        assert self.shares is not None
        return price * self.shares


@dataclass(frozen=True)
class Measure:
    """A ratio, a score component or a score: its value, or why there is none."""

    value: Decimal | None
    unit: str
    reason: Reason | None = None
    missing: tuple[str, ...] = ()
    sources: frozenset[str] = frozenset()
    derived_inputs: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def mixed_sources(self) -> bool:
        """Lines of two statement sources (the share price is not one)."""
        return len(self.sources - {PRICES}) > 1


class Operands:
    """Collects the lines a formula reads, and what stops it.

    Each accessor returns ``None`` when the figure cannot be read and records why; the
    arithmetic helpers propagate ``None``. ``result`` then gives the value, or ``None``
    with the first reason of ``_REASON_ORDER``.

    ``strict_concepts``: a line read from another concept than the year before stops the
    figure (an index comparing two years, as Beneish's), instead of a warning.
    """

    def __init__(self, unit: str, *, strict_concepts: bool = False) -> None:
        self.unit = unit
        self.strict_concepts = strict_concepts
        self._missing: list[str] = []
        self._sources: set[str] = set()
        self._derived: list[str] = []
        self._warnings: list[str] = []
        self._reasons: set[Reason] = set()

    # ── what stops a figure, what is said about it ─────────────────────────────

    def stop(self, reason: Reason) -> None:
        self._reasons.add(reason)

    def warn(self, text: str) -> None:
        if text not in self._warnings:
            self._warnings.append(text)

    # ── reading lines ─────────────────────────────────────────────────────────

    def line(self, year: YearInputs, name: str) -> Decimal | None:
        """A line of the year; missing lines are named in the answer."""
        line = year.lines.get(name)
        if line is None:
            if name not in self._missing:
                self._missing.append(name)
            return None
        self._sources.add(line.source)
        if line.derived and name not in self._derived:
            self._derived.append(name)
        return line.value

    def zero_if_absent(self, year: YearInputs, name: str) -> Decimal:
        """A line that a company without the item does not tag (short-term investments)."""
        if name not in year.lines:
            self.warn(f"{name} not published: counted as zero")
            return ZERO
        value = self.line(year, name)
        assert value is not None
        return value

    def classified(self, year: YearInputs) -> bool:
        """Stop the figure when the balance sheet has no current / non-current totals."""
        if year.classified_balance_sheet is False:
            self.stop(Reason.UNCLASSIFIED_BALANCE_SHEET)
            return False
        return True

    def compared(self, year: YearInputs, previous: YearInputs | None, name: str) -> None:
        """Say (or, when strict, stop on) a line read from another concept than in N-1."""
        if previous is None:
            return
        change = year.concept_changes.get(name)
        if change is None:
            return
        if self.strict_concepts:
            self.stop(Reason.CONCEPT_CHANGED)
        self.warn(
            f"{name} read from {change.current} in {year.period_end.year} and from "
            f"{change.previous} in {previous.period_end.year}"
        )

    def previous_line(
        self, year: YearInputs, previous: YearInputs | None, name: str
    ) -> Decimal | None:
        """The line of the fiscal year before."""
        if previous is None:
            self.stop(Reason.NO_PREVIOUS_YEAR)
            return None
        self.compared(year, previous, name)
        return self.line(previous, name)

    def average(self, year: YearInputs, previous: YearInputs | None, name: str) -> Decimal | None:
        """The mean of the opening (N-1) and closing (N) balance of a line."""
        closing = self.line(year, name)
        opening = self.previous_line(year, previous, name)
        if closing is None or opening is None:
            return None
        return (opening + closing) / 2

    def market(self, market: MarketInputs | None) -> MarketInputs | None:
        """The market figures of the year end, or ``None`` with the reason."""
        if market is None:
            self.stop(Reason.NO_PRICE)
            return None
        reason = market.blocking_reason
        if reason is not None:
            self.stop(reason)
            return None
        self._sources.add(PRICES)
        if market.shares_kind != "diluted":
            self.warn(f"market value on the {market.shares_kind} number of shares")
        return market

    # ── arithmetic that propagates None ───────────────────────────────────────

    def divide(self, numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
        if numerator is None or denominator is None:
            return None
        if denominator == 0:
            self.stop(Reason.ZERO_DENOMINATOR)
            return None
        return numerator / denominator

    # ── the figure ────────────────────────────────────────────────────────────

    def result(self, value: Decimal | None) -> Measure:
        reasons = set(self._reasons)
        if self._missing:
            reasons.add(Reason.LINE_NOT_PUBLISHED)
        if reasons:
            reason = next(reason for reason in _REASON_ORDER if reason in reasons)
            return Measure(
                None,
                self.unit,
                reason,
                tuple(self._missing),
                frozenset(self._sources),
                tuple(self._derived),
                tuple(self._warnings),
            )
        if value is None:
            raise ValueError("a figure without value must have a reason")
        return Measure(
            value,
            self.unit,
            None,
            (),
            frozenset(self._sources),
            tuple(self._derived),
            tuple(self._warnings),
        )


def add(*values: Decimal | None) -> Decimal | None:
    """The sum, or ``None`` when one term is missing."""
    if any(value is None for value in values):
        return None
    return sum((value for value in values if value is not None), ZERO)


def subtract(first: Decimal | None, second: Decimal | None) -> Decimal | None:
    if first is None or second is None:
        return None
    return first - second


def multiply(first: Decimal | None, second: Decimal | None) -> Decimal | None:
    if first is None or second is None:
        return None
    return first * second
