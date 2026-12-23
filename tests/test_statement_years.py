"""Each line of a fiscal year with its source: the filings first, then Yahoo.

Yahoo's statements are stored the way the enrichment stores them (three rows per fiscal
year, each filling its own columns) and read through ``fiscal_years()`` (rule 18); the
filings are real ones of the fixtures when a case exists there.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_esef_statements import AIRBUS, BNP, PERNOD, TOTAL, years_of_real_filings
from test_xbrl_mapping import years as sec_years

from financials.fiscal_years import FISCAL_YEAR_FIELDS, fiscal_years
from financials.statement_years import (
    ESEF,
    SEC,
    YAHOO,
    merge_years,
    previous_of,
)
from financials.statement_years_reader import FINANCIAL_SECTORS, StatementYears
from financials.xbrl_mapping import Figure, FiscalYear
from ratios.inputs import ConceptChange, YearInputs


def stored(statement_type, end, currency="USD", **figures):
    """A row of ``financial_statements`` as the enrichment writes it."""
    return SimpleNamespace(
        statement_type=statement_type,
        period_end=end,
        **{
            name: figures.get(name, currency if name == "currency" else None)
            for name in FISCAL_YEAR_FIELDS
            if name != "period_end"
        },
    )


def filing_year(end, currency="USD", classified=True, **figures) -> FiscalYear:
    """A fiscal year of the SEC: ``figures`` are ``(value, concept)`` pairs."""
    return FiscalYear(
        end,
        currency,
        {
            name: Figure(Decimal(str(value)), "us-gaap", concept, currency, "x", "10-K", end)
            for name, (value, concept) in figures.items()
        },
        classified_balance_sheet=classified,
    )


END = date(2025, 12, 31)


def test_a_year_of_yahoo_alone_takes_its_lines_from_its_three_rows():
    rows = [
        stored("income", END, revenue=Decimal(900), interest_expense=Decimal(-12)),
        stored("balance", END, total_assets=Decimal(1500), total_current_assets=Decimal(400)),
        stored("cashflow", END, capex=Decimal(-80), ebitda=Decimal(999)),
    ]
    (year,) = merge_years([], None, fiscal_years(rows))
    assert year.primary_source == YAHOO
    assert {name: line.value for name, line in year.lines.items()} == {
        "revenue": 900,
        "interest_expense": 12,  # positive whatever the sign Yahoo gives
        "total_assets": 1500,
        "total_current_assets": 400,
        "capex": 80,
    }
    assert {line.source for line in year.lines.values()} == {YAHOO}
    assert year.classified_balance_sheet is True


def test_yahoo_computed_columns_are_never_lines():
    rows = [
        stored(
            "income",
            END,
            ebitda=Decimal(1),
            ebit=Decimal(2),
        ),
        stored("balance", END, net_debt=Decimal(3)),
        stored("cashflow", END, free_cashflow=Decimal(4)),
    ]
    (year,) = merge_years([], None, fiscal_years(rows))
    assert year.lines == {}


def test_the_filing_comes_first_and_yahoo_fills_what_it_lacks_for_the_same_year():
    filing = [filing_year(END, revenue=(1000, "Revenues"), capex=(70, "PaymentsToAcquirePPE"))]
    rows = [
        stored("income", END, revenue=Decimal(990)),
        stored("balance", END, total_debt=Decimal(300)),
        stored("cashflow", END, capex=Decimal(-71)),
    ]
    (year,) = merge_years(filing, SEC, fiscal_years(rows))
    assert year.primary_source == SEC
    assert (year.lines["revenue"].value, year.lines["revenue"].source) == (1000, SEC)
    assert year.lines["revenue"].concept == "Revenues"
    assert (year.lines["capex"].value, year.lines["capex"].source) == (70, SEC)
    assert (year.lines["total_debt"].value, year.lines["total_debt"].source) == (300, YAHOO)


def test_a_fiscal_year_of_52_or_53_weeks_is_matched_within_a_few_days():
    filing = [filing_year(date(2025, 9, 27), revenue=(1000, "Revenues"))]
    rows = [stored("balance", date(2025, 9, 30), total_debt=Decimal(300))]
    (year,) = merge_years(filing, SEC, fiscal_years(rows))
    assert year.lines["total_debt"].source == YAHOO


def test_yahoo_in_another_currency_lends_nothing_and_says_why():
    filing = [filing_year(END, currency="EUR", revenue=(1000, "Revenue"))]
    rows = [stored("balance", END, currency="USD", total_debt=Decimal(300))]
    (year,) = merge_years(filing, ESEF, fiscal_years(rows))
    assert "total_debt" not in year.lines
    assert year.warnings == (
        "Yahoo's statements of this fiscal year are in USD, not EUR: no line taken from them",
    )


def test_a_yahoo_year_without_currency_is_not_read():
    rows = [stored("income", END, currency=None, revenue=Decimal(900))]
    assert merge_years([], None, fiscal_years(rows)) == []


def test_years_of_both_stores_are_listed_most_recent_first():
    filing = [filing_year(END, revenue=(1000, "Revenues"))]
    rows = [stored("income", date(2023, 12, 31), revenue=Decimal(800))]
    years = merge_years(filing, SEC, fiscal_years(rows))
    assert [(year.period_end, year.primary_source) for year in years] == [
        (END, SEC),
        (date(2023, 12, 31), YAHOO),
    ]


def test_the_income_before_tax_of_airbus_is_derived_and_flagged():
    """Airbus tags no income before tax (D4): net income + tax, from its filing."""
    airbus = years_of_real_filings(AIRBUS)
    filing = [airbus[end] for end in sorted(airbus, reverse=True)]
    year = merge_years(filing, ESEF, [])[0]
    line = year.lines["income_before_tax"]
    assert line.derived
    assert line.source == ESEF
    assert line.value == Decimal("5221000000") + Decimal("1390000000")


def latest(filing: dict, source: str):
    """The latest fiscal year of real filings, merged without Yahoo."""
    return merge_years([filing[end] for end in sorted(filing, reverse=True)], source, [])[0]


class TestDerivedFromComponents:
    """D9, D10, D18: figures derived from the published parts, on real filings (values as
    filed, read in the JSON of the fixtures)."""

    def test_the_total_debt_of_apple_is_its_debt_paper_and_operating_leases(self):
        year = latest(sec_years("companyfacts_aapl.json"), SEC)
        line = year.lines["total_debt"]
        assert line.derived and line.source == SEC
        assert line.concept == "LongTermDebt + CommercialPaper + OperatingLeaseLiability"
        assert line.value == Decimal("90678000000") + Decimal("7979000000") + Decimal("12490000000")

    def test_the_total_debt_of_sap_is_its_borrowings_and_leases(self):
        line = latest(sec_years("companyfacts_sap.json"), SEC).lines["total_debt"]
        assert (line.value, line.concept) == (
            Decimal("6150000000") + Decimal("1684000000"),
            "Borrowings + LeaseLiabilities",
        )

    def test_the_total_debt_of_totalenergies_is_its_current_and_long_term_borrowings(self):
        line = latest(years_of_real_filings(TOTAL), ESEF).lines["total_debt"]
        assert line.value == Decimal("48995000000") + Decimal("12038000000")
        assert line.concept == (
            "LongtermBorrowings + CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"
        )

    def test_leases_without_borrowings_are_no_total_debt(self):
        # Pernod Ricard tags its bonds, not its borrowings: no total debt, not its leases.
        assert "total_debt" not in latest(years_of_real_filings(PERNOD), ESEF).lines

    def test_a_part_not_tagged_next_to_the_non_current_debt_counts_as_zero(self):
        filing = [
            filing_year(
                END,
                noncurrent_borrowings=(800, "LongTermDebtNoncurrent"),
                current_long_term_debt=(50, "LongTermDebtCurrent"),
            )
        ]
        line = merge_years(filing, SEC, [])[0].lines["total_debt"]
        assert (line.value, line.concept) == (850, "LongTermDebtNoncurrent + LongTermDebtCurrent")

    def test_both_parts_of_the_leases_are_summed_without_their_total(self):
        filing = [
            filing_year(
                END,
                borrowings=(900, "DebtLongtermAndShorttermCombinedAmount"),
                current_lease_liabilities=(20, "OperatingLeaseLiabilityCurrent"),
                noncurrent_lease_liabilities=(80, "OperatingLeaseLiabilityNoncurrent"),
            )
        ]
        line = merge_years(filing, SEC, [])[0].lines["total_debt"]
        assert line.value == 1000
        assert line.concept == (
            "DebtLongtermAndShorttermCombinedAmount + OperatingLeaseLiabilityCurrent"
            " + OperatingLeaseLiabilityNoncurrent"
        )

    def test_one_part_of_the_leases_alone_gives_no_total_debt(self):
        """The total of the leases is then unknown: a partial sum would understate the debt."""
        for part, concept in (
            ("current_lease_liabilities", "OperatingLeaseLiabilityCurrent"),
            ("noncurrent_lease_liabilities", "OperatingLeaseLiabilityNoncurrent"),
        ):
            filing = [
                filing_year(
                    END,
                    borrowings=(900, "DebtLongtermAndShorttermCombinedAmount"),
                    **{part: (80, concept)},
                )
            ]
            assert "total_debt" not in merge_years(filing, SEC, [])[0].lines, part

    def test_no_lease_tagged_gives_the_borrowings_alone(self):
        filing = [filing_year(END, borrowings=(900, "DebtLongtermAndShorttermCombinedAmount"))]
        assert merge_years(filing, SEC, [])[0].lines["total_debt"].value == 900

    def test_the_total_debt_yahoo_gives_for_the_year_comes_first(self):
        filing = [filing_year(END, borrowings=(900, "DebtLongtermAndShorttermCombinedAmount"))]
        rows = [stored("balance", END, total_debt=Decimal(1000))]
        line = merge_years(filing, SEC, fiscal_years(rows))[0].lines["total_debt"]
        assert (line.value, line.source, line.derived) == (1000, YAHOO, False)

    def test_the_liabilities_of_pernod_and_totalenergies_are_derived(self):
        pernod = latest(years_of_real_filings(PERNOD), ESEF).lines["total_liabilities"]
        assert pernod.derived and pernod.concept == "EquityAndLiabilities - Equity"
        assert pernod.value == Decimal("37080000000") - Decimal("16226000000")
        total = latest(years_of_real_filings(TOTAL), ESEF).lines["total_liabilities"]
        assert total.value == Decimal("291055000000") - Decimal("117523000000")

    def test_the_derived_liabilities_match_those_tagged(self):
        """Where the total is tagged, the formula finds it (SAP: within one million)."""
        cases = [
            sec_years("companyfacts_aapl.json"),
            sec_years("companyfacts_jpm.json"),
            sec_years("companyfacts_nvs.json"),
            years_of_real_filings(AIRBUS),
            years_of_real_filings(BNP),
        ]
        for filing in cases:
            year = filing[max(filing)]
            tagged = year.value("total_liabilities")
            del year.figures["total_liabilities"]
            source = SEC if year.figures["total_assets"].taxonomy == "us-gaap" else ESEF
            (merged,) = merge_years([year], source, [])
            assert merged.lines["total_liabilities"].value == tagged, year.period_end
        sap = sec_years("companyfacts_sap.json")[date(2025, 12, 31)]
        tagged = sap.value("total_liabilities")
        del sap.figures["total_liabilities"]
        assert merge_years([sap], SEC, [])[0].lines["total_liabilities"].value - tagged == (
            Decimal("1000000")
        )

    def test_the_temporary_equity_is_left_out_of_the_liabilities(self):
        filing = [
            filing_year(
                END,
                equity_and_liabilities=(1000, "LiabilitiesAndStockholdersEquity"),
                total_equity=(300, "StockholdersEquity"),
                minority_interest=(20, "MinorityInterest"),
                temporary_equity=(50, "TemporaryEquityCarryingAmountAttributableToParent"),
            )
        ]
        line = merge_years(filing, SEC, [])[0].lines["total_liabilities"]
        assert line.value == 1000 - 300 - 20 - 50
        assert line.concept == (
            "LiabilitiesAndStockholdersEquity - StockholdersEquity - MinorityInterest"
            " - TemporaryEquityCarryingAmountAttributableToParent"
        )

    def test_the_sga_of_airbus_is_its_selling_and_administrative_expenses(self):
        line = latest(years_of_real_filings(AIRBUS), ESEF).lines["sga_expense"]
        assert (line.value, line.concept, line.derived) == (
            Decimal("856000000") + Decimal("1722000000"),
            "SellingExpense + AdministrativeExpense",
            True,
        )

    def test_never_the_administrative_expenses_alone(self):
        # SAP tags its administrative expenses, not its selling expenses (D14).
        assert "sga_expense" not in latest(sec_years("companyfacts_sap.json"), SEC).lines

    @pytest.mark.parametrize(("lei", "dividend"), [(AIRBUS, "3.2"), (PERNOD, "4.7")])
    def test_the_dividend_proposed_for_the_year_is_a_line(self, lei, dividend):
        line = latest(years_of_real_filings(lei), ESEF).lines["dividend_per_share"]
        assert (line.value, line.derived) == (Decimal(dividend), False)
        assert line.concept.startswith("DividendsProposedOrDeclaredBefore")

    def test_a_dividend_in_another_currency_than_the_statements_is_no_line(self):
        # TotalEnergies: 3.4 euros a share, its statements and EPS in US dollars.
        year = latest(years_of_real_filings(TOTAL), ESEF)
        assert year.currency == "USD"
        assert "dividend_per_share" not in year.lines

    def test_the_minority_interests_are_a_line(self):
        line = latest(years_of_real_filings(TOTAL), ESEF).lines["minority_interest"]
        assert (line.value, line.concept, line.derived) == (
            Decimal("2640000000"),
            "NoncontrollingInterests",
            False,
        )

    def test_the_parts_are_not_lines(self):
        year = latest(sec_years("companyfacts_aapl.json"), SEC)
        assert not {"borrowings", "lease_liabilities", "selling_expense"} & set(year.lines)


def test_a_derived_figure_never_mixes_two_sources():
    filing = [filing_year(END, net_income=(100, "NetIncomeLoss"))]
    rows = [stored("income", END, tax_provision=Decimal(25))]
    (year,) = merge_years(filing, SEC, fiscal_years(rows))
    assert "income_before_tax" not in year.lines


def test_a_line_read_from_another_concept_than_the_year_before_is_named():
    before = filing_year(date(2023, 12, 31), ppe_net=(100, "PropertyPlantAndEquipment"))
    after = filing_year(
        date(2024, 12, 31), ppe_net=(130, "PropertyPlantAndEquipmentIncludingRightofuseAssets")
    )
    years = merge_years([after, before], ESEF, [])
    assert years[0].concept_changes == {
        "ppe_net": ConceptChange(
            "PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIncludingRightofuseAssets"
        )
    }


def test_years_that_do_not_follow_each_other_are_not_compared():
    """Airbus's fixtures hold 2020, 2021, 2024 and 2025: 2021 is not the year before 2024."""
    airbus = years_of_real_filings(AIRBUS)
    years = merge_years([airbus[end] for end in sorted(airbus, reverse=True)], ESEF, [])
    assert [year.period_end.year for year in years] == [2025, 2024, 2021, 2020]
    assert years[1].concept_changes == {}  # 2024 against 2021: another concept, not compared
    assert previous_of(years, 0) is years[1]
    assert previous_of(years, 1) is None
    assert previous_of(years, 2) is years[3]
    assert previous_of(years, 3) is None


