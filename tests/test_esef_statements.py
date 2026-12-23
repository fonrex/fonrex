"""``financials/esef_statements.py`` without database: the choices made before any query.

Storing the filings and their values, and reading the annual statements back, are
tested on PostgreSQL (``tests/test_timescale_integration.py``) with the real filings of
``tests/fixtures/esef/``. No test reaches GLEIF or filings.xbrl.org.
"""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from financials.esef_lei import LeiResolution
from financials.esef_statements import (
    ESEF_FORM,
    MISSING,
    READ,
    REFUSED,
    EsefLoad,
    EsefStatements,
    StoredFiling,
    fact_row,
    filings_to_read,
    is_annual,
    report_end_of,
)
from financials.providers.esef import parse_filings, parse_xbrl_json
from financials.xbrl_mapping import (
    COLUMNS_BY_NAME,
    IFRS,
    MAPPED_CONCEPTS,
    FactRow,
    annual_statements,
)

FIXTURES = Path(__file__).parent / "fixtures" / "esef"
TOTAL = "529900S21EQ1BO4ESM68"
BNP = "R0MUWSFPU8MPRO8K5P83"


def filings(key: str, lei: str):
    return list(
        parse_filings(json.loads((FIXTURES / f"{key}_filings.json").read_text()), lei).filings
    )


def service(resolution=LeiResolution(None, "The instrument has no ISIN"), **options):
    resolver, provider = MagicMock(), MagicMock()
    resolver.resolve = AsyncMock(return_value=resolution)
    provider.filings = AsyncMock()
    provider.report = AsyncMock()
    return EsefStatements(None, provider, resolver, **options), provider, resolver


class TestFilingsToRead:
    def test_one_filing_per_period_the_one_processed_last(self):
        chosen = filings_to_read(filings("total", TOTAL), {})
        # One per language in the index: the French ones were processed last.
        assert [f.fxo_id for f in chosen] == [
            f"{TOTAL}-{year}-12-31-ESEF-FR-0" for year in (2022, 2023, 2024, 2025)
        ]

    def test_the_second_version_of_a_filing(self):
        chosen = [f.fxo_id[21:] for f in filings_to_read(filings("bnp", BNP), {})]
        assert chosen == [
            "2021-12-31-ESEF-FR-0",
            "2022-12-31-ESEF-FR-1",
            "2023-12-31-ESEF-FR-1",
            "2024-12-31-ESEF-FR-1",
            "2025-12-31-ESEF-FR-1",
        ]

    def test_a_filing_read_is_not_read_again(self):
        listed = filings("total", TOTAL)
        stored = {
            f.fxo_id: StoredFiling(f.fxo_id, f.sha256, status)
            for f, status in zip(
                listed, [READ, REFUSED, MISSING, READ, READ, READ, READ, READ], strict=True
            )
        }
        assert filings_to_read(listed, stored) == []

    def test_a_filing_listed_but_never_read_is_read(self):
        listed = filings("total", TOTAL)
        stored = {f.fxo_id: StoredFiling(f.fxo_id, f.sha256, None) for f in listed}
        assert len(filings_to_read(listed, stored)) == 4

    def test_a_filing_whose_file_changed_is_read_again(self):
        listed = filings("total", TOTAL)
        stored = {f.fxo_id: StoredFiling(f.fxo_id, f.sha256, READ) for f in listed}
        changed = f"{TOTAL}-2024-12-31-ESEF-FR-0"
        stored[changed] = StoredFiling(changed, "an older file", READ)
        assert [f.fxo_id for f in filings_to_read(listed, stored)] == [changed]

    def test_force_reads_every_period_again(self):
        listed = filings("total", TOTAL)
        stored = {f.fxo_id: StoredFiling(f.fxo_id, f.sha256, READ) for f in listed}
        assert len(filings_to_read(listed, stored, force=True)) == 4

    def test_a_filing_without_date_of_processing_or_period(self):
        listed = filings("total", TOTAL)
        undated = [replace(f, processed=None, listed_period_end=None) for f in listed[:2]]
        # Without period, each filing is its own period; without date, the name decides.
        assert [f.fxo_id for f in filings_to_read(undated, {})] == sorted(f.fxo_id for f in undated)


