"""From the XBRL facts of the SEC to annual statements (``financials/xbrl_mapping.py``).

The answers are the reduced real ones of ``tests/fixtures/sec/`` (Apple, a bank,
two IFRS filers); ``expected.json`` gives what a reading must find. Storing the
facts is tested on PostgreSQL. No test reaches the SEC.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from financials.providers.sec_edgar import SECEdgarProvider
from financials.xbrl_mapping import (
    BALANCE_PRESENTATION_CONCEPTS,
    COLUMNS,
    COLUMNS_BY_NAME,
    COMPONENTS,
    MAPPED_CONCEPTS,
    FactRow,
    XbrlError,
    annual_statements,
    facts_to_rows,
    reporting_currency,
)
from models import FinancialStatement

FIXTURES = Path(__file__).parent / "fixtures" / "sec"
EXPECTED = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
COMPANIES = {
    "companyfacts_aapl.json": "0000320193",
    "companyfacts_jpm.json": "0000019617",
    "companyfacts_sap.json": "0001000184",
    "companyfacts_nvs.json": "0001114448",
}


def facts(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def years(name: str):
    return {
        year.period_end: year
        for year in annual_statements(facts_to_rows(COMPANIES[name], facts(name)))
    }


class TestComponents:
    """The parts the ratios derive a figure from, read from the real answers of the SEC
    (values as filed, read in the JSON of the fixtures)."""

    def test_no_component_is_a_column_of_the_statements(self):
        stored = {column.name for column in FinancialStatement.__table__.columns}
        assert not {column.name for column in COMPONENTS} & stored
        assert not {column.name for column in COMPONENTS} & set(COLUMNS_BY_NAME)
        assert {pair for column in COMPONENTS for pair in column.concepts} <= MAPPED_CONCEPTS

    def test_the_debt_leases_and_expenses_of_apple(self):
        apple = years("companyfacts_aapl.json")[date(2025, 9, 27)]
        assert {
            name: (apple.value(name), apple.figures[name].concept)
            for name in (
                "long_term_debt_with_current",
                "noncurrent_borrowings",
                "current_long_term_debt",
                "short_term_borrowings",
                "lease_liabilities",
                "equity_and_liabilities",
                "selling_expense",
                "administrative_expense",
            )
        } == {
            "long_term_debt_with_current": (Decimal("90678000000"), "LongTermDebt"),
            "noncurrent_borrowings": (Decimal("78328000000"), "LongTermDebtNoncurrent"),
            "current_long_term_debt": (Decimal("12350000000"), "LongTermDebtCurrent"),
            "short_term_borrowings": (Decimal("7979000000"), "CommercialPaper"),
            "lease_liabilities": (Decimal("12490000000"), "OperatingLeaseLiability"),
            "equity_and_liabilities": (
                Decimal("359241000000"),
                "LiabilitiesAndStockholdersEquity",
            ),
            "selling_expense": (Decimal("19524000000"), "SellingAndMarketingExpense"),
            "administrative_expense": (Decimal("8077000000"), "GeneralAndAdministrativeExpense"),
        }
        assert "borrowings" not in apple.figures and "minority_interest" not in apple.figures

    def test_the_borrowings_leases_and_minorities_of_sap_in_euros(self):
        sap = years("companyfacts_sap.json")[date(2025, 12, 31)]
        assert sap.currency == "EUR"
        assert {
            name: sap.value(name)
            for name in (
                "borrowings",
                "noncurrent_borrowings",
                "current_borrowings",
                "lease_liabilities",
                "minority_interest",
                "equity_and_liabilities",
                "equity_with_minorities",
            )
        } == {
            "borrowings": Decimal("6150000000"),
            "noncurrent_borrowings": Decimal("4550000000"),
            "current_borrowings": Decimal("1600000000"),
            "lease_liabilities": Decimal("1684000000"),
            "minority_interest": Decimal("488000000"),
            "equity_and_liabilities": Decimal("70362000000"),
            "equity_with_minorities": Decimal("45073000000"),
        }
        # SAP's total borrowings are its current and non-current ones, leases apart.
        assert sap.value("borrowings") == sap.value("noncurrent_borrowings") + sap.value(
            "current_borrowings"
        )

    def test_a_bank_tags_its_long_term_debt_with_current_maturities(self):
        jpm = years("companyfacts_jpm.json")[date(2025, 12, 31)]
        assert jpm.figures["long_term_debt_with_current"].concept == (
            "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"
        )
        assert jpm.value("short_term_borrowings") == Decimal("64776000000")


class TestColumns:
    def test_every_column_is_a_column_of_the_statements(self):
        stored = {column.name for column in FinancialStatement.__table__.columns}
        assert {column.name for column in COLUMNS} <= stored

    def test_each_column_names_us_gaap_and_ifrs_concepts(self):
        for column in COLUMNS:
            taxonomies = {taxonomy for taxonomy, _ in column.concepts}
            assert taxonomies == {"us-gaap", "ifrs-full"}, column.name
            assert column.statement in ("income", "balance", "cashflow")

    def test_figures_the_sec_does_not_publish_are_not_mapped(self):
        # EBITDA and free cash flow are computed, never filed: they are not official.
        assert not {"ebitda", "ebit", "free_cashflow", "net_debt"} & set(COLUMNS_BY_NAME)


class TestFacts:
    def test_only_annual_reports_and_fiscal_years_are_kept(self):
        rows = facts_to_rows("0000320193", facts("companyfacts_aapl.json"))
        revenue = [row for row in rows if row.concept.startswith("RevenueFromContract")]

        # The 10-Q facts (quarters, nine months) are left out; two fiscal years remain.
        assert [(row.period_end, row.duration_days, row.form) for row in revenue] == [
            (date(2024, 9, 28), 363, "10-K"),
            (date(2025, 9, 27), 363, "10-K"),
        ]
        assert {row.form for row in rows} == {"10-K"}

    def test_one_value_per_period_the_latest_filing(self):
        rows = facts_to_rows("0000320193", facts("companyfacts_aapl.json"))
        fy2024 = next(
            row
            for row in rows
            if row.concept.startswith("RevenueFromContract") and row.period_end == date(2024, 9, 28)
        )
        # Filed in the 10-K of 2024, then again in the 10-K of 2025: the 2025 filing is kept.
        assert (fy2024.accession, fy2024.filed, fy2024.frame) == (
            "0000320193-25-000079",
            date(2025, 10, 31),
            "CY2024",
        )
        assert fy2024.value == Decimal("391035000000")

    def test_a_restatement_replaces_the_first_figure(self):
        rows = facts_to_rows("0001000184", facts("companyfacts_sap.json"))
        assets = next(
            row for row in rows if row.concept == "Assets" and row.period_end == date(2024, 12, 31)
        )
        assert (assets.value, assets.filed) == (Decimal("74237000000"), date(2026, 2, 26))
        assert assets.duration_days == 0 and assets.period_start is None

    def test_unmapped_concepts_and_taxonomies_are_left_out(self):
        answer = {
            "facts": {
                "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": []}}},
                "us-gaap": {
                    "SomethingElse": {
                        "units": {
                            "USD": [
                                {
                                    "end": "2025-12-31",
                                    "val": 1,
                                    "accn": "a",
                                    "form": "10-K",
                                    "filed": "2026-01-01",
                                }
                            ]
                        }
                    }
                },
            }
        }
        assert facts_to_rows("1", answer) == []

    @pytest.mark.parametrize(
        "fact",
        [
            {"end": "2025-12-31", "val": 1, "accn": "a", "form": "8-K", "filed": "2026-01-01"},
            {"end": "2025-12-31", "val": 1, "form": "10-K", "filed": "2026-01-01"},
            {"end": "bad", "val": 1, "accn": "a", "form": "10-K", "filed": "2026-01-01"},
            {"end": "2025-12-31", "accn": "a", "form": "10-K", "filed": "2026-01-01"},
            {"end": "2025-12-31", "val": "NaN", "accn": "a", "form": "10-K", "filed": "2026-01-01"},
            {
                "start": "2025-07-01",
                "end": "2025-12-31",
                "val": 1,
                "accn": "a",
                "form": "10-K",
                "filed": "2026-01-01",
            },
            "not a fact",
        ],
    )
    def test_a_fact_that_cannot_be_used_is_left_out(self, fact):
        answer = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [fact]}}}}}
        assert facts_to_rows("1", answer) == []

    @pytest.mark.parametrize("answer", [None, [], {"cik": 1}, {"facts": "none"}])
    def test_an_answer_without_facts_is_refused(self, answer):
        with pytest.raises(XbrlError):
            facts_to_rows("1", answer)


class TestAnnualStatements:
    @pytest.mark.parametrize("name", list(COMPANIES))
    def test_the_expected_figures_of_each_company(self, name):
        expected = EXPECTED[name]
        by_end = years(name)
        for end, figures in expected.items():
            if not end[:4].isdigit():
                continue
            year = by_end[date.fromisoformat(end)]
            assert year.currency == expected["currency"]
            for column, value in figures.items():
                wanted = None if value is None else Decimal(str(value))
                assert year.value(column) == wanted, (name, end, column)

    def test_years_are_most_recent_first(self):
        assert list(years("companyfacts_aapl.json")) == [date(2025, 9, 27), date(2024, 9, 28)]

    def test_a_figure_names_the_concept_and_the_filing_it_comes_from(self):
        revenue = years("companyfacts_nvs.json")[date(2025, 12, 31)].figures["revenue"]
        assert (revenue.taxonomy, revenue.concept, revenue.unit, revenue.form) == (
            "ifrs-full",
            "RevenueFromSaleOfGoods",
            "USD",
            "20-F",
        )
        assert revenue.filing_url == (
            "https://www.sec.gov/Archives/edgar/data/1114448/000111444826000004/"
        )

    def test_per_share_figures_are_in_the_currency_per_share(self):
        eps = years("companyfacts_sap.json")[date(2025, 12, 31)].figures["eps_diluted"]
        assert (eps.unit, eps.value) == ("EUR/shares", Decimal("6.1"))

    def test_a_bank_has_no_operating_income_nor_capex(self):
        year = years("companyfacts_jpm.json")[date(2025, 12, 31)]
        assert year.value("operating_income") is None
        assert year.value("capex") is None
        assert year.value("operating_cashflow") == Decimal("-147782000000")

    def test_the_currency_of_the_latest_report_and_never_a_mix(self):
        def row(concept, unit, value, filed):
            return FactRow(
                "1",
                "ifrs-full",
                concept,
                unit,
                date(2025, 12, 31),
                365,
                date(2025, 1, 1),
                Decimal(value),
                f"acc-{filed}",
                "20-F",
                2025,
                "FY",
                date.fromisoformat(filed),
                None,
            )

        rows = [
            # An old convenience translation in US dollars, and the figures in euros.
            row("Revenue", "USD", "40000000000", "2018-02-28"),
            row("Revenue", "EUR", "36800000000", "2026-02-26"),
            row("ProfitLossAttributableToOwnersOfParent", "EUR", "7161000000", "2026-02-26"),
            row("CashFlowsFromUsedInOperatingActivities", "USD", "9000000000", "2026-02-26"),
        ]
        assert reporting_currency(rows) == "EUR"
        (year,) = annual_statements(rows)
        assert (year.currency, year.value("revenue")) == ("EUR", Decimal("36800000000"))
        assert year.value("operating_cashflow") is None  # not mixed in

    def test_a_ratio_or_a_unit_of_the_filer_is_not_a_currency(self):
        def row(concept, unit, value):
            return FactRow(
                "lei",
                "ifrs-full",
                concept,
                unit,
                date(2025, 12, 31),
                365,
                date(2025, 1, 1),
                Decimal(value),
                "f",
                "ESEF",
                2025,
                "FY",
                date(2025, 12, 31),
                None,
            )

        # More ratios and tonnes of CO2 than amounts in the latest filing: still euros.
        rows = [row(f"Ratio{n}", "pure", "0.5") for n in range(4)]
        rows += [row(f"Emissions{n}", "tCO2e", "12") for n in range(3)]
        rows += [row("Revenue", "EUR", "1000"), row("ProfitLoss", "EUR", "100")]
        assert reporting_currency(rows) == "EUR"
        assert reporting_currency(rows[:7]) is None

    def test_no_money_facts_no_years(self):
        assert reporting_currency([]) is None
        assert annual_statements([]) == []


def us_gaap_answer(**facts: tuple[str | None, int]) -> dict:
    """An answer of the SEC holding one 10-K fact per concept: (start or None, value)."""
    concepts = {}
    for concept, (start, value) in facts.items():
        fact = {"end": "2025-12-31", "val": value, "accn": "0000000001-26-000001"}
        fact |= {"form": "10-K", "filed": "2026-02-20", "fy": 2025, "fp": "FY"}
        if start:
            fact["start"] = start
        concepts[concept] = {"units": {"USD": [fact]}}
    return {"facts": {"us-gaap": concepts}}


class TestLinesOfTheRatios:
    """The lines added for the ratios and scores (issue #70, phase 3), US GAAP side.

    Their figures on the real answers are in ``expected.json``; these answers carry one
    fact per concept, to test the order of the concepts of a line.
    """

    YEAR = "2025-01-01"

    def year(self, **facts):
        rows = facts_to_rows("1", us_gaap_answer(Revenues=(self.YEAR, 1000), **facts))
        (year,) = annual_statements(rows)
        return year

    def test_the_five_lines(self):
        year = self.year(
            AssetsCurrent=(None, 500),
            LiabilitiesCurrent=(None, 300),
            PropertyPlantAndEquipmentNet=(None, 200),
            AccountsPayableCurrent=(None, 90),
            IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest=(
                self.YEAR,
                120,
            ),
        )
        assert [
            year.value(column)
            for column in (
                "total_current_assets",
                "total_current_liabilities",
                "ppe_net",
                "accounts_payable",
                "income_before_tax",
            )
        ] == [Decimal(500), Decimal(300), Decimal(200), Decimal(90), Decimal(120)]
        assert COLUMNS_BY_NAME["income_before_tax"].statement == "income"
        assert all(
            COLUMNS_BY_NAME[name].instant
            for name in ("total_current_assets", "total_current_liabilities", "ppe_net")
        )

    def test_income_before_tax_with_the_equity_method_share_first(self):
        year = self.year(
            IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest=(
                self.YEAR,
                120,
            ),
            IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments=(
                self.YEAR,
                110,
            ),
        )
        assert year.value("income_before_tax") == Decimal(120)

    def test_income_before_tax_without_the_equity_method_share(self):
        year = self.year(
            IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments=(
                self.YEAR,
                110,
            ),
        )
        assert year.value("income_before_tax") == Decimal(110)

    def test_ppe_with_the_finance_leases_only_without_the_net_total(self):
        both = self.year(
            PropertyPlantAndEquipmentNet=(None, 200),
            PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization=(
                None,
                260,
            ),
        )
        leases = self.year(
            PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization=(
                None,
                260,
            ),
        )
        assert (both.value("ppe_net"), leases.value("ppe_net")) == (Decimal(200), Decimal(260))

    def test_payables_never_with_the_accrued_liabilities(self):
        year = self.year(AccountsPayableAndAccruedLiabilitiesCurrent=(None, 150))
        assert year.value("accounts_payable") is None

    def test_trade_payables_only_without_the_payables(self):
        both = self.year(AccountsPayableCurrent=(None, 90), AccountsPayableTradeCurrent=(None, 70))
        trade = self.year(AccountsPayableTradeCurrent=(None, 70))
        assert (both.value("accounts_payable"), trade.value("accounts_payable")) == (
            Decimal(90),
            Decimal(70),
        )

    def test_receivables_the_current_ones_first_then_with_the_other_receivables(self):
        current = self.year(
            AccountsReceivableNetCurrent=(None, 80),
            AccountsReceivableNet=(None, 85),
            ReceivablesNetCurrent=(None, 95),
        )
        not_current = self.year(AccountsReceivableNet=(None, 85), ReceivablesNetCurrent=(None, 95))
        with_others = self.year(ReceivablesNetCurrent=(None, 95))
        assert [
            year.value("accounts_receivable") for year in (current, not_current, with_others)
        ] == [Decimal(80), Decimal(85), Decimal(95)]

    def test_receivables_never_with_the_loans(self):
        year = self.year(AccountsNotesAndLoansReceivableNetCurrent=(None, 400))
        assert year.value("accounts_receivable") is None

    def test_long_term_debt_with_the_finance_leases_only_without_the_debt_alone(self):
        debt = self.year(
            LongTermDebtNoncurrent=(None, 300), LongTermDebtAndCapitalLeaseObligations=(None, 320)
        )
        leases = self.year(
            LongTermDebtAndCapitalLeaseObligations=(None, 320),
            LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities=(None, 350),
        )
        with_current = self.year(
            LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities=(None, 350)
        )
        assert [year.value("long_term_debt") for year in (debt, leases, with_current)] == [
            Decimal(300),
            Decimal(320),
            Decimal(350),
        ]

    def test_repurchases_of_any_equity_only_without_the_common_shares(self):
        common = self.year(
            PaymentsForRepurchaseOfCommonStock=(self.YEAR, 50),
            PaymentsForRepurchaseOfEquity=(self.YEAR, 55),
        )
        equity = self.year(PaymentsForRepurchaseOfEquity=(self.YEAR, 55))
        assert (common.value("stock_repurchases"), equity.value("stock_repurchases")) == (
            Decimal(50),
            Decimal(55),
        )

    def test_a_bank_has_no_current_assets_nor_liabilities(self):
        year = years("companyfacts_jpm.json")[date(2025, 12, 31)]
        assert year.value("total_assets") == Decimal("4424900000000")
        assert year.value("total_current_assets") is None  # never zero
        assert year.value("total_current_liabilities") is None
        assert year.classified_balance_sheet is False


class TestBalancePresentation:
    """A balance sheet without current and non-current totals told from a missing line."""

    YEAR = TestLinesOfTheRatios.YEAR

    def year(self, **facts):
        return TestLinesOfTheRatios().year(**facts)

    @pytest.mark.parametrize(
        "concept",
        ["AssetsCurrent", "LiabilitiesCurrent", "AssetsNoncurrent", "LiabilitiesNoncurrent"],
    )
    def test_one_total_of_the_presentation_is_enough(self, concept):
        year = self.year(Assets=(None, 5000), **{concept: (None, 100)})
        assert year.classified_balance_sheet is True

    def test_a_non_current_total_alone_is_not_a_current_line(self):
        year = self.year(Assets=(None, 5000), AssetsNoncurrent=(None, 3000))
        assert year.classified_balance_sheet is True
        assert year.value("total_current_assets") is None  # not published, never computed

    @pytest.mark.parametrize("name", list(COMPANIES))
    def test_the_presentation_of_the_real_answers(self, name):
        latest = next(iter(years(name).values()))
        assert latest.classified_balance_sheet is EXPECTED[name]["classified_balance_sheet"]

    def test_total_assets_without_any_current_total(self):
        assert self.year(Assets=(None, 5000)).classified_balance_sheet is False

    def test_no_balance_sheet(self):
        assert self.year().classified_balance_sheet is None

    def test_a_total_at_another_date_does_not_count(self):
        answer = us_gaap_answer(Revenues=(self.YEAR, 1000), Assets=(None, 5000))
        current = {"end": "2024-12-31", "val": 100, "accn": "0000000001-26-000001"}
        current |= {"form": "10-K", "filed": "2026-02-20", "fy": 2025, "fp": "FY"}
        answer["facts"]["us-gaap"]["AssetsCurrent"] = {"units": {"USD": [current]}}
        (year,) = annual_statements(facts_to_rows("1", answer))
        assert year.classified_balance_sheet is False

    def test_the_totals_of_the_presentation_are_kept_from_the_sec(self):
        rows = facts_to_rows(
            "1",
            us_gaap_answer(
                Revenues=(self.YEAR, 1000), AssetsNoncurrent=(None, 3000), Unmapped=(None, 1)
            ),
        )
        assert {row.concept for row in rows} == {"Revenues", "AssetsNoncurrent"}

    def test_the_concepts_of_the_presentation(self):
        assert {
            ("ifrs-full", "NoncurrentAssets"),
            ("ifrs-full", "NoncurrentLiabilities"),
            ("us-gaap", "AssetsNoncurrent"),
            ("us-gaap", "LiabilitiesNoncurrent"),
            *COLUMNS_BY_NAME["total_current_assets"].concepts,
            *COLUMNS_BY_NAME["total_current_liabilities"].concepts,
        } == BALANCE_PRESENTATION_CONCEPTS
        assert BALANCE_PRESENTATION_CONCEPTS <= MAPPED_CONCEPTS


class TestCompanyFacts:
    async def test_read_by_cik_with_the_user_agent_of_the_instance(self, fake_network, monkeypatch):
        monkeypatch.setenv("SEC_EDGAR_EMAIL", "pierre@example.org")
        fake_network.get(
            "/api/xbrl/companyfacts/CIK0000320193.json",
            httpx.Response(200, text=(FIXTURES / "companyfacts_aapl.json").read_text()),
        )

        answer = await SECEdgarProvider().company_facts("320193")

        assert answer["entityName"] == "Apple Inc."
        request = fake_network.requests[0]
        assert str(request.url) == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
        assert request.headers["User-Agent"] == "Fonrex pierre@example.org"

    async def test_an_unknown_cik_gives_no_answer(self, fake_network):
        fake_network.get(
            "/api/xbrl/companyfacts/",
            httpx.Response(404, text=(FIXTURES / "error_unknown_cik.xml").read_text()),
        )
        assert await SECEdgarProvider().company_facts("0000000001") is None
