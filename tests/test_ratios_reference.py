"""The ratios and scores against the figures of FinanceToolkit on the same statements."""

import json
import math
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ratios.engine import measure_ratios
from ratios.inputs import Line, MarketInputs, YearInputs
from scores.altman import Z_DOUBLE_PRIME, Z_ORIGINAL, altman
from scores.beneish import beneish
from scores.ohlson import ohlson
from scores.piotroski import piotroski

FIXTURE = Path(__file__).parent / "fixtures" / "ratios" / "statements.json"


def _statements() -> tuple[list[YearInputs], MarketInputs]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    years = [
        YearInputs(
            date.fromisoformat(end),
            data["currency"],
            {name: Line(Decimal(str(value)), "sec") for name, value in lines.items()},
            classified_balance_sheet=True,
        )
        for end, lines in sorted(data["years"].items(), reverse=True)
    ]
    market = MarketInputs(
        Decimal(str(data["market"]["price"])),
        date.fromisoformat(data["market"]["price_date"]),
        years[0].lines["shares_diluted"].value,
    )
    return years, market


YEARS, MARKET = _statements()


class TestReferenceValues:
    """The figures of FinanceToolkit on ``tests/fixtures/ratios/statements.json``, written once.

    They were produced outside the project (FinanceToolkit is not a dependency of Fonrex)
    with the pure functions of its models, from the copy of version 2.3.4 the plan of
    phase 4 was read on: ``profitability_model``, ``liquidity_model``,
    ``efficiency_model``, ``solvency_model``, ``valuation_model``, ``altman_model``,
    ``ohlson_model``, ``beneish_model`` and ``piotroski_model``, with the wiring of its
    controllers (the mean of the opening and closing balances, ``rolling(2)``, for a flow
    over a balance; the total assets at the beginning of the year for Piotroski; 365
    days; the operating income as EBIT; EBITDA as operating income + D&A from the cash
    flow statement). They confirm the conventions of the engines, not only their
    arithmetic.

    Two conventions of FinanceToolkit cannot be compared here and are documented, not
    tested: its share price of a fiscal year is the last close of the *calendar* year
    (Fonrex: the last close at or before the fiscal year end, the same for a year closing
    in December, as here), and its dividend yield divides the dividends per share of the
    price history (Fonrex keeps none: the dividends paid of the cash flow statement over
    the market value).
    """

    FINANCETOOLKIT = {
        "gross_margin": 0.3820537909551699,
        "operating_margin": 0.14585879738217788,
        "ebitda_margin": 0.1839789546778932,
        "net_margin": 0.10133775369267257,
        "roa": 0.08339543482388853,
        "roe": 0.20004683881003643,
        "roic": 0.14612496380269807,
        "effective_tax_rate": 0.21251258108988186,
        "current_ratio": 1.5141336055003483,
        "quick_ratio": 0.966791716376225,
        "cash_ratio": 0.4695501658517748,
        "operating_cash_flow_ratio": 0.4441276058727389,
        "asset_turnover": 0.822945366213684,
        "fixed_asset_turnover": 2.45544985762181,
        "dso": 54.44317131758563,
        "dio": 64.25571460275191,
        "dpo": 57.04579520075527,
        "cash_conversion_cycle": 61.65309071958227,
        "debt_to_equity": 0.5392992032070503,
        "debt_to_assets": 0.2276871457782759,
        "net_debt_to_ebitda": 0.7351629238742042,
        "interest_coverage": 19.068298235628916,
        "market_cap": 220701.97400000002,
        "pe": 23.704122568657567,
        "pb": 4.570004596882403,
        "ps": 2.4021225343635417,
        "enterprise_value": 233940.87400000004,
        "ev_ebitda": 13.839707162971202,
        "ev_sales": 2.5462148568915928,
        "fcf_yield": 0.03614920091290166,
    }
    SCORES = {
        Z_DOUBLE_PRIME: 3.4484248747836586,
        Z_ORIGINAL: 3.7958792544043427,
        "ohlson_o_score": -3.2888315467896025,
        "ohlson_probability": 0.035956326570800036,
        "beneish_m_score": -2.534695023610528,
        "piotroski_f_score": 8.0,
    }
    PIOTROSKI_CRITERIA = {
        "roa_positive": 1.0,
        "operating_cash_flow_positive": 1.0,
        "roa_improved": 1.0,
        "accruals": 1.0,
        "leverage_decreased": 1.0,
        "current_ratio_improved": 1.0,
        "no_share_issuance": 1.0,
        "gross_margin_improved": 1.0,
        "asset_turnover_improved": 0.0,
    }

    # The engines compute in Decimal, FinanceToolkit in binary floats: the figures differ
    # by the rounding of floats only, a relative gap far below 1e-12; a convention would
    # differ in the first digits.
    REL = 1e-12

    def test_the_ratios_match_financetoolkit(self):
        families = measure_ratios(YEARS[0], YEARS[1], MARKET)
        measured = {
            key: float(measure.value)
            for family in families.values()
            for key, measure in family.items()
            if measure.value is not None
        }
        for key, expected in self.FINANCETOOLKIT.items():
            assert measured[key] == pytest.approx(expected, rel=self.REL, abs=0), key

    def test_the_scores_match_financetoolkit(self):
        z = altman(YEARS[0], MARKET)
        o = ohlson(YEARS[0], YEARS[1], Decimal(1))
        assert o.probability is not None
        measured = {
            Z_DOUBLE_PRIME: z[Z_DOUBLE_PRIME].value,
            Z_ORIGINAL: z[Z_ORIGINAL].value,
            "ohlson_o_score": o.value,
            "ohlson_probability": o.probability,
            "beneish_m_score": beneish(YEARS[0], YEARS[1]).value,
            "piotroski_f_score": piotroski(YEARS[0], YEARS[1], YEARS[2]).value,
        }
        for key, expected in self.SCORES.items():
            assert float(measured[key]) == pytest.approx(expected, rel=self.REL, abs=0), key

    def test_the_piotroski_criteria_match_financetoolkit(self):
        score = piotroski(YEARS[0], YEARS[1], YEARS[2])
        assert {key: float(measure.value) for key, measure in score.components.items()} == (
            self.PIOTROSKI_CRITERIA
        )


