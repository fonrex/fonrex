"""Beneish M-score: eight indices comparing a fiscal year with the year before.

Beneish (1999), "The Detection of Earnings Manipulation", the eight-variable model:

* DSRI = (receivables / revenue)(N) / (receivables / revenue)(N-1)
* GMI = gross margin(N-1) / gross margin(N)
* AQI = [1 - (current assets + net PP&E) / total assets](N) / [the same](N-1)
* SGI = revenue(N) / revenue(N-1)
* DEPI = [D&A / (D&A + net PP&E)](N-1) / [the same](N)
* SGAI = (SG&A / revenue)(N) / (SG&A / revenue)(N-1)
* LVGI = [(current liabilities + long-term debt) / total assets](N) / [the same](N-1)
* TATA = (net income - operating cash flow) / total assets (N)

M = -4.84 + 0.92 DSRI + 0.528 GMI + 0.404 AQI + 0.892 SGI + 0.115 DEPI - 0.172 SGAI
+ 4.679 TATA - 0.327 LVGI; above -1.78, the company is a likely manipulator.

Two departures from the paper, for want of its lines: DEPI reads the depreciation and
amortization (Beneish: the depreciation alone, which Fonrex does not keep apart), and
TATA the total accruals from the cash flow statement, net income less operating cash flow
(Beneish: the change of working capital accounts less the depreciation), close to
Beneish, Lee and Nichols (2013), who take the income from continuing operations.

An index of two years whose line is read from another concept in N than in N-1 (the net
PP&E of Airbus with its right-of-use assets from 2024) is ``None`` with
``concept_changed``: the change of scope would read as a change of the business. The
model does not apply to a bank, an insurer or an unclassified balance sheet.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal

from ratios.inputs import ONE, Measure, Operands, YearInputs, add, subtract
from ratios.reasons import Reason
from scores.common import INDEX, Score, combine, not_applicable

MODEL = "beneish_m_score"
CONSTANT = Decimal("-4.84")
WEIGHTS = {
    "dsri": Decimal("0.92"),
    "gmi": Decimal("0.528"),
    "aqi": Decimal("0.404"),
    "sgi": Decimal("0.892"),
    "depi": Decimal("0.115"),
    "sgai": Decimal("-0.172"),
    "tata": Decimal("4.679"),
    "lvgi": Decimal("-0.327"),
}
CUT_OFF = Decimal("-1.78")

Part = Callable[[Operands, YearInputs], Decimal | None]


def _index(
    year: YearInputs,
    previous: YearInputs | None,
    part: Part,
    lines: tuple[str, ...],
    *,
    inverted: bool,
) -> Measure:
    """``part(N) / part(N-1)``, or ``part(N-1) / part(N)`` when ``inverted``.

    ``lines`` are the lines ``part`` reads: one read from another concept than in N-1
    stops the index.
    """
    o = Operands(INDEX, strict_concepts=True)
    current = part(o, year)
    before = None
    if previous is None:
        o.stop(Reason.NO_PREVIOUS_YEAR)
    else:
        for name in lines:
            o.compared(year, previous, name)
        before = part(o, previous)
    if inverted:
        return o.result(o.divide(before, current))
    return o.result(o.divide(current, before))


def _over(numerator: str, denominator: str) -> Part:
    def part(o: Operands, year: YearInputs) -> Decimal | None:
        return o.divide(o.line(year, numerator), o.line(year, denominator))

    return part


def _gross_margin(o: Operands, year: YearInputs) -> Decimal | None:
    return o.divide(o.line(year, "gross_profit"), o.line(year, "revenue"))


def _asset_quality(o: Operands, year: YearInputs) -> Decimal | None:
    hard = add(o.line(year, "total_current_assets"), o.line(year, "ppe_net"))
    share = o.divide(hard, o.line(year, "total_assets"))
    return ONE - share if share is not None else None


def _depreciation_rate(o: Operands, year: YearInputs) -> Decimal | None:
    depreciation = o.line(year, "depreciation_amortization")
    return o.divide(depreciation, add(depreciation, o.line(year, "ppe_net")))


def _leverage(o: Operands, year: YearInputs) -> Decimal | None:
    debt = add(o.line(year, "total_current_liabilities"), o.line(year, "long_term_debt"))
    return o.divide(debt, o.line(year, "total_assets"))


def _revenue(o: Operands, year: YearInputs) -> Decimal | None:
    return o.line(year, "revenue")


def indices(year: YearInputs, previous: YearInputs | None) -> dict[str, Measure]:
    """The eight indices of the fiscal year."""
    tata = Operands(INDEX)
    accruals = subtract(tata.line(year, "net_income"), tata.line(year, "operating_cashflow"))
    return {
        "dsri": _index(
            year,
            previous,
            _over("accounts_receivable", "revenue"),
            ("accounts_receivable", "revenue"),
            inverted=False,
        ),
        "gmi": _index(year, previous, _gross_margin, ("gross_profit", "revenue"), inverted=True),
        "aqi": _index(
            year,
            previous,
            _asset_quality,
            ("total_current_assets", "ppe_net", "total_assets"),
            inverted=False,
        ),
        "sgi": _index(year, previous, _revenue, ("revenue",), inverted=False),
        "depi": _index(
            year,
            previous,
            _depreciation_rate,
            ("depreciation_amortization", "ppe_net"),
            inverted=True,
        ),
        "sgai": _index(
            year,
            previous,
            _over("sga_expense", "revenue"),
            ("sga_expense", "revenue"),
            inverted=False,
        ),
        "tata": tata.result(tata.divide(accruals, tata.line(year, "total_assets"))),
        "lvgi": _index(
            year,
            previous,
            _leverage,
            ("total_current_liabilities", "long_term_debt", "total_assets"),
            inverted=False,
        ),
    }


def beneish(year: YearInputs, previous: YearInputs | None) -> Score:
    """The M-score of the fiscal year, when its eight indices are measured."""
    refused = not_applicable(MODEL, year)
    if refused is not None:
        return refused

    def weighted(values: Mapping[str, Decimal]) -> Decimal:
        return CONSTANT + sum((WEIGHTS[key] * values[key] for key in WEIGHTS), Decimal(0))

    notes = (f"above {CUT_OFF}: likely manipulator (Beneish 1999, eight variables)",)
    score, value = combine(MODEL, indices(year, previous), weighted, notes=notes)
    if value is None:
        return score
    name = "likely_manipulator" if value > CUT_OFF else "unlikely_manipulator"
    return Score(MODEL, value, None, score.components, zone=name, notes=notes)