class TestAnnualFacts:
    @pytest.mark.parametrize(
        ("days", "annual"), [(0, True), (365, True), (366, True), (181, False), (90, False)]
    )
    def test_what_makes_the_annual_statements(self, days, annual):
        assert is_annual(days) is annual

    def test_a_stored_value_as_the_mapping_reads_it(self):
        stored = SimpleNamespace(
            lei=TOTAL,
            taxonomy="ifrs-full",
            concept="RevenueFromContractsWithCustomers",
            unit="USD",
            period_end=date(2025, 12, 31),
            duration_days=365,
            period_start=date(2025, 1, 1),
            value=Decimal("201196000000"),
            fxo_id=f"{TOTAL}-2025-12-31-ESEF-FR-0",
            report_end=date(2025, 12, 31),
        )
        row = fact_row(stored)
        assert (row.cik, row.accession, row.form, row.filed) == (
            TOTAL,
            stored.fxo_id,
            ESEF_FORM,
            date(2025, 12, 31),
        )
        assert row.key == (
            "ifrs-full",
            "RevenueFromContractsWithCustomers",
            "USD",
            stored.period_end,
            365,
        )


class TestMapping:
    @pytest.mark.parametrize(
        ("column", "concepts"),
        [
            ("revenue", ("Revenue", "RevenueFromContractsWithCustomers", "RevenueFromSaleOfGoods")),
            ("net_income", ("ProfitLossAttributableToOwnersOfParent", "ProfitLoss")),
            ("total_equity", ("EquityAttributableToOwnersOfParent", "Equity")),
        ],
    )
    def test_the_ifrs_concepts_of_european_filings(self, column, concepts):
        ifrs = tuple(c for t, c in COLUMNS_BY_NAME[column].concepts if t == IFRS)
        # The share of the owners of the parent first: the group total only without it.
        assert ifrs == concepts


def rows_of_real_filing(path: Path, lei: str) -> list[FactRow]:
    """Every fact of a real filing kept in the fixtures, as a row of the mapping.

    The true period of the filing (``report_end``) stands for its date of filing.
    """
    report = parse_xbrl_json(path.read_text(encoding="utf-8"), lei, path.stem)
    end = report_end_of(report)
    return [
        FactRow(
            lei,
            fact.prefix,
            fact.name,
            fact.unit,
            fact.period_end,
            fact.duration_days,
            fact.period_start,
            fact.value,
            path.stem,
            ESEF_FORM,
            None,
            None,
            end,
            None,
        )
        for fact in report.facts
    ]


def years_of_real_filings(lei: str) -> dict:
    """The fiscal years of the two real filings of a company kept in the fixtures.

    The facts are read as ``EsefStatements.stored_rows`` gives them: the concepts Fonrex
    reads, for a fiscal year or at a date, never a half-year or a quarter.
    """
    rows = [
        row
        for path in sorted(FIXTURES.glob(f"{lei}-*-ESEF-*.json"))
        for row in rows_of_real_filing(path, lei)
        if is_annual(row.duration_days) and (row.taxonomy, row.concept) in MAPPED_CONCEPTS
    ]
    return {year.period_end: year for year in annual_statements(rows)}


AIRBUS = "MINO79WLOO247M1IL051"
PERNOD = "52990097YFPX9J0H5D87"
NOVO = "549300DAQ1CVT6CXN342"
NEW_LINES = (
    "total_current_assets",
    "total_current_liabilities",
    "ppe_net",
    "accounts_payable",
    "income_before_tax",
)


