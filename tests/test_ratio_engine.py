"""The ratios of a fiscal year, on figures written by hand so that each result can be read."""

from datetime import date
from decimal import Decimal

import pytest

from ratios.engine import (
    EFFICIENCY,
    LIQUIDITY,
    PROFITABILITY,
    efficiency,
    liquidity,
    measure_ratios,
    profitability,
    solvency,
    valuation,
)
from ratios.inputs import DAYS, PRICES, ConceptChange, Line, MarketInputs, YearInputs
from ratios.reasons import Reason

N = date(2025, 12, 31)
N1 = date(2024, 12, 31)

INDUSTRIAL = {
    "revenue": 1000,
    "gross_profit": 400,
    "operating_income": 150,
    "depreciation_amortization": 50,
    "net_income": 100,
    "tax_provision": 25,
    "income_before_tax": 125,
    "interest_expense": 10,
    "total_assets": 2000,
    "total_equity": 800,
    "total_debt": 500,
    "cash_and_equivalents": 100,
    "short_term_investments": 50,
    "accounts_receivable": 150,
    "inventory": 120,
    "accounts_payable": 90,
    "total_current_assets": 600,
    "total_current_liabilities": 400,
    "ppe_net": 700,
    "operating_cashflow": 180,
    "capex": 60,
    "dividends_paid": 30,
    "eps_diluted": 2,
    "dividend_per_share": "0.8",
}
INDUSTRIAL_BEFORE = {
    "eps_diluted": "1.6",
    "total_assets": 1800,
    "total_equity": 700,
    "total_debt": 400,
    "accounts_receivable": 130,
    "inventory": 100,
    "accounts_payable": 70,
    "ppe_net": 650,
}


def year(end=N, source="sec", classified=True, changes=None, **lines) -> YearInputs:
    return YearInputs(
        end,
        "EUR",
        {
            name: value if isinstance(value, Line) else Line(Decimal(str(value)), source)
            for name, value in lines.items()
        },
        classified_balance_sheet=classified,
        concept_changes=changes or {},
    )


def values(family: dict) -> dict:
    return {key: measure.value for key, measure in family.items()}


CURRENT = year(**INDUSTRIAL)
PREVIOUS = year(N1, **INDUSTRIAL_BEFORE)
MARKET = MarketInputs(Decimal(20), N, Decimal(50))


def test_profitability():
    assert values(profitability(CURRENT, PREVIOUS)) == {
        "gross_margin": Decimal("0.4"),
        "operating_margin": Decimal("0.15"),
        "ebitda_margin": Decimal("0.2"),
        "net_margin": Decimal("0.1"),
        "roa": Decimal(100) / Decimal(1900),
        "roe": Decimal(100) / Decimal(750),
        # 150 x (1 - 0.2) / (750 + 450)
        "roic": Decimal("0.1"),
        "effective_tax_rate": Decimal("0.2"),
    }


def test_liquidity():
    assert values(liquidity(CURRENT)) == {
        "current_ratio": Decimal("1.5"),
        "quick_ratio": Decimal("0.75"),
        "cash_ratio": Decimal("0.375"),
        "operating_cash_flow_ratio": Decimal("0.45"),
    }


def test_efficiency():
    measured = efficiency(CURRENT, PREVIOUS)
    assert values(measured) == {
        "asset_turnover": Decimal(1000) / Decimal(1900),
        "fixed_asset_turnover": Decimal(1000) / Decimal(675),
        "dso": Decimal(140) / Decimal(1000) * 365,
        "dio": Decimal(110) / Decimal(600) * 365,
        "dpo": Decimal(80) / Decimal(600) * 365,
        "cash_conversion_cycle": (
            Decimal(140) / Decimal(1000) * 365
            + Decimal(110) / Decimal(600) * 365
            - Decimal(80) / Decimal(600) * 365
        ),
    }
    assert {
        measure.unit
        for key, measure in measured.items()
        if key not in {"asset_turnover", "fixed_asset_turnover"}
    } == {DAYS}


def test_solvency():
    assert values(solvency(CURRENT)) == {
        "debt_to_equity": Decimal("0.625"),
        "debt_to_assets": Decimal("0.25"),
        "net_debt_to_ebitda": Decimal("1.75"),
        "interest_coverage": Decimal(15),
    }


def test_valuation():
    measured = valuation(CURRENT, MARKET, PREVIOUS)
    assert values(measured) == {
        "market_cap": Decimal(1000),
        "pe": Decimal(10),
        "peg": Decimal("0.4"),  # the EPS grows by 25 %
        "pb": Decimal("1.25"),
        "ps": Decimal(1),
        "enterprise_value": Decimal(1350),
        "ev_ebitda": Decimal("6.75"),
        "ev_ebit": Decimal(9),
        "ev_sales": Decimal("1.35"),
        "ev_fcf": Decimal("11.25"),
        "fcf_yield": Decimal("0.12"),
        "dividend_yield": Decimal("0.03"),
        "eps": Decimal(2),
        "dividend_per_share": Decimal("0.8"),
        "payout_ratio": Decimal("0.4"),
    }
    assert measured["pe"].sources == {"sec", PRICES}
    assert measured["enterprise_value"].warnings == ("minority interests not published: not added",)