def test_a_bank_has_no_current_lines_and_an_unclassified_balance_sheet():
    jpmorgan = sec_years("companyfacts_jpm.json")
    years = merge_years([jpmorgan[end] for end in sorted(jpmorgan, reverse=True)], SEC, [])
    assert years[0].classified_balance_sheet is False
    assert "total_current_assets" not in years[0].lines
    assert "total_current_liabilities" not in years[0].lines


def test_a_year_becomes_the_inputs_of_the_engines():
    (year,) = merge_years([filing_year(END, revenue=(1000, "Revenues"))], SEC, [])
    inputs = year.inputs(financial_company=True)
    assert isinstance(inputs, YearInputs)
    assert (inputs.period_end, inputs.currency, inputs.financial_company) == (END, "USD", True)
    assert inputs.value("revenue") == 1000


# ── Reading the three stores ──────────────────────────────────────────────────


class FakeFilings:
    def __init__(self, status, years=(), reason=None):
        self.load = SimpleNamespace(status=status, reason=reason)
        self.years = list(years)
        self.calls = []

    async def annual(self, asset_id, *, refresh=True):
        self.calls.append((asset_id, refresh))
        return self.load, self.years


def reader(sec=None, esef=None, rows=(), sector=None) -> StatementYears:
    statements = StatementYears(session_factory=None, sec=sec, esef=esef)

    async def yahoo_rows(asset_id):
        return list(rows)

    async def is_financial(asset_id):
        return sector in FINANCIAL_SECTORS

    statements._yahoo_rows = yahoo_rows
    statements._is_financial = is_financial
    return statements