class TestNewLinesOfRealFilings:
    """The lines added for the ratios and scores (issue #70, phase 3), read from real filings."""

    @pytest.mark.parametrize(
        ("lei", "end", "expected"),
        [
            (
                TOTAL,
                date(2025, 12, 31),
                ("89469000000", "92563000000", "114694000000", "38065000000", None),
            ),
            (
                NOVO,
                date(2020, 12, 31),
                ("65809000000", "70273000000", "50269000000", "5717000000", "53130000000"),
            ),
            (
                AIRBUS,
                date(2025, 12, 31),
                ("73584000000", "63429000000", "20893000000", "15878000000", None),
            ),
        ],
    )
    def test_the_lines_of_each_company(self, lei, end, expected):
        year = years_of_real_filings(lei)[end]
        wanted = tuple(None if value is None else Decimal(value) for value in expected)
        assert tuple(year.value(column) for column in NEW_LINES) == wanted

    def test_the_total_of_the_current_assets_first(self):
        year = years_of_real_filings(TOTAL)[date(2025, 12, 31)]
        assert year.figures["total_current_assets"].concept == "CurrentAssets"
        assert year.figures["total_current_liabilities"].concept == "CurrentLiabilities"

    def test_without_total_the_current_assets_other_than_held_for_sale(self):
        # Airbus tags only the current assets and liabilities not held for sale.
        figures = years_of_real_filings(AIRBUS)[date(2025, 12, 31)].figures
        assert figures["total_current_assets"].concept.startswith("CurrentAssetsOtherThan")
        assert figures["total_current_liabilities"].concept.startswith(
            "CurrentLiabilitiesOtherThan"
        )

    def test_ppe_with_the_right_of_use_assets_only_without_the_net_total(self):
        years = years_of_real_filings(AIRBUS)
        assert years[date(2021, 12, 31)].figures["ppe_net"].concept == "PropertyPlantAndEquipment"
        assert years[date(2025, 12, 31)].figures["ppe_net"].concept == (
            "PropertyPlantAndEquipmentIncludingRightofuseAssets"
        )

    def test_payables_to_suppliers_first_then_trade_and_other_payables(self):
        years = years_of_real_filings(PERNOD)
        # Pernod Ricard tagged its trade and other payables until 2021, its payables to
        # suppliers since.
        old, new = years[date(2021, 6, 30)], years[date(2025, 6, 30)]
        assert (old.figures["accounts_payable"].concept, old.value("accounts_payable")) == (
            "TradeAndOtherCurrentPayables",
            Decimal("2337000000"),
        )
        assert (new.figures["accounts_payable"].concept, new.value("accounts_payable")) == (
            "TradeAndOtherCurrentPayablesToTradeSuppliers",
            Decimal("2711000000"),
        )

    def test_a_bank_has_no_current_assets_nor_liabilities(self):
        year = years_of_real_filings(BNP)[date(2025, 12, 31)]
        assert year.value("total_assets") == Decimal("2792981000000")
        for column in ("total_current_assets", "total_current_liabilities", "accounts_payable"):
            assert year.value(column) is None, column  # never zero
        assert year.value("income_before_tax") == Decimal("17065000000")

    def test_a_bank_has_an_unclassified_balance_sheet(self):
        # No current asset or liability is missing: BNP Paribas presents by liquidity.
        for year in years_of_real_filings(BNP).values():
            assert year.classified_balance_sheet is False, year.period_end

    @pytest.mark.parametrize(
        ("lei", "end"),
        [
            (TOTAL, date(2025, 12, 31)),
            # Airbus and Pernod Ricard tag only the current totals other than held for sale.
            (AIRBUS, date(2025, 12, 31)),
            (PERNOD, date(2025, 6, 30)),
        ],
    )
    def test_a_balance_sheet_presented_as_current_and_non_current(self, lei, end):
        assert years_of_real_filings(lei)[end].classified_balance_sheet is True

    def test_a_year_without_balance_sheet(self):
        # The oldest year of Novo Nordisk comes from the comparative income statement
        # of its 2020 report, which holds the balance sheets of 2019 and 2020 only.
        year = years_of_real_filings(NOVO)[date(2018, 12, 31)]
        assert year.value("total_assets") is None
        assert year.classified_balance_sheet is None

    def test_an_income_before_tax_not_tagged_is_not_computed(self):
        # Airbus, TotalEnergies and Pernod Ricard tag the profit and the tax, not
        # their sum: the mapping reads published facts only.
        for lei, end in ((AIRBUS, date(2025, 12, 31)), (PERNOD, date(2025, 6, 30))):
            year = years_of_real_filings(lei)[end]
            assert year.value("net_income") is not None
            assert year.value("tax_provision") is not None
            assert year.value("income_before_tax") is None