class TestDeliberateDifferences:
    """Conventions of Fonrex that are not those of FinanceToolkit, each with its reason."""

    # FinanceToolkit's net debt / EBITDA on FMP's net debt (the debt less the cash only).
    NET_DEBT_TO_EBITDA_CASH_ONLY = 0.8527473437610922
    OHLSON_O_SCORE = TestReferenceValues.SCORES["ohlson_o_score"]

    def test_net_debt_is_net_of_the_short_term_investments_too(self):
        """Fonrex takes one net debt everywhere, the one of the enterprise value of
        FinanceToolkit (cash and short-term investments); its net debt / EBITDA reads
        FMP's net debt, net of the cash only."""
        measure = measure_ratios(YEARS[0], YEARS[1], MARKET)["solvency"]["net_debt_to_ebitda"]
        assert float(measure.value) != pytest.approx(self.NET_DEBT_TO_EBITDA_CASH_ONLY, rel=0.01)
        assert float(measure.value) == pytest.approx(
            TestReferenceValues.FINANCETOOLKIT["net_debt_to_ebitda"], rel=1e-12, abs=0
        )

    def test_the_share_criterion_of_piotroski_reads_the_number_of_shares(self):
        """FinanceToolkit scores 1 only when the common stock issued is zero; Fonrex has no
        line of shares issued and scores 1 when the basic weighted average number of shares
        did not rise. A company that issues shares for its plans but buys back more scores
        0 there and 1 here."""
        score = piotroski(YEARS[0], YEARS[1], YEARS[2])
        assert YEARS[0].value("shares_basic") < YEARS[1].value("shares_basic")
        assert score.components["no_share_issuance"].value == 1

    def test_the_size_of_ohlson_is_measured_in_us_dollars(self):
        """FinanceToolkit takes the log of the total assets in the currency of the
        statements; Fonrex converts them to US dollars first, so that two currencies can
        be compared. The same statements in euros, at 1.08 dollars a euro, score
        0.407 x ln(1.08) lower here than in FinanceToolkit."""
        in_euros = [
            YearInputs(year.period_end, "EUR", year.lines, classified_balance_sheet=True)
            for year in YEARS
        ]
        score = ohlson(in_euros[0], in_euros[1], Decimal("1.08"))
        assert float(score.value) == pytest.approx(
            self.OHLSON_O_SCORE - 0.407 * math.log(1.08), rel=1e-12, abs=0
        )


class TestOhlsonOnOhlsonScale:
    def test_the_deflated_score_is_the_financetoolkit_score_plus_the_index_term(self):
        """FinanceToolkit takes ln of the nominal total assets; deflated by the GNP
        price-level index, the size is lower by ln(index) and the score higher by
        0.407 x ln(index): about 2.7 for the price level of 2024."""
        index = Decimal("125.496") / Decimal("18.246") * 100
        score = ohlson(YEARS[0], YEARS[1], Decimal(1), index, 2024)
        assert float(score.value) == pytest.approx(
            TestReferenceValues.SCORES["ohlson_o_score"] + 0.407 * math.log(float(index)),
            rel=1e-12,
            abs=0,
        )
