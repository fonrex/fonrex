"""Ohlson O-score and the probability of bankruptcy it stands for.

As in FinanceToolkit 2.3.4 (``ohlson_model.py``), but for the size term:

* SIZE = ln(total assets in US dollars), see below
* TLTA = total liabilities / total assets; WCTA = working capital / total assets;
  CLCA = current liabilities / current assets
* OENEG = 1 when total liabilities exceed total assets
* NITA = net income / total assets; FUTL = operating cash flow / total liabilities
  (Ohlson's funds from operations, as modern reproductions take it)
* INTWO = 1 when the net income is negative in N and N-1
* CHIN = (NI(N) - NI(N-1)) / (|NI(N)| + |NI(N-1)|)

O = -1.32 - 0.407 SIZE + 6.03 TLTA - 1.43 WCTA + 0.0757 CLCA - 1.72 OENEG - 2.37 NITA
- 1.83 FUTL + 0.285 INTWO - 0.521 CHIN; probability = 1 / (1 + e^-O).

**The size term.** Ohlson (1980): "SIZE = log(total assets/GNP price-level index). The
index assumes a base value of 100 for 1968. Total assets are as reported in dollars. The
index year is as of the year prior to the year of the balance sheet date." Fonrex
converts the total assets to US dollars at the rate of the fiscal year end (``ln`` of an
amount depends on its currency: in yen it is about 5 higher than in euros, two points of
O-score; the coefficients were estimated in dollars, so a local price index would put
each company on another scale), and divides them by the US GNP price-level index of the
year before the fiscal year end, rebased on 1968 (``macro/price_levels.py``, FRED). The
probability is then on Ohlson's scale, and the zone tells it from his cut-off: above a
0.038 probability, a likely bankruptcy.

Without the index (not loaded yet), the size is the ``ln`` of the total assets in
dollars, undeflated, as FinanceToolkit takes it for a dollar filer: the scores of two
currencies still compare, but they sit about 2.7 below Ohlson's scale (0.407 x ln 706
for the price level of 2025), so the score is given without zone, and the notes say so.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from ratios.inputs import FLAG, ONE, ZERO, Measure, Operands, YearInputs, add, subtract
from ratios.reasons import Reason
from scores.common import INDEX, Score, combine, flag, not_applicable

MODEL = "ohlson_o_score"
CONSTANT = Decimal("-1.32")
WEIGHTS = {
    "size": Decimal("-0.407"),
    "tlta": Decimal("6.03"),
    "wcta": Decimal("-1.43"),
    "clca": Decimal("0.0757"),
    "oeneg": Decimal("-1.72"),
    "nita": Decimal("-2.37"),
    "futl": Decimal("-1.83"),
    "intwo": Decimal("0.285"),
    "chin": Decimal("-0.521"),
}
CUT_OFF = Decimal("0.038")  # Ohlson's probability cut-off
UNDEFLATED_BASIS = (
    "size: ln of total assets in US dollars at the fiscal year end rate, no price-level "
    "deflator; Ohlson's 0.038 cut-off does not apply on this scale"
)


def deflated_basis(index_year: int) -> str:
    return (
        "size: ln of total assets in US dollars at the fiscal year end rate over the US GNP "
        f"price-level index of {index_year} (1968 = 100), as Ohlson (1980); "
        f"above a {CUT_OFF} probability, a likely bankruptcy"
    )


def _size(
    year: YearInputs, usd_per_unit: Decimal | None, price_level: Decimal | None = None
) -> Measure:
    o = Operands(INDEX)
    assets = o.line(year, "total_assets")
    if usd_per_unit is None:
        o.stop(Reason.NO_FX_RATE)
        return o.result(None)
    if assets is None:
        return o.result(None)
    in_dollars = assets * usd_per_unit
    if price_level is not None:
        in_dollars = in_dollars / price_level
    if in_dollars <= 0:
        o.stop(Reason.NON_POSITIVE_AMOUNT)
        return o.result(None)
    return o.result(in_dollars.ln())


def _quotient(year: YearInputs, numerator: str, denominator: str) -> Measure:
    o = Operands(INDEX)
    return o.result(o.divide(o.line(year, numerator), o.line(year, denominator)))


def components(
    year: YearInputs,
    previous: YearInputs | None,
    usd_per_unit: Decimal | None,
    price_level: Decimal | None = None,
) -> dict[str, Measure]:
    """The nine terms of the O-score of the fiscal year."""
    wcta = Operands(INDEX)
    working_capital = subtract(
        wcta.line(year, "total_current_assets"), wcta.line(year, "total_current_liabilities")
    )

    oeneg = Operands(FLAG)
    liabilities, assets = oeneg.line(year, "total_liabilities"), oeneg.line(year, "total_assets")

    intwo = Operands(FLAG)
    income = intwo.line(year, "net_income")
    income_before = intwo.previous_line(year, previous, "net_income")
    both_losses = (
        income < 0 and income_before < 0
        if income is not None and income_before is not None
        else None
    )

    chin = Operands(INDEX)
    now = chin.line(year, "net_income")
    before = chin.previous_line(year, previous, "net_income")
    change = chin.divide(
        subtract(now, before),
        add(abs(now), abs(before)) if now is not None and before is not None else None,
    )

    return {
        "size": _size(year, usd_per_unit, price_level),
        "tlta": _quotient(year, "total_liabilities", "total_assets"),
        "wcta": wcta.result(wcta.divide(working_capital, wcta.line(year, "total_assets"))),
        "clca": _quotient(year, "total_current_liabilities", "total_current_assets"),
        "oeneg": flag(
            oeneg, liabilities > assets if liabilities is not None and assets is not None else None
        ),
        "nita": _quotient(year, "net_income", "total_assets"),
        "futl": _quotient(year, "operating_cashflow", "total_liabilities"),
        "intwo": flag(intwo, both_losses),
        "chin": chin.result(change),
    }


def ohlson(
    year: YearInputs,
    previous: YearInputs | None,
    usd_per_unit: Decimal | None,
    price_level: Decimal | None = None,
    price_level_year: int | None = None,
    price_level_note: str | None = None,
) -> Score:
    """The O-score of the fiscal year and its probability of bankruptcy.

    ``usd_per_unit``: US dollars for one unit of the currency of the statements (1 for a
    dollar filer), ``None`` when no rate is known. ``price_level``: the US GNP
    price-level index of ``price_level_year`` (the year before the fiscal year end,
    1968 = 100), ``None`` when it is not stored; ``price_level_note`` says why, or that
    the index is the one of an earlier year.
    """
    refused = not_applicable(MODEL, year)
    if refused is not None:
        return refused

    def weighted(values: Mapping[str, Decimal]) -> Decimal:
        return CONSTANT + sum((WEIGHTS[key] * values[key] for key in WEIGHTS), ZERO)

    deflated = price_level is not None and price_level_year is not None
    basis = deflated_basis(price_level_year) if deflated and price_level_year else UNDEFLATED_BASIS
    notes: tuple[str, ...] = (basis,) + ((price_level_note,) if price_level_note else ())
    score, value = combine(
        MODEL,
        components(year, previous, usd_per_unit, price_level if deflated else None),
        weighted,
        notes=notes,
    )
    if value is None:
        return score
    probability = ONE / (ONE + (-value).exp())
    zone = None
    if deflated:
        zone = "likely_bankrupt" if probability > CUT_OFF else "unlikely_bankrupt"
    return Score(
        MODEL, value, None, score.components, zone=zone, probability=probability, notes=notes
    )