class TestIfrsConceptsOfExistingColumns:
    """The depreciation and the receivables most IFRS filers tag, read from real filings.

    The values are those of ``expected.json``, read straight from the facts.
    """

    @pytest.mark.parametrize(
        ("lei", "end", "value"),
        [
            (AIRBUS, date(2025, 12, 31), "3133000000"),
            (PERNOD, date(2025, 6, 30), "422000000"),
            (BNP, date(2025, 12, 31), "8055000000"),
        ],
    )
    def test_the_depreciation_of_the_cash_flow_statement(self, lei, end, value):
        figure = years_of_real_filings(lei)[end].figures["depreciation_amortization"]
        assert (figure.concept, figure.value) == (
            "AdjustmentsForDepreciationAndAmortisationExpense",
            Decimal(value),
        )

    def test_never_the_depreciation_with_the_impairment_losses(self):
        # TotalEnergies and Novo Nordisk tag only the adjustment that adds the
        # impairment losses: a figure of another scope, left out.
        for lei, end in ((TOTAL, date(2025, 12, 31)), (NOVO, date(2020, 12, 31))):
            assert years_of_real_filings(lei)[end].value("depreciation_amortization") is None

    @pytest.mark.parametrize(
        ("lei", "end", "value"),
        [
            (TOTAL, date(2025, 12, 31), "18559000000"),
            (NOVO, date(2020, 12, 31), "27734000000"),
            (AIRBUS, date(2025, 12, 31), "5454000000"),
        ],
    )
    def test_the_trade_receivables(self, lei, end, value):
        figure = years_of_real_filings(lei)[end].figures["accounts_receivable"]
        assert (figure.concept, figure.value) == ("CurrentTradeReceivables", Decimal(value))

    def test_a_half_year_is_never_a_fiscal_year(self):
        # Every fact of the half-year report of Novo Nordisk, unfiltered: its revenue
        # covers 91 and 181 days, so no fiscal year ends at 2026-06-30 nor 2025-06-30.
        path = FIXTURES / f"{NOVO}-2026-06-30-ESEF-DK-0.json"
        assert annual_statements(rows_of_real_filing(path, NOVO)) == []

    def test_the_trade_and_other_receivables_without_the_trade_ones(self):
        figure = years_of_real_filings(PERNOD)[date(2025, 6, 30)].figures["accounts_receivable"]
        assert (figure.concept, figure.value) == (
            "TradeAndOtherCurrentReceivables",
            Decimal("1484000000"),
        )

    def test_a_bank_has_no_trade_receivables(self):
        assert years_of_real_filings(BNP)[date(2025, 12, 31)].value("accounts_receivable") is None

    def test_the_narrow_lines_first(self):
        receivables = tuple(
            c for t, c in COLUMNS_BY_NAME["accounts_receivable"].concepts if t == IFRS
        )
        depreciation = tuple(
            c for t, c in COLUMNS_BY_NAME["depreciation_amortization"].concepts if t == IFRS
        )
        assert receivables == ("CurrentTradeReceivables", "TradeAndOtherCurrentReceivables")
        assert depreciation == (
            "DepreciationAndAmortisationExpense",
            "AdjustmentsForDepreciationAndAmortisationExpense",
        )


