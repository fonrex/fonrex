"""Each line of a fiscal year with its source: the filings first, then Yahoo.

Fonrex keeps statements in three stores: the SEC facts (``xbrl_facts``) and the ESEF
facts (``esef_facts``), read as ``xbrl_mapping.FiscalYear``, and Yahoo's rows
(``financial_statements``), read as ``fiscal_years.FiscalYear`` (rule 18). The ratios and
scores read one ``StatementYear`` per fiscal year, built here without input or output:

* **The filing first.** A fiscal year a filing gives takes its lines from it (the SEC,
  else the ESEF: never both in one year). Yahoo fills a line the filing does not give
  only for the same fiscal year (a period end within ``MATCH_DAYS`` days: years of 52 or
  53 weeks) and the same currency; a Yahoo row without currency lends nothing. A fiscal
  year no filing gives is read from Yahoo alone.
* **Signs.** ``POSITIVE_LINES`` are given as positive amounts: Yahoo gives the capex, the
  dividends, the repurchases and sometimes the interest negative, the filings positive.
  The tax keeps its sign.
* **Never Yahoo's computed columns.** ``ebitda``, ``ebit``, ``net_debt`` and
  ``free_cashflow`` are not lines: the engines compute them the same way for every source.
* **Derived figures**, flagged ``derived``: the income before tax, when no source
  publishes it (Airbus, TotalEnergies, Pernod Ricard tag none), is the net income plus
  the tax, from lines of one source. It leaves out the minority interests and the discontinued operations: an
  approximation, said on every ratio that reads it.
* **Concepts changed.** A line read from another concept than in the fiscal year before
  (the net PP&E of Airbus with its right-of-use assets) is named, with both concepts.
* **The fiscal year before** is the one ending 350 to 380 days earlier: the stored years
  are not always consecutive, and a year three years back is not "the year before".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol

from financials.xbrl_mapping import FiscalYear as FilingYear
from ratios.inputs import ConceptChange, Line, YearInputs

SEC = "sec"
ESEF = "esef"
YAHOO = "yahoo"

# A Yahoo fiscal year and a filing year are the same within this many days.
MATCH_DAYS = 7
# The fiscal year before ends this many days earlier (the fiscal years of the SEC).
PREVIOUS_YEAR_DAYS = (350, 380)

#: The lines the ratios and scores read.
LINES: tuple[str, ...] = (
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "income_before_tax",
    "tax_provision",
    "interest_expense",
    "sga_expense",
    "rd_expense",
    "eps_basic",
    "eps_diluted",
    "shares_basic",
    "shares_diluted",
    "total_assets",
    "total_liabilities",
    "total_equity",
    "total_debt",
    "cash_and_equivalents",
    "short_term_investments",
    "accounts_receivable",
    "inventory",
    "goodwill",
    "intangible_assets",
    "long_term_debt",
    "retained_earnings",
    "total_current_assets",
    "total_current_liabilities",
    "ppe_net",
    "accounts_payable",
    "operating_cashflow",
    "investing_cashflow",
    "financing_cashflow",
    "capex",
    "dividends_paid",
    "stock_repurchases",
    "depreciation_amortization",
)
#: Payments and expenses given as positive amounts, whatever the sign of the source.
POSITIVE_LINES = frozenset(
    {
        "capex",
        "dividends_paid",
        "stock_repurchases",
        "interest_expense",
        "depreciation_amortization",
    }
)


class YahooYear(Protocol):
    """A fiscal year of ``fiscal_years()``: every column of ``financial_statements``."""

    @property
    def period_end(self) -> date: ...

    @property
    def currency(self) -> str | None: ...

    @property
    def classified_balance_sheet(self) -> bool | None: ...


@dataclass(frozen=True)
class StatementYear:
    """The lines of one fiscal year, each with its source."""

    period_end: date
    currency: str
    #: ``sec``, ``esef`` or ``yahoo``: where most lines come from.
    primary_source: str
    lines: Mapping[str, Line]
    classified_balance_sheet: bool | None = None
    warnings: tuple[str, ...] = ()
    concept_changes: Mapping[str, ConceptChange] = field(default_factory=dict)

    def inputs(self, *, financial_company: bool = False) -> YearInputs:
        """The year as the engines read it."""
        return YearInputs(
            self.period_end,
            self.currency,
            self.lines,
            classified_balance_sheet=self.classified_balance_sheet,
            financial_company=financial_company,
            concept_changes=self.concept_changes,
        )


def _signed(name: str, value: Decimal) -> Decimal:
    return abs(value) if name in POSITIVE_LINES else value


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    return number if number.is_finite() else None


def _filing_lines(year: FilingYear, source: str) -> dict[str, Line]:
    lines = {}
    for name in LINES:
        figure = year.figures.get(name)
        if figure is not None:
            lines[name] = Line(_signed(name, figure.value), source, figure.concept)
    return lines


def _yahoo_lines(year: YahooYear) -> dict[str, Line]:
    lines = {}
    for name in LINES:
        value = _decimal(getattr(year, name, None))
        if value is not None:
            lines[name] = Line(_signed(name, value), YAHOO)
    return lines


def _same_year(first: date, second: date) -> bool:
    return abs((first - second).days) <= MATCH_DAYS


def _derive(lines: dict[str, Line]) -> None:
    """The figures computed from published lines when no source publishes them.

    Only from lines of one source: a derived figure keeps the source of its lines.
    """
    if "income_before_tax" not in lines:
        income, tax = lines.get("net_income"), lines.get("tax_provision")
        if income is not None and tax is not None and income.source == tax.source:
            lines["income_before_tax"] = Line(
                income.value + tax.value,
                income.source,
                "net_income + tax_provision",
                derived=True,
            )


def is_previous_year(year: date, before: date) -> bool:
    """Whether ``before`` ends the fiscal year just before the one ending on ``year``."""
    days = (year - before).days
    return PREVIOUS_YEAR_DAYS[0] <= days <= PREVIOUS_YEAR_DAYS[1]


def _concept_changes(year: dict[str, Line], before: Mapping[str, Line]) -> dict[str, ConceptChange]:
    changes = {}
    for name, line in year.items():
        previous = before.get(name)
        if (
            previous is not None
            and line.concept is not None
            and previous.concept is not None
            and not line.derived
            and not previous.derived
            and line.concept != previous.concept
        ):
            changes[name] = ConceptChange(previous.concept, line.concept)
    return changes


def merge_years(
    filing: Sequence[FilingYear],
    filing_source: str | None,
    yahoo: Iterable[YahooYear],
) -> list[StatementYear]:
    """The fiscal years of an instrument, most recent first, each line with its source.

    ``filing``: the fiscal years of the SEC or of the ESEF (``filing_source``), most
    recent first; ``yahoo``: the fiscal years of ``fiscal_years()``.
    """
    yahoo_years = list(yahoo)
    used: set[int] = set()
    merged: list[tuple[StatementYear, dict[str, Line]]] = []

    for year in filing:
        assert filing_source is not None
        lines = _filing_lines(year, filing_source)
        warnings = list(year.warnings)
        match = next(
            (
                index
                for index, row in enumerate(yahoo_years)
                if index not in used and _same_year(row.period_end, year.period_end)
            ),
            None,
        )
        classified = year.classified_balance_sheet
        if match is not None:
            used.add(match)
            row = yahoo_years[match]
            if row.currency == year.currency:
                for name, line in _yahoo_lines(row).items():
                    lines.setdefault(name, line)
                if classified is None:
                    classified = row.classified_balance_sheet
            else:
                warnings.append(
                    f"Yahoo's statements of this fiscal year are in "
                    f"{row.currency or 'an unknown currency'}, not {year.currency}: "
                    "no line taken from them"
                )
        _derive(lines)
        merged.append(
            (
                StatementYear(
                    year.period_end,
                    year.currency,
                    filing_source,
                    lines,
                    classified,
                    tuple(warnings),
                ),
                lines,
            )
        )

    for index, row in enumerate(yahoo_years):
        if index in used or row.currency is None:
            continue
        lines = _yahoo_lines(row)
        _derive(lines)
        merged.append(
            (
                StatementYear(
                    row.period_end, row.currency, YAHOO, lines, row.classified_balance_sheet
                ),
                lines,
            )
        )

    merged.sort(key=lambda item: item[0].period_end, reverse=True)
    years = []
    for position, (current, lines) in enumerate(merged):
        changes: dict[str, ConceptChange] = {}
        if position + 1 < len(merged):
            before, before_lines = merged[position + 1]
            if is_previous_year(current.period_end, before.period_end):
                changes = _concept_changes(lines, before_lines)
        years.append(
            StatementYear(
                current.period_end,
                current.currency,
                current.primary_source,
                lines,
                current.classified_balance_sheet,
                current.warnings,
                changes,
            )
        )
    return years


def previous_of(years: Sequence[StatementYear], position: int) -> StatementYear | None:
    """The fiscal year just before ``years[position]``, if it is there."""
    if position + 1 >= len(years):
        return None
    before = years[position + 1]
    if before.currency != years[position].currency:
        return None
    return before if is_previous_year(years[position].period_end, before.period_end) else None
