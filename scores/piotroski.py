"""Piotroski F-score: nine criteria worth 1 or 0, on three fiscal years.

Piotroski (2000), "Value Investing: The Use of Historical Financial Statement Information
to Separate Winners from Losers":

* ROA = net income / total assets at the *beginning* of the year (the end of N-1);
  the ROA of N-1 needs the total assets of N-2, so a score of N reads N, N-1 and N-2.
  **A departure from the paper:** Piotroski takes the net income before extraordinary
  items, in ROA and in the accruals; Fonrex takes the net income.
* ``roa_positive``: ROA > 0. ``operating_cash_flow_positive``: operating cash flow > 0.
* ``roa_improved``: ROA(N) > ROA(N-1).
* ``accruals``: operating cash flow / total assets at the beginning > ROA.
* ``leverage_decreased``: long-term debt / mean total assets lower than in N-1.
* ``current_ratio_improved``: current assets / current liabilities higher than in N-1.
* ``gross_margin_improved``: gross profit / revenue higher than in N-1.
* ``asset_turnover_improved``: revenue / total assets at the beginning higher than in N-1.
* ``no_share_issuance``: **a departure from the paper.** Piotroski scores 1 when the firm
  did not issue common equity in the year; no published line tells an equity offering
  from the shares of employee plans, so Fonrex scores 1 when the basic weighted average
  number of shares is not higher than in N-1 (a small dilution from share plans scores
  0).

Score = the sum of the nine criteria (0 to 9).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from ratios.inputs import FLAG, Measure, Operands, YearInputs
from ratios.reasons import Reason
from scores.common import Score, combine, flag, greater

MODEL = "piotroski_f_score"


def _on_opening_assets(
    operands: Operands, year: YearInputs | None, before: YearInputs | None, line: str
) -> Decimal | None:
    """A flow of ``year`` divided by the total assets at its beginning (end of ``before``)."""
    if year is None:
        operands.stop(Reason.NO_PREVIOUS_YEAR)
        return None
    flow = operands.line(year, line)
    opening = operands.previous_line(year, before, "total_assets")
    return operands.divide(flow, opening)


def _mean_assets(
    operands: Operands, year: YearInputs | None, before: YearInputs | None
) -> Decimal | None:
    if year is None:
        operands.stop(Reason.NO_PREVIOUS_YEAR)
        return None
    return operands.average(year, before, "total_assets")


def _quotient(
    operands: Operands, year: YearInputs | None, numerator: str, denominator: str
) -> Decimal | None:
    if year is None:
        operands.stop(Reason.NO_PREVIOUS_YEAR)
        return None
    return operands.divide(operands.line(year, numerator), operands.line(year, denominator))


def criteria(
    year: YearInputs, previous: YearInputs | None, before_previous: YearInputs | None
) -> dict[str, Measure]:
    """The nine criteria of the fiscal year ``year``."""

    def roa_positive() -> Measure:
        o = Operands(FLAG)
        roa = _on_opening_assets(o, year, previous, "net_income")
        return flag(o, roa > 0 if roa is not None else None)

    def operating_cash_flow_positive() -> Measure:
        o = Operands(FLAG)
        cash = o.line(year, "operating_cashflow")
        return flag(o, cash > 0 if cash is not None else None)

    def roa_improved() -> Measure:
        o = Operands(FLAG)
        current = _on_opening_assets(o, year, previous, "net_income")
        before = _on_opening_assets(o, previous, before_previous, "net_income")
        return flag(o, greater(current, before))

    def accruals() -> Measure:
        o = Operands(FLAG)
        cash = _on_opening_assets(o, year, previous, "operating_cashflow")
        roa = _on_opening_assets(o, year, previous, "net_income")
        return flag(o, greater(cash, roa))

    def leverage_decreased() -> Measure:
        o = Operands(FLAG)
        current = o.divide(o.line(year, "long_term_debt"), _mean_assets(o, year, previous))
        if previous is not None:
            o.compared(year, previous, "long_term_debt")
        before = o.divide(
            o.line(previous, "long_term_debt") if previous is not None else None,
            _mean_assets(o, previous, before_previous),
        )
        return flag(o, greater(before, current))

    def current_ratio_improved() -> Measure:
        o = Operands(FLAG)
        o.classified(year)
        current = _quotient(o, year, "total_current_assets", "total_current_liabilities")
        before = _quotient(o, previous, "total_current_assets", "total_current_liabilities")
        return flag(o, greater(current, before))

    def no_share_issuance() -> Measure:
        o = Operands(FLAG)
        current = o.line(year, "shares_basic")
        before = o.previous_line(year, previous, "shares_basic")
        if current is None or before is None:
            return flag(o, None)
        return flag(o, current <= before)

    def gross_margin_improved() -> Measure:
        o = Operands(FLAG)
        current = _quotient(o, year, "gross_profit", "revenue")
        before = _quotient(o, previous, "gross_profit", "revenue")
        return flag(o, greater(current, before))

    def asset_turnover_improved() -> Measure:
        o = Operands(FLAG)
        current = _on_opening_assets(o, year, previous, "revenue")
        before = _on_opening_assets(o, previous, before_previous, "revenue")
        return flag(o, greater(current, before))

    return {
        "roa_positive": roa_positive(),
        "operating_cash_flow_positive": operating_cash_flow_positive(),
        "roa_improved": roa_improved(),
        "accruals": accruals(),
        "leverage_decreased": leverage_decreased(),
        "current_ratio_improved": current_ratio_improved(),
        "no_share_issuance": no_share_issuance(),
        "gross_margin_improved": gross_margin_improved(),
        "asset_turnover_improved": asset_turnover_improved(),
    }


def piotroski(
    year: YearInputs, previous: YearInputs | None, before_previous: YearInputs | None
) -> Score:
    """The F-score of ``year``: the sum of its nine criteria, when all are measured."""
    if year.financial_company:
        return Score(MODEL, None, Reason.FINANCIAL_COMPANY)

    def total(values: Mapping[str, Decimal]) -> Decimal:
        return sum(values.values(), Decimal(0))

    score, _value = combine(
        MODEL,
        criteria(year, previous, before_previous),
        total,
        notes=("0 to 9: 8 or 9 high, 0 or 1 low (Piotroski 2000)",),
    )
    return score