class TestWithoutLei:
    async def test_filings_xbrl_org_is_never_asked(self):
        statements, provider, resolver = service()
        load = await statements.refresh(7)
        assert (load.status, load.lei, load.reason) == (
            "no_lei",
            None,
            "The instrument has no ISIN",
        )
        resolver.resolve.assert_awaited_once_with(7, refresh=False)
        provider.filings.assert_not_awaited()

    async def test_recheck_asks_gleif_again(self):
        statements, _, resolver = service()
        await statements.refresh(7, recheck_lei=True)
        resolver.resolve.assert_awaited_once_with(7, refresh=True)

    async def test_no_fiscal_years_whether_read_or_not(self):
        statements, provider, _ = service()
        assert await statements.annual(7) == (await statements.refresh(7), [])
        load, years = await statements.annual(7, refresh=False)
        assert (load.status, years) == ("no_lei", [])
        provider.filings.assert_not_awaited()


class TestRefreshDelay:
    def test_follows_the_environment(self, monkeypatch):
        monkeypatch.setenv("ESEF_REFRESH_HOURS", "72")
        assert service()[0].refresh_after == timedelta(hours=72)

    def test_an_unusable_value_keeps_a_day(self, monkeypatch):
        monkeypatch.setenv("ESEF_REFRESH_HOURS", "0")
        assert service()[0].refresh_after == timedelta(hours=24)

    def test_a_reading_without_time_zone_is_in_utc(self):
        now = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
        statements = service(now=lambda: now)[0]
        assert statements._is_recent(datetime(2026, 10, 19, 1, 0))
        assert not statements._is_recent(datetime(2026, 10, 18, 1, 0))
        assert not statements._is_recent(None)


class TestScript:
    def test_the_arguments(self):
        from scripts import load_esef

        assert vars(load_esef.parse_arguments([])) == {
            "ticker": None,
            "force": False,
            "recheck_lei": False,
        }
        arguments = load_esef.parse_arguments(
            ["--ticker", "AIR.PA", "TTE.PA", "--force", "--recheck-lei"]
        )
        assert (arguments.ticker, arguments.force, arguments.recheck_lei) == (
            ["AIR.PA", "TTE.PA"],
            True,
            True,
        )

    def test_a_line_per_share(self):
        from scripts import load_esef

        lei = "MINO79WLOO247M1IL051"
        read = EsefLoad(
            "fetched",
            lei,
            "AIRBUS SE",
            None,
            5,
            date(2025, 12, 31),
            532,
            read=(f"{lei}-2021-12-31-ESEF-NL-0", f"{lei}-2025-12-31-ESEF-NL-0"),
            refused={f"{lei}-2023-12-31-ESEF-NL-0": "EsefError: not JSON"},
        )
        assert load_esef.describe("AIR.PA", read) == (
            f"AIR.PA         fetched   {lei}  5 filings, 532 values, last period 2025-12-31"
            f"  (2 read)  (refused: {lei}-2023-12-31-ESEF-NL-0)"
        )
        assert load_esef.describe(
            "SAP.DE", EsefLoad("failed", "529900D6BF99LW9R2E68", reason="down")
        ) == ("SAP.DE         failed    529900D6BF99LW9R2E68  0 filings, nothing stored  (down)")
        assert load_esef.describe(
            "CW8.PA", EsefLoad("no_lei", reason="ETF files no annual report")
        ) == ("CW8.PA         no LEI    ETF files no annual report")