async def test_the_sec_first_and_only_what_is_stored():
    sec = FakeFilings("fresh", [filing_year(END, revenue=(1000, "Revenues"))])
    esef = FakeFilings("fresh", [filing_year(END, currency="EUR", revenue=(900, "Revenue"))])
    read = await reader(sec, esef).read(7, "AAPL")
    assert read.filing_source == SEC
    assert read.years[0].lines["revenue"].value == 1000
    assert sec.calls == [(7, False)]  # never asks the SEC itself
    assert esef.calls == []


async def test_the_esef_when_the_company_files_nothing_with_the_sec():
    sec = FakeFilings("no_cik", reason="no US listing")
    esef = FakeFilings("fresh", [filing_year(END, currency="EUR", revenue=(900, "Revenue"))])
    read = await reader(sec, esef).read(7, "AIR.PA")
    assert (read.filing_source, read.warnings) == (ESEF, [])


async def test_a_filer_never_read_is_said_with_the_call_that_reads_it():
    sec = FakeFilings("failed", reason="never read from the SEC")
    rows = [stored("income", END, revenue=Decimal(900))]
    read = await reader(sec, None, rows).read(7, "MSFT")
    assert read.filing_source is None
    assert read.years[0].primary_source == YAHOO
    assert read.warnings == [
        "No SEC statements stored (never read from the SEC): read them with POST /sec/MSFT/refresh"
    ]


async def test_a_bank_is_a_financial_company():
    read = await reader(sector="Financial Services").read(7, "BNP.PA")
    assert read.financial_company
    assert not (await reader(sector="Industrials").read(7, "AIR.PA")).financial_company
