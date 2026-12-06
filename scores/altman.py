"""Altman Z-scores: the Z'' of non-manufacturers and the original Z, both given.

Telling a manufacturer from another company needs its industry code, which Fonrex does
not keep; neither score is chosen for the reader. With X1 = working capital, X2 =
retained earnings, X3 = EBIT (the operating income, as everywhere in Fonrex) and X5 =
revenue, each over total assets, at the closing balance sheet:

* ``z_double_prime`` (Altman, Hartzell and Peck 1995): Z'' = 6.56 X1 + 3.26 X2 + 6.72 X3
  + 1.05 X4, X4 = book equity / total liabilities. No price, no sales term: it applies to
  manufacturers and non-manufacturers. Distress below 1.10, safe from 2.60.
* ``z_original`` (Altman 1968): Z = 1.2 X1 + 1.4 X2 + 3.3 X3 + 0.6 X4 + 1.0 X5, X4 =
  market value of equity / total liabilities. Estimated on US public manufacturers.
  Distress below 1.81, safe from 2.99.

The coefficients take ratios as decimals (0.12), as Altman's later papers write them: the
1968 paper prints 0.012 ... 0.999 for ratios in percent. Neither model applies to a bank, an insurer
or a balance sheet without current and non-current totals.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from ratios.inputs import MarketInputs, Measure, Operands, YearInputs, subtract
from scores.common import INDEX, Score, combine, not_applicable, zone

Z_DOUBLE_PRIME = "z_double_prime"
Z_ORIGINAL = "z_original"

COEFFICIENTS = {
    Z_DOUBLE_PRIME: (Decimal("6.56"), Decimal("3.26"), Decimal("6.72"), Decimal("1.05")),
    Z_ORIGINAL: (
        Decimal("1.2"),
        Decimal("1.4"),
        Decimal("3.3"),
        Decimal("0.6"),
        Decimal("1.0"),
    ),
}
CUT_OFFS = {
    Z_DOUBLE_PRIME: (Decimal("1.10"), Decimal("2.60")),
    Z_ORIGINAL: (Decimal("1.81"), Decimal("2.99")),
}
ZONES = ("distress", "grey", "safe")


def _over_assets(year: YearInputs, numerator: str | None = None) -> Measure:
    o = Operands(INDEX)
    if numerator is None:  # working capital
        o.classified(year)
        value = subtract(
            o.line(year, "total_current_assets"), o.line(year, "total_current_liabilities")
        )
    else:
        value = o.line(year, numerator)
    return o.result(o.divide(value, o.line(year, "total_assets")))


def _equity_over_liabilities(year: YearInputs) -> Measure:
    o = Operands(INDEX)
    return o.result(o.divide(o.line(year, "total_equity"), o.line(year, "total_liabilities")))


def _market_over_liabilities(year: YearInputs, market: MarketInputs | None) -> Measure:
    o = Operands(INDEX)
    known = o.market(market)
    capital = known.market_cap if known is not None else None
    return o.result(o.divide(capital, o.line(year, "total_liabilities")))


def _score(model: str, components: dict[str, Measure]) -> Score:
    coefficients = COEFFICIENTS[model]
    keys = list(components)

    def weighted(values: Mapping[str, Decimal]) -> Decimal:
        return sum(
            (
                coefficient * values[key]
                for coefficient, key in zip(coefficients, keys, strict=True)
            ),
            Decimal(0),
        )

    notes = (
        f"distress below {CUT_OFFS[model][0]}, safe from {CUT_OFFS[model][1]}",
        "calibrated on US public manufacturers"
        if model == Z_ORIGINAL
        else "for manufacturers and non-manufacturers, without price",
    )
    score, value = combine(model, components, weighted, notes=notes)
    if value is None:
        return score
    return Score(
        model, value, None, components, zone=zone(value, CUT_OFFS[model], ZONES), notes=notes
    )


def altman(year: YearInputs, market: MarketInputs | None) -> dict[str, Score]:
    """Both Z-scores of the fiscal year (``market``: its share price, for the original Z)."""
    scores: dict[str, Score] = {}
    for model in (Z_DOUBLE_PRIME, Z_ORIGINAL):
        refused = not_applicable(model, year)
        if refused is not None:
            scores[model] = refused
            continue
        x1 = _over_assets(year)
        x2 = _over_assets(year, "retained_earnings")
        x3 = _over_assets(year, "operating_income")
        if model == Z_DOUBLE_PRIME:
            components = {
                "working_capital_to_assets": x1,
                "retained_earnings_to_assets": x2,
                "ebit_to_assets": x3,
                "book_equity_to_liabilities": _equity_over_liabilities(year),
            }
        else:
            components = {
                "working_capital_to_assets": x1,
                "retained_earnings_to_assets": x2,
                "ebit_to_assets": x3,
                "market_equity_to_liabilities": _market_over_liabilities(year, market),
                "sales_to_assets": _over_assets(year, "revenue"),
            }
        scores[model] = _score(model, components)
    return scores