class TestScriptStops:
    async def test_after_errors_in_a_row_the_reading_stops(self, monkeypatch, capsys):
        from scripts import load_esef

        class Resources:
            session_factory = None

            async def close(self):
                pass

        async def shares(session_factory, tickers):
            return [(f"S{number:03d}", number) for number in range(1, 31)]

        async def refresh(self, asset_id, force=False, *, recheck_lei=False):
            if asset_id == 1:
                return EsefLoad("no_lei", reason="An issuer of JP files no ESEF report")
            raise ConnectionError("the database system is in recovery mode")

        monkeypatch.setattr(load_esef.AsyncDatabaseResources, "create", lambda: Resources())
        monkeypatch.setattr(load_esef, "instruments", shares)
        monkeypatch.setattr(load_esef.EsefStatements, "refresh", refresh)

        assert await load_esef.main([]) == 1
        lines = capsys.readouterr().out.splitlines()
        errors = [line for line in lines if " error " in line]
        assert len(errors) == load_esef.ERRORS_IN_A_ROW == 20
        assert errors[-1].startswith("S021           error     ConnectionError:")
        assert lines[-2] == "30 shares: 0 read, 1 without LEI, 20 failed"
        assert lines[-1] == (
            "Stopped at S021: 20 errors in a row. Check the database, then run the script "
            "again: the shares read are not read again."
        )

    async def test_a_reading_between_errors_starts_the_count_again(self, monkeypatch, capsys):
        from scripts import load_esef

        class Resources:
            session_factory = None

            async def close(self):
                pass

        async def shares(session_factory, tickers):
            return [(f"S{number:03d}", number) for number in range(1, 41)]

        async def refresh(self, asset_id, force=False, *, recheck_lei=False):
            if asset_id == 15:
                return EsefLoad("no_lei", reason="no ISIN")
            raise ConnectionError("down")

        monkeypatch.setattr(load_esef.AsyncDatabaseResources, "create", lambda: Resources())
        monkeypatch.setattr(load_esef, "instruments", shares)
        monkeypatch.setattr(load_esef.EsefStatements, "refresh", refresh)

        assert await load_esef.main([]) == 1
        lines = capsys.readouterr().out.splitlines()
        # 14 errors, a share without LEI, then 20 errors: stopped at the 35th share.
        assert lines[-1].startswith("Stopped at S035")


class TestReportEnd:
    """The period of a filing comes from its facts, not from a single late one."""

    def test_a_fact_dated_after_the_closing_is_not_the_period(self):
        from financials.esef_statements import report_end_of
        from financials.providers.esef import parse_xbrl_json

        name = "MINO79WLOO247M1IL051-2025-12-31-ESEF-NL-0"
        report = parse_xbrl_json((FIXTURES / f"{name}.json").read_bytes(), name[:20], name)
        assert report_end_of(report) == date(2025, 12, 31)
        # Shares at the date of the general meeting, tagged at that date.
        late = replace(report.facts[0], period_end=date(2026, 4, 15), duration_days=0)
        report = replace(report, facts=(*report.facts, late))
        assert report.period_ends[0] == date(2026, 4, 15)
        assert report_end_of(report) == date(2025, 12, 31)

    def test_a_filing_of_few_facts_takes_its_latest_date(self):
        from financials.esef_statements import report_end_of
        from financials.providers.esef import parse_xbrl_json

        name = "MINO79WLOO247M1IL051-2025-12-31-ESEF-NL-0"
        report = parse_xbrl_json((FIXTURES / f"{name}.json").read_bytes(), name[:20], name)
        report = replace(report, facts=report.facts[:3])
        assert report_end_of(report) == report.period_ends[0]


