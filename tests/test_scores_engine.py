"""The quality and distress scores, on figures written by hand so each term can be read."""

from datetime import date
from decimal import Decimal

import pytest

from ratios.inputs import ConceptChange, Line, MarketInputs, YearInputs
from ratios.reasons import Reason
from scores.altman import Z_DOUBLE_PRIME, Z_ORIGINAL, altman
from scores.beneish import beneish
from scores.common import zone
from scores.ohlson import ohlson
from scores.piotroski import piotroski

N, N1, N2 = date(2025, 12, 31), date(2024, 12, 31), date(2023, 12, 31)


def year(end=N, classified=True, financial=False, changes=None, **lines) -> YearInputs:
    return YearInputs(
        end,
        "USD",
        {name: Line(Decimal(str(value)), "sec") for name, value in lines.items()},
        classified_balance_sheet=classified,
        financial_company=financial,
        concept_changes=changes or {},
    )


def values(score) -> dict:
    return {key: measure.value for key, measure in score.components.items()}


# ── Piotroski ─────────────────────────────────────────────────────────────────

P_N2 = {"total_assets": 1000}
P_N1 = {
    "total_assets": 1100,
    "net_income": 50,
    "revenue": 1000,
    "gross_profit": 300,
    "operating_cashflow": 60,
    "long_term_debt": 300,
    "total_current_assets": 400,
    "total_current_liabilities": 300,
    "shares_basic": 100,
}
P_N = {
    "total_assets": 1200,
    "net_income": 88,
    "revenue": 1210,
    "gross_profit": 400,
    "operating_cashflow": 120,
    "long_term_debt": 250,
    "total_current_assets": 500,
    "total_current_liabilities": 300,
    "shares_basic": 98,
}


def test_piotroski_of_a_company_improving_on_every_criterion():
    score = piotroski(year(**P_N), year(N1, **P_N1), year(N2, **P_N2))
    assert score.value == 9
    assert set(values(score).values()) == {Decimal(1)}


def test_piotroski_counts_a_share_issuance_against_the_company():
    score = piotroski(year(**dict(P_N, shares_basic=102)), year(N1, **P_N1), year(N2, **P_N2))
    assert score.value == 8
    assert score.components["no_share_issuance"].value == 0


def test_piotroski_without_the_third_year_is_not_given_as_a_lower_score():
    score = piotroski(year(**P_N), year(N1, **P_N1), None)
    assert (score.value, score.reason) == (None, Reason.MISSING_COMPONENTS)
    for key in ("roa_improved", "leverage_decreased", "asset_turnover_improved"):
        assert score.components[key].reason is Reason.NO_PREVIOUS_YEAR, key
    assert score.components["roa_positive"].value == 1


def test_piotroski_of_an_unclassified_balance_sheet_has_no_current_ratio_criterion():
    score = piotroski(year(classified=False, **P_N), year(N1, **P_N1), year(N2, **P_N2))
    assert score.value is None
    assert score.components["current_ratio_improved"].reason is (Reason.UNCLASSIFIED_BALANCE_SHEET)


# ── Altman ────────────────────────────────────────────────────────────────────

A = {
    "total_assets": 1000,
    "total_current_assets": 400,
    "total_current_liabilities": 200,
    "retained_earnings": 300,
    "operating_income": 100,
    "total_equity": 500,
    "total_liabilities": 500,
    "revenue": 1500,
}
MARKET = MarketInputs(Decimal(4), N, Decimal(100))  # a market value of 400


def test_altman_gives_both_scores_with_their_components_and_zones():
    scores = altman(year(**A), MARKET)
    z2 = scores[Z_DOUBLE_PRIME]
    assert values(z2) == {
        "working_capital_to_assets": Decimal("0.2"),
        "retained_earnings_to_assets": Decimal("0.3"),
        "ebit_to_assets": Decimal("0.1"),
        "book_equity_to_liabilities": Decimal(1),
    }
    assert z2.value == Decimal("4.012")  # 1.312 + 0.978 + 0.672 + 1.05
    assert z2.zone == "safe"
    z = scores[Z_ORIGINAL]
    assert values(z)["market_equity_to_liabilities"] == Decimal("0.8")
    assert z.value == Decimal("2.97")  # 0.24 + 0.42 + 0.33 + 0.48 + 1.5
    assert z.zone == "grey"


def test_altman_without_a_price_gives_the_z_double_prime_only():
    scores = altman(year(**A), None)
    assert scores[Z_DOUBLE_PRIME].value == Decimal("4.012")
    assert scores[Z_ORIGINAL].reason is Reason.MISSING_COMPONENTS
    assert scores[Z_ORIGINAL].components["market_equity_to_liabilities"].reason is Reason.NO_PRICE