@pytest.mark.parametrize(
    ("before", "now", "reason"),
    [
        ({}, {"eps_diluted": 2}, Reason.LINE_NOT_PUBLISHED),
        ({"eps_diluted": 2}, {"eps_diluted": 2}, Reason.NON_POSITIVE_GROWTH),
        ({"eps_diluted": 3}, {"eps_diluted": 2}, Reason.NON_POSITIVE_GROWTH),
        ({"eps_diluted": -1}, {"eps_diluted": 2}, Reason.NON_POSITIVE_GROWTH),
        # Four for one, the year before not restated: its EPS is on the old shares.
        (
            {"eps_diluted": 1, "shares_diluted": 100},
            {"eps_diluted": 2, "shares_diluted": 400},
            Reason.SHARE_SPLIT_SUSPECTED,
        ),
        (
            {"eps_diluted": 1, "shares_basic": 100},
            {"eps_diluted": 2, "shares_basic": 400},
            Reason.SHARE_SPLIT_SUSPECTED,
        ),
        # A loss of the group, the EPS of the continuing operations rising.
        ({"eps_diluted": 1}, {"eps_diluted": 2, "net_income": -5}, Reason.NON_POSITIVE_GROWTH),
    ],
)
def test_no_peg_without_a_growth_of_the_earnings(before, now, reason):
    now = {"net_income": 100} | now
    peg = valuation(year(**now), MARKET, year(N1, **before))["peg"]
    assert (peg.value, peg.reason) == (None, reason)


def test_no_peg_for_the_first_year():
    assert valuation(CURRENT, MARKET)["peg"].reason is Reason.NO_PREVIOUS_YEAR


def test_a_dividend_proposed_says_that_it_leaves_the_interim_ones_out():
    proposed = Line(Decimal("3.2"), "esef", "DividendsProposedOrDeclaredBefore")
    measured = valuation(year(eps_diluted="6.4", dividend_per_share=proposed), None)
    assert measured["payout_ratio"].value == Decimal("0.5")
    for name in ("dividend_per_share", "payout_ratio"):
        assert "interim dividends" in measured[name].warnings[0]


def test_a_dividend_paid_in_the_year_says_that_it_is_not_the_declared_one():
    paid = Line(Decimal(1), "sec", "CommonStockDividendsPerShareCashPaid")
    measured = valuation(year(eps_diluted=2, dividend_per_share=paid), None)
    assert "dividend paid in the year" in measured["dividend_per_share"].warnings[0]


def test_no_payout_ratio_of_a_loss():
    measured = valuation(year(eps_diluted=-1, dividend_per_share=1), None)
    assert measured["eps"].value == Decimal(-1)
    assert measured["payout_ratio"].reason is Reason.NON_POSITIVE_AMOUNT


def test_minority_interests_are_added_to_the_enterprise_value_when_published():
    current = year(**INDUSTRIAL, minority_interest=40)
    assert valuation(current, MARKET)["enterprise_value"].value == Decimal(1390)


def test_the_cases_of_the_former_solvency_ratios_without_their_zeros():
    """The figures of tests/test_solvency_ratios.py, an EBITDA of operating income + D&A."""
    current = year(
        total_debt=50000,
        total_equity=100000,
        total_assets=200000,
        cash_and_equivalents=10000,
        operating_income=15000,
        depreciation_amortization=5000,
        interest_expense=-5000,
    )
    measured = solvency(current)
    assert values(measured) == {
        "debt_to_equity": Decimal("0.5"),
        "debt_to_assets": Decimal("0.25"),
        "net_debt_to_ebitda": Decimal("2"),
        "interest_coverage": Decimal("3"),
    }
    assert measured["net_debt_to_ebitda"].warnings == (
        "short_term_investments not published: counted as zero",
    )
    # Without the debt, the former code read 0 and gave a debt to equity of 0.
    without_debt = solvency(year(total_equity=100000, total_assets=200000))
    assert without_debt["debt_to_equity"].value is None
    assert without_debt["debt_to_equity"].reason is Reason.LINE_NOT_PUBLISHED
    assert without_debt["debt_to_equity"].missing == ("total_debt",)


def test_interest_given_negative_or_positive_gives_the_same_coverage():
    positive = solvency(year(operating_income=150, interest_expense=10))["interest_coverage"]
    negative = solvency(year(operating_income=150, interest_expense=-10))["interest_coverage"]
    assert positive.value == negative.value == Decimal(15)