class TestEarningsPerShare:
    """AB InBev tagged its 2023 earnings per share 265 for 2.65 (US dollars)."""

    @staticmethod
    def years(eps_by_year, profit=Decimal("6000000000")):
        from financials.xbrl_mapping import Figure, FiscalYear

        def figure(value):
            return Figure(Decimal(value), "ifrs-full", "c", "USD", "f", "ESEF", date(2025, 12, 31))

        result = []
        for year, eps in eps_by_year.items():
            fiscal_year = FiscalYear(date(year, 12, 31), "USD")
            fiscal_year.figures["net_income"] = figure(profit)
            if eps is not None:
                fiscal_year.figures["eps_basic"] = figure(eps)
                fiscal_year.figures["eps_diluted"] = figure(eps)
            result.append(fiscal_year)
        return result

    def test_an_error_of_scale_is_left_out_and_said(self):
        from financials.esef_statements import check_per_share

        years = check_per_share(
            self.years({2025: "3.10", 2024: "2.86", 2023: "265", 2022: "2.98", 2021: "2.65"})
        )
        wrong = next(year for year in years if year.period_end.year == 2023)
        assert "eps_basic" not in wrong.figures and "eps_diluted" not in wrong.figures
        assert wrong.figures["net_income"]
        assert wrong.warnings[0] == (
            "eps_basic 265 left out: its ratio to the net income is 91 times the one of the "
            "other years (an error of scale in the filing)"
        )
        assert all(not year.warnings for year in years if year.period_end.year != 2023)

    def test_years_that_change_much_but_not_in_scale_are_kept(self):
        from financials.esef_statements import check_per_share

        # A loss year, a profit halved, shares bought back: within a factor of 20.
        years = self.years({2025: "4.0", 2024: "-1.5", 2023: "2.0", 2022: "6.0"})
        years[1].figures["net_income"] = (
            years[1]
            .figures["net_income"]
            .__class__(
                Decimal("-2200000000"), "ifrs-full", "c", "USD", "f", "ESEF", date(2025, 12, 31)
            )
        )
        assert all(not year.warnings for year in check_per_share(years))

    def test_a_year_near_break_even_is_not_judged(self):
        from financials.esef_statements import check_per_share

        # 0.0004 a share rounded to the cent: 25 times the ratio of the other years.
        years = self.years({2025: "3.10", 2024: "0.01", 2023: "2.98", 2022: "2.65", 2021: "2.9"})
        years[1].figures["net_income"] = replace(
            years[1].figures["net_income"], value=Decimal("800000")
        )
        checked = check_per_share(years)
        assert all(not year.warnings for year in checked)
        assert checked[1].value("eps_basic") == Decimal("0.01")

    @pytest.mark.parametrize(
        ("dividend", "changes", "kept"),
        [
            ("1.2", {}, True),
            ("1200000000", {}, False),  # the total dividend tagged as an amount a share
            ("120", {}, False),  # pence tagged as pounds
            ("120", {"eps_diluted": None, "shares_basic": "1000000000"}, False),
            ("120", {"eps_diluted": None}, True),  # no number of shares
            ("120", {"total_equity": "-1"}, True),
            ("120", {"total_equity": None}, True),
        ],
    )
    def test_a_dividend_above_the_whole_equity_is_left_out(self, dividend, changes, kept):
        from financials.esef_statements import check_dividend_per_share

        [year] = self.years({2025: "3"})
        sample = year.figures["net_income"]
        lines = {
            "net_income": "3000000000",
            "eps_diluted": "3",
            "total_equity": "20000000000",
            "dividend_per_share": dividend,
        } | changes
        year.figures = {
            name: replace(sample, value=Decimal(value))
            for name, value in lines.items()
            if value is not None
        }
        [checked] = check_dividend_per_share([year])
        assert ("dividend_per_share" in checked.figures) is kept
        assert len(checked.warnings) == (0 if kept else 1)

    def test_too_few_years_to_judge(self):
        from financials.esef_statements import check_per_share

        years = check_per_share(self.years({2025: "3.10", 2024: "265", 2023: "2.98"}))
        assert all("eps_basic" in year.figures for year in years)

    def test_years_without_earnings_per_share_or_profit(self):
        from financials.esef_statements import check_per_share

        years = self.years({2025: "3.1", 2024: None, 2023: "2.9", 2022: "300", 2021: "2.7"})
        del years[4].figures["net_income"]
        checked = check_per_share(years)
        # 2021 has no profit, 2024 no EPS: three ratios only, nothing judged.
        assert all(not year.warnings for year in checked)

    def test_an_even_number_of_other_years(self):
        from financials.esef_statements import check_per_share

        years = check_per_share(
            self.years({2025: "3", 2024: "3.2", 2023: "300", 2022: "2.8", 2021: "3.1", 2020: "2.9"})
        )
        assert [year.period_end.year for year in years if year.warnings] == [2023]

    def test_a_year_without_earnings_per_share_among_others(self):
        from financials.esef_statements import check_per_share

        years = check_per_share(
            self.years({2025: "3", 2024: None, 2023: "300", 2022: "2.8", 2021: "3.1", 2020: "2.9"})
        )
        assert [year.period_end.year for year in years if year.warnings] == [2023]