def test_altman_does_not_apply_to_a_bank_or_an_unclassified_balance_sheet():
    for model, score in altman(year(financial=True, **A), MARKET).items():
        assert (score.value, score.reason, dict(score.components)) == (
            None,
            Reason.FINANCIAL_COMPANY,
            {},
        ), model
    for score in altman(year(classified=False, **A), MARKET).values():
        assert score.reason is Reason.UNCLASSIFIED_BALANCE_SHEET


def test_zones_below_the_first_cut_off_and_from_the_second():
    cut_offs, names = (Decimal("1.81"), Decimal("2.99")), ("distress", "grey", "safe")
    assert zone(Decimal("1.8099"), cut_offs, names) == "distress"
    assert zone(Decimal("1.81"), cut_offs, names) == "grey"
    assert zone(Decimal("2.9899"), cut_offs, names) == "grey"
    assert zone(Decimal("2.99"), cut_offs, names) == "safe"


# ── Beneish ───────────────────────────────────────────────────────────────────

B_N1 = {
    "accounts_receivable": 100,
    "revenue": 1000,
    "gross_profit": 400,
    "total_current_assets": 500,
    "ppe_net": 300,
    "total_assets": 1000,
    "depreciation_amortization": 50,
    "sga_expense": 100,
    "total_current_liabilities": 200,
    "long_term_debt": 100,
}
B_N = {
    "accounts_receivable": 132,
    "revenue": 1100,
    "gross_profit": 396,
    "total_current_assets": 550,
    "ppe_net": 330,
    "total_assets": 1100,
    "depreciation_amortization": 55,
    "sga_expense": 110,
    "total_current_liabilities": 220,
    "long_term_debt": 110,
    "net_income": 60,
    "operating_cashflow": 82,
}


def test_beneish_indices_and_score():
    score = beneish(year(**B_N), year(N1, **B_N1))
    gmi = Decimal("0.4") / (Decimal(396) / Decimal(1100))
    assert values(score) == {
        "dsri": Decimal("1.2"),
        "gmi": gmi,
        "aqi": Decimal(1),
        "sgi": Decimal("1.1"),
        "depi": Decimal(1),
        "sgai": Decimal(1),
        "tata": Decimal(-22) / Decimal(1100),
        "lvgi": Decimal(1),
    }
    expected = (
        Decimal("-4.84")
        + Decimal("0.92") * Decimal("1.2")
        + Decimal("0.528") * gmi
        + Decimal("0.404")
        + Decimal("0.892") * Decimal("1.1")
        + Decimal("0.115")
        - Decimal("0.172")
        + Decimal("4.679") * (Decimal(-22) / Decimal(1100))
        - Decimal("0.327")
    )
    assert score.value == expected
    assert score.zone == "unlikely_manipulator"


def test_beneish_index_of_a_line_read_from_another_concept_is_not_measured():
    change = {
        "ppe_net": ConceptChange(
            "PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIncludingRightofuseAssets"
        )
    }
    score = beneish(year(changes=change, **B_N), year(N1, **B_N1))
    assert score.value is None
    assert score.reason is Reason.MISSING_COMPONENTS
    assert score.components["aqi"].reason is Reason.CONCEPT_CHANGED
    assert score.components["depi"].reason is Reason.CONCEPT_CHANGED
    assert score.components["dsri"].value == Decimal("1.2")


def test_beneish_needs_the_year_before_and_does_not_apply_to_a_bank():
    alone = beneish(year(**B_N), None)
    assert alone.components["sgi"].reason is Reason.NO_PREVIOUS_YEAR
    assert alone.components["tata"].value == Decimal(-22) / Decimal(1100)
    assert beneish(year(financial=True, **B_N), year(N1, **B_N1)).reason is (
        Reason.FINANCIAL_COMPANY
    )


# ── Ohlson ────────────────────────────────────────────────────────────────────

O_N = {
    "total_assets": 1000,
    "total_liabilities": 600,
    "total_current_assets": 400,
    "total_current_liabilities": 200,
    "net_income": 50,
    "operating_cashflow": 80,
}


def _o_score(size: Decimal) -> Decimal:
    return (
        Decimal("-1.32")
        - Decimal("0.407") * size
        + Decimal("6.03") * Decimal("0.6")
        - Decimal("1.43") * Decimal("0.2")
        + Decimal("0.0757") * Decimal("0.5")
        - Decimal("2.37") * Decimal("0.05")
        - Decimal("1.83") * (Decimal(80) / Decimal(600))
        - Decimal("0.521") * Decimal(1)
    )