def test_a_bank_has_no_liquidity_ratios_but_its_solvency():
    bank = year(
        classified=False,
        total_assets=2000,
        total_equity=150,
        total_debt=300,
        cash_and_equivalents=100,
        operating_cashflow=50,
    )
    for measure in liquidity(bank).values():
        assert (measure.value, measure.reason) == (None, Reason.UNCLASSIFIED_BALANCE_SHEET)
    assert solvency(bank)["debt_to_equity"].value == Decimal(2)


def test_the_first_fiscal_year_has_no_ratio_on_mean_balances():
    measured = measure_ratios(CURRENT, None, MARKET)
    for family, key in [
        (PROFITABILITY, "roa"),
        (PROFITABILITY, "roe"),
        (PROFITABILITY, "roic"),
        (EFFICIENCY, "asset_turnover"),
        (EFFICIENCY, "dso"),
        (EFFICIENCY, "cash_conversion_cycle"),
    ]:
        assert measured[family][key].reason is Reason.NO_PREVIOUS_YEAR, key
    assert measured[PROFITABILITY]["net_margin"].value == Decimal("0.1")
    assert measured[LIQUIDITY]["current_ratio"].value == Decimal("1.5")


def test_a_loss_before_tax_has_no_tax_rate_and_an_untaxed_roic():
    lines = dict(INDUSTRIAL, income_before_tax=-20, tax_provision=5)
    measured = profitability(year(**lines), PREVIOUS)
    assert measured["effective_tax_rate"].reason is Reason.NON_POSITIVE_INCOME_BEFORE_TAX
    assert measured["roic"].value == Decimal(150) / Decimal(1200)


def test_a_line_read_from_another_concept_is_said_on_the_ratios_that_compare_years():
    current = year(
        changes={
            "ppe_net": ConceptChange(
                "PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIncludingRightofuseAssets"
            )
        },
        **INDUSTRIAL,
    )
    measure = efficiency(current, PREVIOUS)["fixed_asset_turnover"]
    assert measure.value == Decimal(1000) / Decimal(675)
    assert measure.warnings == (
        "ppe_net read from PropertyPlantAndEquipmentIncludingRightofuseAssets in 2025 "
        "and from PropertyPlantAndEquipment in 2024",
    )


def test_a_line_borrowed_from_yahoo_makes_the_ratio_mixed():
    lines = {name: Line(Decimal(str(value)), "esef") for name, value in INDUSTRIAL.items()}
    lines["total_debt"] = Line(Decimal(500), "yahoo")
    measure = solvency(year(**lines))["debt_to_equity"]
    assert measure.mixed_sources
    assert measure.sources == {"esef", "yahoo"}


def test_a_derived_line_is_named_on_the_ratio():
    lines = dict(INDUSTRIAL, income_before_tax=Line(Decimal(125), "esef", derived=True))
    measure = profitability(year(**lines), PREVIOUS)["effective_tax_rate"]
    assert measure.derived_inputs == ("income_before_tax",)


def test_without_a_gross_profit_the_inventory_and_payable_days_are_not_measured():
    lines = {key: value for key, value in INDUSTRIAL.items() if key != "gross_profit"}
    measured = efficiency(year(**lines), PREVIOUS)
    assert measured["dio"].missing == ("gross_profit",)
    assert measured["cash_conversion_cycle"].reason is Reason.LINE_NOT_PUBLISHED
    assert measured["dso"].value is not None


@pytest.mark.parametrize(
    ("market", "reason"),
    [
        (None, Reason.NO_PRICE),
        (MarketInputs(Decimal(20), N, Decimal(50), fx_rate=None), Reason.NO_FX_RATE),
        (
            MarketInputs(Decimal(20), N, Decimal(50), reason=Reason.SHARE_SPLIT_SUSPECTED),
            Reason.SHARE_SPLIT_SUSPECTED,
        ),
    ],
)
def test_without_market_figures_every_valuation_ratio_gives_the_same_reason(market, reason):
    measured = valuation(CURRENT, market, PREVIOUS)
    # The figures of the statements alone need no share price.
    for name in ("eps", "dividend_per_share", "payout_ratio"):
        assert measured.pop(name).value is not None
    for measure in measured.values():
        assert (measure.value, measure.reason) == (None, reason)


def test_a_price_in_another_currency_is_converted():
    market = MarketInputs(Decimal(25), N, Decimal(50), fx_rate=Decimal("0.8"))
    assert valuation(CURRENT, market)["market_cap"].value == Decimal(1000)


def test_a_negative_price_earnings_ratio_is_kept():
    lines = dict(INDUSTRIAL, net_income=-50)
    assert valuation(year(**lines), MARKET)["pe"].value == Decimal(-20)


def test_no_figure_is_ever_zero_by_default_or_nan():
    empty = year(N)
    for family in measure_ratios(empty, year(N1), MARKET).values():
        for key, measure in family.items():
            if key == "market_cap":  # the price and the shares only
                continue
            assert measure.value is None, key
            assert measure.reason is not None, key