def test_ohlson_of_a_dollar_filer_takes_the_log_of_its_total_assets():
    score = ohlson(year(**O_N), year(N1, net_income=-20), Decimal(1))
    assert values(score) == {
        "size": Decimal(1000).ln(),
        "tlta": Decimal("0.6"),
        "wcta": Decimal("0.2"),
        "clca": Decimal("0.5"),
        "oeneg": Decimal(0),
        "nita": Decimal("0.05"),
        "futl": Decimal(80) / Decimal(600),
        "intwo": Decimal(0),
        "chin": Decimal(1),
    }
    assert score.value == _o_score(Decimal(1000).ln())
    assert score.probability == 1 / (1 + (-score.value).exp())


def test_ohlson_of_another_currency_takes_its_total_assets_in_dollars():
    score = ohlson(year(**O_N), year(N1, net_income=-20), Decimal("1.1"))
    assert score.components["size"].value == Decimal(1100).ln()
    assert score.value == _o_score(Decimal(1100).ln())


def test_ohlson_without_a_dollar_rate_or_the_year_before_is_not_given():
    without_rate = ohlson(year(**O_N), year(N1, net_income=-20), None)
    assert without_rate.reason is Reason.MISSING_COMPONENTS
    assert without_rate.components["size"].reason is Reason.NO_FX_RATE
    alone = ohlson(year(**O_N), None, Decimal(1))
    assert alone.components["intwo"].reason is Reason.NO_PREVIOUS_YEAR
    assert alone.components["chin"].reason is Reason.NO_PREVIOUS_YEAR


def test_ohlson_two_losses_and_liabilities_above_assets():
    lines = dict(O_N, net_income=-50, total_liabilities=1200)
    score = ohlson(year(**lines), year(N1, net_income=-20), Decimal(1))
    assert score.components["intwo"].value == 1
    assert score.components["oeneg"].value == 1


def test_ohlson_does_not_apply_to_an_unclassified_balance_sheet():
    assert ohlson(year(classified=False, **O_N), None, Decimal(1)).reason is (
        Reason.UNCLASSIFIED_BALANCE_SHEET
    )


def test_ohlson_deflated_by_the_price_level_index_is_on_ohlson_scale():
    """Ohlson (1980): total assets in dollars over the GNP price-level index, 1968 = 100."""
    index = Decimal("125.496") / Decimal("18.246") * 100  # 2024, about 688
    score = ohlson(year(**O_N), year(N1, net_income=-20), Decimal(1), index, 2024)
    assert score.components["size"].value == (Decimal(1000) / index).ln()
    assert score.value == _o_score((Decimal(1000) / index).ln())
    # O about 1.014, a probability of about 73 %: far above Ohlson's cut-off.
    assert score.zone == "likely_bankrupt"
    assert float(score.probability) == pytest.approx(0.7338075712732142)
    assert score.notes == (
        "size: ln of total assets in US dollars at the fiscal year end rate over the US GNP "
        "price-level index of 2024 (1968 = 100), as Ohlson (1980); above a 0.038 "
        "probability, a likely bankruptcy",
    )


def test_ohlson_zones_on_both_sides_of_the_cut_off():
    big = dict(
        O_N,
        total_assets=10**9,
        total_liabilities=6 * 10**8,
        total_current_assets=4 * 10**8,
        total_current_liabilities=2 * 10**8,
        net_income=5 * 10**7,
        operating_cashflow=8 * 10**7,
    )
    healthy = ohlson(year(**big), year(N1, net_income=4 * 10**7), Decimal(1), Decimal(700), 2024)
    assert (healthy.zone, healthy.probability < Decimal("0.038")) == ("unlikely_bankrupt", True)
    weak = dict(O_N, total_liabilities=1100, net_income=-80, operating_cashflow=-10)
    failing = ohlson(year(**weak), year(N1, net_income=-30), Decimal(1), Decimal(700), 2024)
    assert (failing.zone, failing.probability > Decimal("0.038")) == ("likely_bankrupt", True)


def test_ohlson_without_the_index_has_no_zone_and_says_why():
    score = ohlson(
        year(**O_N),
        year(N1, net_income=-20),
        Decimal(1),
        None,
        None,
        "no GNP price-level index for 2024 nor the 1 year(s) before",
    )
    assert score.zone is None
    assert score.notes == (
        "size: ln of total assets in US dollars at the fiscal year end rate, no price-level "
        "deflator; Ohlson's 0.038 cut-off does not apply on this scale",
        "no GNP price-level index for 2024 nor the 1 year(s) before",
    )


def test_ohlson_says_when_the_index_is_the_one_of_an_earlier_year():
    note = "GNP price-level index of 2025 not published yet: the one of 2024 taken"
    score = ohlson(year(**O_N), year(N1, net_income=-20), Decimal(1), Decimal(700), 2024, note)
    assert score.zone is not None
    assert score.notes[1] == note
