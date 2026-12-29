"""
Unit tests of YFinanceEnricher.
Uses yfinance mocks and in-memory SQLite.
"""

import asyncio
import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, PropertyMock, patch

import httpx
import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

from database.assets import AssetRepository
from database.isin import clean_yahoo_isin
from financials.enrichment.yfinance_enricher import (
    YFinanceEnricher,
    _add_months,
    _load_info,
    _safe_date,
    _StepSkipped,
    _to_decimal,
    _to_int,
    _trend_period_ends,
    profile_metadata,
)
from models import (
    AnalystRatings,
    Asset,
    AssetListing,
    Base,
    EarningsHistory,
    EarningsTrend,
    FinancialStatement,
    FundamentalsHighlights,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_engine():
    """In-memory SQLite shared between threads for the async tests."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


def _make_db_service(engine):
    """A DatabaseService mock returning SQLite sessions."""
    Session = scoped_session(sessionmaker(bind=engine))
    db_service = MagicMock()
    db_service.get_session.side_effect = lambda: Session()
    return db_service, Session


def _make_test_asset(session):
    asset = Asset(id=1, ticker="AIR.PA", name="Airbus SE", isin="NL0000235190")
    session.add(asset)
    session.commit()
    return asset


def _make_mock_ticker():
    """A complete yf.Ticker mock with every property."""
    ticker = MagicMock()

    # .info
    ticker.info = {
        "marketCap": 107400000000,
        "enterpriseValue": 120000000000,
        "trailingPE": 28.4,
        "forwardPE": 24.1,
        "priceToBook": 6.2,
        "priceToSalesTrailing12Months": 1.64,
        "pegRatio": 1.8,
        "enterpriseToEbitda": 18.7,
        "enterpriseToRevenue": 1.83,
        "returnOnEquity": 0.421,
        "returnOnAssets": 0.038,
        "profitMargins": 0.052,
        "operatingMargins": 0.068,
        "grossMargins": 0.15,
        "trailingEps": 4.87,
        "forwardEps": 5.2,
        "bookValue": 25.3,
        "revenuePerShare": 83.4,
        # In percent, as yfinance publishes it: 1.8 dividend for a price of 100.
        "dividendYield": 1.8,
        "dividendRate": 1.80,
        "payoutRatio": 0.37,
        "beta": 1.12,
        "fiftyTwoWeekHigh": 172.40,
        "fiftyTwoWeekLow": 118.30,
        "fiftyDayAverage": 155.0,
        "twoHundredDayAverage": 145.0,
        "sharesOutstanding": 777000000,
        "floatShares": 750000000,
        "heldPercentInsiders": 0.0023,
        "heldPercentInstitutions": 0.612,
    }

    # .income_stmt (annual)
    dates_annual = [pd.Timestamp("2024-12-31"), pd.Timestamp("2023-12-31")]
    income_data = {
        dates_annual[0]: {
            "Total Revenue": 65400000000,
            "Gross Profit": 9800000000,
            "EBITDA": 7450000000,
            "Operating Income": 5200000000,
            "Total Operating Income As Reported": 5200000000,
            "Net Income": 3400000000,
            "Basic EPS": 4.90,
            "Diluted EPS": 4.87,
        },
        dates_annual[1]: {
            "Total Revenue": 55000000000,
            "Gross Profit": 8200000000,
            "EBITDA": 6000000000,
            "Operating Income": 4100000000,
            "Total Operating Income As Reported": 4100000000,
            "Net Income": 2800000000,
            "Basic EPS": 3.60,
            "Diluted EPS": 3.58,
        },
    }
    ticker.income_stmt = pd.DataFrame(income_data)
    ticker.quarterly_income_stmt = pd.DataFrame()  # vide

    # .balance_sheet
    balance_data = {
        dates_annual[0]: {
            "Total Assets": 130000000000,
            "Total Liabilities Net Minority Interest": 110000000000,
            "Total Equity Gross Minority Interest": 20000000000,
            "Total Debt": 25000000000,
            "Cash And Cash Equivalents": 12000000000,
        },
    }
    ticker.balance_sheet = pd.DataFrame(balance_data)
    ticker.quarterly_balance_sheet = pd.DataFrame()

    # .cashflow
    cashflow_data = {
        dates_annual[0]: {
            "Operating Cash Flow": 8000000000,
            "Investing Cash Flow": -3000000000,
            "Financing Cash Flow": -2000000000,
            "Free Cash Flow": 5000000000,
            "Capital Expenditure": -3000000000,
            "Purchase Of PPE": -3000000000,
        },
    }
    ticker.cashflow = pd.DataFrame(cashflow_data)
    ticker.quarterly_cashflow = pd.DataFrame()

    # .earnings_history: the shape of yfinance 1.7, quarter end dates as index
    eh_data = pd.DataFrame(
        {
            "epsActual": [0.98, 1.21],
            "epsEstimate": [1.02, 1.15],
            "epsDifference": [-0.04, 0.06],
            "surprisePercent": [-0.0392, 0.0522],
        },
        index=pd.DatetimeIndex(["2024-09-30", "2024-12-31"], name="quarter"),
    )
    ticker.earnings_history = eh_data

    # .analyst_price_targets (dict): the keys of yfinance, "current" is the share price.
    # The count of analysts is not there: it is info["numberOfAnalystOpinions"].
    ticker.analyst_price_targets = {
        "current": 162.0,
        "low": 130.0,
        "high": 195.0,
        "mean": 165.0,
        "median": 168.0,
    }
    ticker.info["numberOfAnalystOpinions"] = 24

    # .recommendations: one row per month, the current month (0m) first.
    recs_data = pd.DataFrame(
        [
            {"period": "0m", "strongBuy": 8, "buy": 10, "hold": 5, "sell": 1, "strongSell": 0},
            {"period": "-1m", "strongBuy": 7, "buy": 9, "hold": 6, "sell": 1, "strongSell": 0},
            {"period": "-2m", "strongBuy": 6, "buy": 9, "hold": 7, "sell": 2, "strongSell": 0},
            {"period": "-3m", "strongBuy": 5, "buy": 6, "hold": 12, "sell": 2, "strongSell": 1},
        ]
    )
    ticker.recommendations = recs_data

    # .earnings_estimate / .revenue_estimate, and the raw earningsTrend module yfinance
    # caches on the ticker (no endDate here: the rows are dated from info, when it has
    # the dates).
    ticker.earnings_estimate, ticker.revenue_estimate = _estimates()
    ticker._analysis._fetch_earnings_trend.return_value = {"trend": _trend_items({})}

    return ticker


class _DatabaseTestCase(unittest.TestCase):
    """Dispose every in-memory SQLite resource created by an enricher test."""

    def tearDown(self):
        self.Session.remove()
        self.engine.dispose()


# ---------------------------------------------------------------------------
# Test utility functions
# ---------------------------------------------------------------------------


class TestUtilityFunctions(unittest.TestCase):
    def test_to_decimal_valid(self):
        self.assertEqual(_to_decimal(42), Decimal("42"))
        self.assertEqual(_to_decimal(3.14), Decimal("3.14"))
        self.assertEqual(_to_decimal("100"), Decimal("100"))

    def test_to_decimal_none(self):
        self.assertIsNone(_to_decimal(None))

    def test_to_decimal_nan(self):
        self.assertIsNone(_to_decimal(float("nan")))
        self.assertIsNone(_to_decimal(float("inf")))

    def test_to_int_valid(self):
        self.assertEqual(_to_int(42), 42)
        self.assertEqual(_to_int(3.7), 3)

    def test_to_int_none(self):
        self.assertIsNone(_to_int(None))
        self.assertIsNone(_to_int(float("nan")))

    def test_safe_date_timestamp(self):
        ts = pd.Timestamp("2024-12-31")
        self.assertEqual(_safe_date(ts), date(2024, 12, 31))

    def test_safe_date_datetime(self):
        dt = datetime(2024, 6, 15, 10, 30)
        self.assertEqual(_safe_date(dt), date(2024, 6, 15))

    def test_safe_date_none(self):
        self.assertIsNone(_safe_date(None))

    def test_safe_date_reads_yahoo_epoch_seconds(self):
        # Yahoo's info dates are seconds since 1970; they used to give 1970-01-01.
        self.assertEqual(_safe_date(1786406400), date(2026, 8, 11))
        self.assertEqual(_safe_date(1786406400.0), date(2026, 8, 11))
        self.assertEqual(_safe_date(np.int64(1789430400)), date(2026, 9, 15))

    def test_load_info_keeps_a_usable_info(self):
        info = {"marketCap": 1, "currency": "EUR"}
        self.assertEqual(_load_info(MagicMock(info=info)), info)

    def test_load_info_without_data_is_empty(self):
        for info in (None, {}, {"trailingPegRatio": None}):
            self.assertEqual(_load_info(MagicMock(info=info)), {})

    def test_load_info_that_fails_is_empty(self):
        class Broken:
            @property
            def info(self):
                raise RuntimeError("Yahoo is down")

        self.assertEqual(_load_info(Broken()), {})

    def test_safe_date_odd_numbers_are_unknown(self):
        for value in (0, -1, float("nan"), float("inf"), 10**20, True):
            with self.subTest(value=value):
                self.assertIsNone(_safe_date(value))


class TestProfileMetadata(unittest.TestCase):
    def test_profile_fields_are_read_from_info(self):
        metadata = profile_metadata(
            {
                "symbol": "AIR.PA",
                "shortName": "AIRBUS",
                "longName": "Airbus SE",
                "exchange": "PAR",
                "currency": "EUR",
                "sector": "Industrials",
                "industry": "Aerospace & Defense",
                "longBusinessSummary": "Airbus designs aircraft.",
                "website": "https://www.airbus.com",
                "country": "France",
                "city": "Leiden",
                "quoteType": "EQUITY",
                "isin": " nl0000235190 ",
            }
        )

        self.assertEqual(metadata["name"], "AIRBUS")
        self.assertEqual(metadata["display_name"], "Airbus SE")
        self.assertEqual(metadata["official_symbol"], "AIR.PA")
        self.assertEqual(metadata["exchange"], "PAR")
        self.assertEqual(metadata["sector"], "Industrials")
        self.assertEqual(metadata["industry"], "Aerospace & Defense")
        self.assertEqual(metadata["long_business_summary"], "Airbus designs aircraft.")
        self.assertEqual(metadata["ir_website"], "https://www.airbus.com")
        self.assertEqual(metadata["quote_type"], "EQUITY")
        self.assertEqual(metadata["isin"], "NL0000235190")
        self.assertEqual(metadata["profile"]["city"], "Leiden")

    def test_empty_info_gives_no_metadata(self):
        self.assertEqual(profile_metadata({}), {})

    def test_isin_placeholders_are_no_isin(self):
        for value in ("-", "N/A", "none", "", None, 42):
            with self.subTest(value=value):
                self.assertIsNone(clean_yahoo_isin(value))


# ---------------------------------------------------------------------------
# Test _fetch_highlights
# ---------------------------------------------------------------------------


class TestFetchHighlights(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def test_highlights_inserted(self):
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_highlights(1, mock_ticker.info)

        session = self.Session()
        highlight = session.query(FundamentalsHighlights).filter_by(asset_id=1).first()
        self.assertIsNotNone(highlight)
        self.assertEqual(float(highlight.market_cap), 107400000000.0)
        self.assertEqual(float(highlight.pe_ratio), 28.4)
        # Stored as a ratio: the valuation multiplies it by the price.
        self.assertAlmostEqual(float(highlight.dividend_yield), 0.018)
        self.assertEqual(float(highlight.roe), 0.421)
        self.assertEqual(highlight.shares_outstanding, 777000000)
        session.close()

    def test_highlight_dates_are_read_from_epoch_seconds(self):
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update(
            exDividendDate=1786406400, dividendDate=1786665600, dateShortInterest=1789430400
        )
        self.enricher._fetch_highlights(1, mock_ticker.info)

        highlight = self.Session().query(FundamentalsHighlights).filter_by(asset_id=1).one()
        self.assertEqual(highlight.dividend_ex_date, date(2026, 8, 11))
        self.assertEqual(highlight.dividend_pay_date, date(2026, 8, 14))
        self.assertEqual(highlight.shares_short_date, date(2026, 9, 15))

    def test_the_next_earnings_date_is_stored_then_forgotten_with_yahoo(self):
        info = _make_mock_ticker().info
        info.update(
            earningsTimestampStart=1801170000,  # 2027-01-28 21:00 UTC
            earningsTimestampEnd=1801170000,
            isEarningsDateEstimate=True,
            exchangeTimezoneName="America/New_York",
        )
        self.enricher._fetch_highlights(1, info)
        highlight = self.Session().query(FundamentalsHighlights).filter_by(asset_id=1).one()
        self.assertEqual(highlight.next_earnings_start, date(2027, 1, 28))
        self.assertEqual(highlight.next_earnings_end, date(2027, 1, 28))
        self.assertIs(highlight.next_earnings_estimated, True)
        self.assertIsNotNone(highlight.event_dates_read_at)

        # Yahoo gives none any more: an old date is not kept as the next one.
        del info["earningsTimestampStart"]
        self.enricher._fetch_highlights(1, info)
        highlight = self.Session().query(FundamentalsHighlights).filter_by(asset_id=1).one()
        self.assertIsNone(highlight.next_earnings_start)
        self.assertIsNone(highlight.next_earnings_estimated)

    def test_roic_is_never_read_from_yahoo(self):
        """Issue #65: the ROIC of a fiscal year is the one of GET /ratios/{ticker}."""
        mock_ticker = _make_mock_ticker()
        mock_ticker.info["returnOnCapital"] = 0.15
        self.enricher._fetch_highlights(1, mock_ticker.info)  # insert
        self.enricher._fetch_highlights(1, mock_ticker.info)  # update

        highlight = self.Session().query(FundamentalsHighlights).filter_by(asset_id=1).one()
        self.assertIsNone(highlight.roic)

    def test_highlights_upsert(self):
        """The upsert must update, not duplicate."""
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_highlights(1, mock_ticker.info)
        # Change and run again
        mock_ticker.info["marketCap"] = 200000000000
        self.enricher._fetch_highlights(1, mock_ticker.info)

        session = self.Session()
        count = session.query(FundamentalsHighlights).filter_by(asset_id=1).count()
        self.assertEqual(count, 1)
        highlight = session.query(FundamentalsHighlights).filter_by(asset_id=1).first()
        self.assertEqual(float(highlight.market_cap), 200000000000.0)
        session.close()


# ---------------------------------------------------------------------------
# Test _fetch_statements
# ---------------------------------------------------------------------------


class TestFetchStatements(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def test_statements_inserted(self):
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_statements(1, mock_ticker, mock_ticker.info)

        session = self.Session()
        # 2 income annual + 1 balance + 1 cashflow = 4
        stmts = session.query(FinancialStatement).filter_by(asset_id=1).all()
        self.assertGreaterEqual(len(stmts), 4)

        # Check one income entry
        income_2024 = (
            session.query(FinancialStatement)
            .filter_by(
                asset_id=1,
                statement_type="income",
                period_type="annual",
                period_end=date(2024, 12, 31),
            )
            .first()
        )
        self.assertIsNotNone(income_2024)
        self.assertEqual(float(income_2024.revenue), 65400000000.0)
        self.assertEqual(float(income_2024.net_income), 3400000000.0)
        session.close()

    def test_statements_empty_df(self):
        """Must not crash with empty DataFrames."""
        mock_ticker = MagicMock()
        mock_ticker.income_stmt = pd.DataFrame()
        mock_ticker.quarterly_income_stmt = pd.DataFrame()
        mock_ticker.balance_sheet = pd.DataFrame()
        mock_ticker.quarterly_balance_sheet = pd.DataFrame()
        mock_ticker.cashflow = pd.DataFrame()
        mock_ticker.quarterly_cashflow = pd.DataFrame()

        self.enricher._fetch_statements(1, mock_ticker, {})

        session = self.Session()
        count = session.query(FinancialStatement).filter_by(asset_id=1).count()
        self.assertEqual(count, 0)
        session.close()

    def test_statements_upsert(self):
        """The upsert must not create duplicates."""
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_statements(1, mock_ticker, mock_ticker.info)
        self.enricher._fetch_statements(1, mock_ticker, mock_ticker.info)

        session = self.Session()
        # Must have exactly the same number of entries
        income_count = (
            session.query(FinancialStatement)
            .filter_by(
                asset_id=1,
                statement_type="income",
                period_type="annual",
            )
            .count()
        )
        self.assertEqual(income_count, 2)  # 2 years
        session.close()


class TestStatementLinesOfTheRatios(_DatabaseTestCase):
    """The lines the ratios and scores read (issue #70, phase 3)."""

    YEAR = pd.Timestamp("2025-12-31")

    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def store(self, income=None, balance=None, cashflow=None):
        ticker = MagicMock()
        ticker.income_stmt = pd.DataFrame({self.YEAR: income} if income else {})
        ticker.balance_sheet = pd.DataFrame({self.YEAR: balance} if balance else {})
        ticker.cashflow = pd.DataFrame({self.YEAR: cashflow} if cashflow else {})
        for name in ("quarterly_income_stmt", "quarterly_balance_sheet", "quarterly_cashflow"):
            setattr(ticker, name, pd.DataFrame())
        self.enricher._fetch_statements(1, ticker, {"financialCurrency": "USD"})

    def row(self, statement_type):
        session = self.Session()
        try:
            return (
                session.query(FinancialStatement)
                .filter_by(asset_id=1, statement_type=statement_type, period_type="annual")
                .one()
            )
        finally:
            session.close()

    def test_every_line_read_is_a_line_of_yfinance(self):
        # The names of yfinance (its keys, split as it splits them): a typo in a
        # mapping would leave a column empty without any error.
        from yfinance.const import fundamentals_keys
        from yfinance.utils import camel2title

        for key, mapping, acronyms in (
            ("financials", YFinanceEnricher.INCOME_MAPPING, ["EBIT", "EBITDA", "EPS", "NI"]),
            ("balance-sheet", YFinanceEnricher.BALANCE_MAPPING, ["PPE"]),
            ("cash-flow", YFinanceEnricher.CASHFLOW_MAPPING, ["PPE"]),
        ):
            lines = set(camel2title(fundamentals_keys[key], sep=" ", acronyms=acronyms))
            self.assertEqual(set(mapping) - lines, set(), key)

    def test_the_lines_are_stored(self):
        self.store(
            income={
                "Total Revenue": 1000,
                "Pretax Income": 150,
                "Selling General And Administration": 120,
                "Research And Development": 80,
            },
            balance={
                "Total Assets": 5000,
                "Current Assets": 1800,
                "Current Liabilities": 1200,
                "Net PPE": 900,
                "Accounts Payable": 400,
                "Accounts Receivable": 350,
                "Inventory": 300,
                "Retained Earnings": 700,
                "Long Term Debt": 1100,
                "Goodwill": 600,
                "Other Intangible Assets": 250,
                "Cash And Cash Equivalents": 500,
                "Other Short Term Investments": 200,
            },
            cashflow={
                "Operating Cash Flow": 260,
                "Depreciation And Amortization": 90,
                "Repurchase Of Capital Stock": -60,
            },
        )
        income, balance, cashflow = self.row("income"), self.row("balance"), self.row("cashflow")
        self.assertEqual(
            (income.income_before_tax, income.sga_expense, income.rd_expense),
            (Decimal(150), Decimal(120), Decimal(80)),
        )
        self.assertEqual(
            {
                column: getattr(balance, column)
                for column in (
                    "total_current_assets",
                    "total_current_liabilities",
                    "ppe_net",
                    "accounts_payable",
                    "accounts_receivable",
                    "inventory",
                    "retained_earnings",
                    "long_term_debt",
                    "goodwill",
                    "intangible_assets",
                    "cash_and_equivalents",
                    "short_term_investments",
                )
            },
            {
                "total_current_assets": Decimal(1800),
                "total_current_liabilities": Decimal(1200),
                "ppe_net": Decimal(900),
                "accounts_payable": Decimal(400),
                "accounts_receivable": Decimal(350),
                "inventory": Decimal(300),
                "retained_earnings": Decimal(700),
                "long_term_debt": Decimal(1100),
                "goodwill": Decimal(600),
                "intangible_assets": Decimal(250),
                "cash_and_equivalents": Decimal(500),
                "short_term_investments": Decimal(200),
            },
        )
        # Yahoo's signs are kept: a repurchase is a negative cash flow, like the capex.
        self.assertEqual(
            (cashflow.depreciation_amortization, cashflow.stock_repurchases),
            (Decimal(90), Decimal(-60)),
        )

    def test_a_wider_line_is_never_read(self):
        self.store(
            balance={
                "Total Assets": 5000,
                "Payables": 650,
                "Receivables": 500,
                "Long Term Debt And Capital Lease Obligation": 1400,
                "Goodwill And Other Intangible Assets": 850,
            }
        )
        balance = self.row("balance")
        for column in ("accounts_payable", "accounts_receivable", "long_term_debt", "goodwill"):
            self.assertIsNone(getattr(balance, column), column)
        self.assertIsNone(balance.intangible_assets)

    def test_the_first_line_that_has_a_value(self):
        self.store(
            cashflow={
                "Operating Cash Flow": 260,
                "Depreciation And Amortization": np.nan,
                "Depreciation Amortization Depletion": 95,
                "Common Stock Payments": -40,
            }
        )
        cashflow = self.row("cashflow")
        self.assertEqual(
            (cashflow.depreciation_amortization, cashflow.stock_repurchases),
            (Decimal(95), Decimal(-40)),
        )

    def test_investments_left_out_when_the_cash_already_holds_them(self):
        self.store(
            balance={
                "Total Assets": 5000,
                "Cash Cash Equivalents And Short Term Investments": 700,
                "Other Short Term Investments": 200,
            }
        )
        balance = self.row("balance")
        self.assertEqual(balance.cash_and_equivalents, Decimal(700))
        self.assertIsNone(balance.short_term_investments)

    # Lines defined like the SEC and ESEF ones (issue #80).

    def test_the_operating_income_as_reported(self):
        # Yahoo's own "Operating Income" is adjusted (here: 20 of unusual items left out).
        self.store(
            income={
                "Total Revenue": 1000,
                "Operating Income": 120,
                "Total Operating Income As Reported": 100,
            }
        )
        self.assertEqual(self.row("income").operating_income, Decimal(100))

    def test_the_adjusted_operating_income_is_never_read(self):
        self.store(income={"Total Revenue": 1000, "Operating Income": 120})
        self.assertIsNone(self.row("income").operating_income)

    def test_the_capex_is_the_purchase_of_ppe(self):
        # "Capital Expenditure" adds 30 of intangible assets and capitalised software.
        self.store(
            cashflow={
                "Operating Cash Flow": 260,
                "Capital Expenditure": -130,
                "Purchase Of PPE": -100,
                "Free Cash Flow": 130,
            }
        )
        cashflow = self.row("cashflow")
        # Yahoo's sign is kept: a payment is a negative cash flow.
        self.assertEqual(cashflow.capex, Decimal(-100))
        # Yahoo's free cash flow is stored as Yahoo gives it, with its wider capex.
        self.assertEqual(cashflow.free_cashflow, Decimal(130))

    def test_the_wider_capex_is_never_read(self):
        self.store(cashflow={"Operating Cash Flow": 260, "Capital Expenditure": -130})
        self.assertIsNone(self.row("cashflow").capex)

    def test_the_net_ppe_is_read_as_yahoo_gives_it(self):
        # No narrower line: the right-of-use assets Yahoo may add stay in (documented).
        self.store(balance={"Total Assets": 5000, "Net PPE": 900, "Gross PPE": 1500})
        self.assertEqual(self.row("balance").ppe_net, Decimal(900))

    def test_the_gross_ppe_is_never_read(self):
        # The gross total is never read in place of a missing net one.
        self.store(balance={"Total Assets": 5000, "Gross PPE": 1500})
        self.assertIsNone(self.row("balance").ppe_net)

    def test_a_bank_has_no_current_assets_nor_liabilities(self):
        # An unclassified balance sheet: the columns stay empty, never zero.
        self.store(balance={"Total Assets": 4_000_000, "Cash And Cash Equivalents": 300_000})
        balance = self.row("balance")
        self.assertIsNone(balance.total_current_assets)
        self.assertIsNone(balance.total_current_liabilities)


def _yahoo_frame(mapping, periods):
    """A statement frame shaped like yfinance's: one row per line, one column per period.

    ``periods`` maps a period end to the lines Yahoo fills; every other line of the
    mapping is NaN, as in a real frame.
    """
    lines = list(dict.fromkeys(mapping))
    return pd.DataFrame(
        {
            pd.Timestamp(period): pd.Series(
                [filled.get(line, np.nan) for line in lines], index=lines, dtype=float
            )
            for period, filled in periods.items()
        }
    )


class TestStatementRefreshKeepsStoredFigures(_DatabaseTestCase):
    """A refresh never turns a stored figure into NULL (issue #79)."""

    MAPPINGS = {
        "income": YFinanceEnricher.INCOME_MAPPING,
        "balance": YFinanceEnricher.BALANCE_MAPPING,
        "cashflow": YFinanceEnricher.CASHFLOW_MAPPING,
    }
    TICKER_FRAMES = {
        ("income", "annual"): "income_stmt",
        ("income", "quarterly"): "quarterly_income_stmt",
        ("balance", "annual"): "balance_sheet",
        ("balance", "quarterly"): "quarterly_balance_sheet",
        ("cashflow", "annual"): "cashflow",
        ("cashflow", "quarterly"): "quarterly_cashflow",
    }

    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def fetch(self, frames, info=None):
        """One enrichment of the statements; ``frames`` maps (type, period type) to periods."""
        ticker = MagicMock()
        for (statement_type, period_type), attribute in self.TICKER_FRAMES.items():
            periods = frames.get((statement_type, period_type))
            frame = (
                _yahoo_frame(self.MAPPINGS[statement_type], periods) if periods else pd.DataFrame()
            )
            setattr(ticker, attribute, frame)
        self.enricher._fetch_statements(
            1, ticker, {"financialCurrency": "USD"} if info is None else info
        )

    def rows(self):
        session = self.Session()
        try:
            return {
                (row.statement_type, row.period_type, row.period_end): row
                for row in session.query(FinancialStatement).filter_by(asset_id=1)
            }
        finally:
            session.close()

    def row(self, statement_type, period_end, period_type="annual"):
        return self.rows()[(statement_type, period_type, period_end)]

    def test_an_empty_period_creates_no_row(self):
        self.fetch(
            {
                ("income", "annual"): {
                    "2025-12-31": {"Total Revenue": 1000, "Net Income": 100},
                    "2024-12-31": {},
                }
            }
        )
        self.assertEqual(list(self.rows()), [("income", "annual", date(2025, 12, 31))])

    def test_an_empty_period_is_not_counted(self):
        frame = _yahoo_frame(
            YFinanceEnricher.INCOME_MAPPING,
            {"2025-12-31": {"Total Revenue": 1000}, "2024-12-31": {}, "2023-12-31": {}},
        )
        count = self.enricher._process_statement_df(
            1, "income", "annual", frame, YFinanceEnricher.INCOME_MAPPING, "USD"
        )
        self.assertEqual(count, 1)

    def test_an_empty_period_keeps_the_stored_figures(self):
        self.fetch({("income", "annual"): {"2025-06-30": {"Total Revenue": 9133232}}})
        stored_at = self.row("income", date(2025, 6, 30)).fetched_at
        self.fetch({("income", "annual"): {"2025-06-30": {}}})
        income = self.row("income", date(2025, 6, 30))
        self.assertEqual(income.revenue, Decimal(9133232))
        # The row was not updated: its date is still the one of the fetch that filled it.
        self.assertEqual(income.fetched_at, stored_at)

    def test_a_partly_filled_period_stores_zero_and_keeps_the_rest(self):
        # IZEA's oldest quarter: Yahoo now fills one line of 45, with a real 0.0.
        self.fetch(
            {
                ("income", "quarterly"): {
                    "2025-06-30": {
                        "Total Revenue": 9133232,
                        "Gross Profit": 4746620,
                        "Net Income": -1500000,
                        "Tax Provision": 12000,
                    }
                }
            }
        )
        self.fetch({("income", "quarterly"): {"2025-06-30": {"Tax Provision": 0.0}}})
        income = self.row("income", date(2025, 6, 30), "quarterly")
        self.assertEqual(income.tax_provision, Decimal(0))
        self.assertEqual(
            (income.revenue, income.gross_profit, income.net_income),
            (Decimal(9133232), Decimal(4746620), Decimal(-1500000)),
        )

    def test_a_zero_is_stored_on_insert(self):
        self.fetch({("income", "annual"): {"2025-12-31": {"Tax Provision": 0.0}}})
        self.assertEqual(self.row("income", date(2025, 12, 31)).tax_provision, Decimal(0))

    def test_investments_still_cleared_on_update_when_the_cash_holds_them(self):
        self.fetch(
            {
                ("balance", "annual"): {
                    "2025-12-31": {
                        "Total Assets": 5000,
                        "Cash And Cash Equivalents": 500,
                        "Other Short Term Investments": 200,
                    }
                }
            }
        )
        self.assertEqual(self.row("balance", date(2025, 12, 31)).short_term_investments, 200)
        self.fetch(
            {
                ("balance", "annual"): {
                    "2025-12-31": {
                        "Cash Cash Equivalents And Short Term Investments": 700,
                        "Other Short Term Investments": 200,
                    }
                }
            }
        )
        balance = self.row("balance", date(2025, 12, 31))
        self.assertEqual(balance.cash_and_equivalents, Decimal(700))
        self.assertIsNone(balance.short_term_investments)
        self.assertEqual(balance.total_assets, Decimal(5000))

    def balance_pair_after(self, first, second):
        """(cash, investments) stored for 2025-12-31 after two balance-sheet fetches."""
        self.fetch({("balance", "annual"): {"2025-12-31": first}})
        self.fetch({("balance", "annual"): {"2025-12-31": second}})
        balance = self.row("balance", date(2025, 12, 31))
        return balance.cash_and_equivalents, balance.short_term_investments

    def test_investments_without_cash_never_join_a_cash_that_holds_them(self):
        # Fetch 1: the cash comes from the line holding the investments. Fetch 2 gives
        # the investments but no cash line: the stored pair stays, never counted twice.
        pair = self.balance_pair_after(
            {"Total Assets": 5000, "Cash Cash Equivalents And Short Term Investments": 700},
            {"Total Assets": 5100, "Other Short Term Investments": 200},
        )
        self.assertEqual(pair, (Decimal(700), None))
        self.assertEqual(self.row("balance", date(2025, 12, 31)).total_assets, Decimal(5100))

    def test_investments_alone_leave_a_balance_with_a_cash_untouched(self):
        # The refresh gives nothing but investments the pair rule does not write: the
        # row is not updated, nor counted, and keeps its date.
        self.fetch(
            {
                ("balance", "annual"): {
                    "2025-12-31": {
                        "Cash And Cash Equivalents": 500,
                        "Other Short Term Investments": 200,
                    }
                }
            }
        )
        stored_at = self.row("balance", date(2025, 12, 31)).fetched_at
        frame = _yahoo_frame(
            YFinanceEnricher.BALANCE_MAPPING,
            {"2025-12-31": {"Other Short Term Investments": 300}},
        )
        count = self.enricher._process_statement_df(
            1, "balance", "annual", frame, YFinanceEnricher.BALANCE_MAPPING, "USD"
        )
        self.assertEqual(count, 0)
        balance = self.row("balance", date(2025, 12, 31))
        self.assertEqual(balance.fetched_at, stored_at)
        self.assertEqual(
            (balance.cash_and_equivalents, balance.short_term_investments),
            (Decimal(500), Decimal(200)),
        )

    def test_investments_are_written_when_no_cash_is_stored(self):
        # Without a stored cash there is nothing to count twice: as on insert.
        pair = self.balance_pair_after(
            {"Total Assets": 5000},
            {"Total Assets": 5100, "Other Short Term Investments": 200},
        )
        self.assertEqual(pair, (None, Decimal(200)))

    def test_a_narrow_cash_alone_keeps_the_stored_investments(self):
        # The narrow cash leaves the investments out: nothing is counted twice.
        pair = self.balance_pair_after(
            {"Cash And Cash Equivalents": 500, "Other Short Term Investments": 200},
            {"Cash And Cash Equivalents": 600},
        )
        self.assertEqual(pair, (Decimal(600), Decimal(200)))

    def test_cash_and_investments_of_one_fetch_are_both_written(self):
        pair = self.balance_pair_after(
            {"Total Assets": 5000, "Cash Cash Equivalents And Short Term Investments": 700},
            {"Cash And Cash Equivalents": 500, "Other Short Term Investments": 200},
        )
        self.assertEqual(pair, (Decimal(500), Decimal(200)))

    def test_investments_cleared_when_the_new_cash_holds_them(self):
        pair = self.balance_pair_after(
            {"Cash And Cash Equivalents": 500, "Other Short Term Investments": 200},
            {"Cash Cash Equivalents And Short Term Investments": 700},
        )
        self.assertEqual(pair, (Decimal(700), None))

    def test_the_currency_is_kept_when_the_new_info_has_none(self):
        frames = {("income", "annual"): {"2025-12-31": {"Total Revenue": 1000}}}
        self.fetch(frames, info={"financialCurrency": "USD"})
        self.fetch(frames, info={})
        self.assertEqual(self.row("income", date(2025, 12, 31)).currency, "USD")

    def test_a_refresh_never_turns_a_stored_figure_into_null(self):
        # First fetch: every line of every statement filled, three periods of each.
        periods = ("2025-12-31", "2024-12-31", "2023-12-31")
        first = {
            (statement_type, period_type): {
                period: {
                    line: float(1000 * (index + 1) + offset)
                    for index, line in enumerate(self.MAPPINGS[statement_type])
                }
                for offset, period in enumerate(periods)
            }
            for statement_type, period_type in self.TICKER_FRAMES
        }
        self.fetch(first)
        before = {
            key: {column: getattr(row, column) for column in set(self.MAPPINGS[key[0]].values())}
            for key, row in self.rows().items()
        }
        self.assertEqual(len(before), 18)

        # Second fetch: the latest period complete, the next one with every other line
        # empty (the narrow cash among them, so the cash comes from the wider line), the
        # oldest one nearly empty (a single real 0.0), and an empty period never stored.
        second = {}
        for statement_type, period_type in self.TICKER_FRAMES:
            lines = list(self.MAPPINGS[statement_type])
            second[(statement_type, period_type)] = {
                periods[0]: {line: float(index + 7) for index, line in enumerate(lines)},
                periods[1]: {
                    line: float(index + 7)
                    for index, line in enumerate(lines)
                    if index % 2 and line != "Cash And Cash Equivalents"
                },
                periods[2]: {lines[-1]: 0.0},
                "2022-12-31": {},
            }
        self.assertNotIn("Cash And Cash Equivalents", second[("balance", "annual")][periods[1]])
        self.assertIn(
            YFinanceEnricher.CASH_WITH_INVESTMENTS, second[("balance", "annual")][periods[1]]
        )
        self.fetch(second, info={})

        after = self.rows()
        self.assertEqual(set(after), set(before))
        # The figures the second fetch gives are written.
        self.assertEqual(after[("income", "annual", date(2025, 12, 31))].revenue, Decimal(7))
        for key, stored in before.items():
            statement_type, _, period_end = key
            cleared = statement_type == "balance" and period_end == date(2024, 12, 31)
            for column, value in stored.items():
                if value is None:
                    continue
                if cleared and column == "short_term_investments":
                    # The deliberate clearing: the cash now holds the investments.
                    self.assertIsNone(getattr(after[key], column), (key, column))
                    continue
                self.assertIsNotNone(getattr(after[key], column), (key, column))
            self.assertEqual(after[key].currency, "USD", key)


# ---------------------------------------------------------------------------
# Test _fetch_earnings
# ---------------------------------------------------------------------------


class TestFetchEarnings(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def test_earnings_inserted(self):
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_earnings(1, mock_ticker)

        session = self.Session()
        earnings = session.query(EarningsHistory).filter_by(asset_id=1).all()
        self.assertEqual(len(earnings), 2)

        q4 = (
            session.query(EarningsHistory)
            .filter_by(
                asset_id=1,
                period="2024Q4",
            )
            .first()
        )
        self.assertIsNotNone(q4)
        self.assertEqual(float(q4.eps_actual), 1.21)
        self.assertEqual(float(q4.eps_estimate), 1.15)
        self.assertEqual(float(q4.surprise), 0.06)
        # A ratio, as Yahoo gives it
        self.assertEqual(float(q4.surprise_pct), 0.0522)
        self.assertEqual(q4.period_end, date(2024, 12, 31))
        q3 = session.query(EarningsHistory).filter_by(asset_id=1, period="2024Q3").first()
        self.assertEqual(q3.period_end, date(2024, 9, 30))
        self.assertEqual(float(q3.surprise_pct), -0.0392)
        session.close()

    def test_earnings_updated_on_a_second_fetch(self):
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_earnings(1, mock_ticker)
        mock_ticker.earnings_history = mock_ticker.earnings_history.assign(
            epsActual=[0.99, 1.25]
        )
        self.enricher._fetch_earnings(1, mock_ticker)

        session = self.Session()
        earnings = session.query(EarningsHistory).filter_by(asset_id=1).all()
        self.assertEqual(len(earnings), 2)
        q4 = session.query(EarningsHistory).filter_by(asset_id=1, period="2024Q4").one()
        self.assertEqual(float(q4.eps_actual), 1.25)
        session.close()

    def test_rows_without_quarter_date_are_reported(self):
        """Rows Yahoo gives but that cannot be dated are not dropped silently."""
        mock_ticker = MagicMock()
        mock_ticker.earnings_history = pd.DataFrame(
            {"epsActual": [1.0], "epsEstimate": [0.9]}, index=pd.Index([None], name="quarter")
        )
        with self.assertLogs("financials.enrichment.yfinance_enricher", "WARNING") as logs:
            self.enricher._fetch_earnings(1, mock_ticker)

        self.assertIn("nothing stored", logs.output[0])
        session = self.Session()
        self.assertEqual(session.query(EarningsHistory).filter_by(asset_id=1).count(), 0)
        session.close()

    def test_earnings_none(self):
        """Must not crash when earnings_history is None."""
        mock_ticker = MagicMock()
        mock_ticker.earnings_history = None
        self.enricher._fetch_earnings(1, mock_ticker)

        session = self.Session()
        count = session.query(EarningsHistory).filter_by(asset_id=1).count()
        self.assertEqual(count, 0)
        session.close()


# ---------------------------------------------------------------------------
# Test _fetch_ratings
# ---------------------------------------------------------------------------


class TestFetchRatings(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def _stored_rating(self):
        session = self.Session()
        try:
            return session.query(AnalystRatings).filter_by(asset_id=1).one()
        finally:
            session.close()

    def test_ratings_inserted(self):
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        # The targets, not the share price ("current" = 162.0).
        self.assertEqual(rating.target_mean, Decimal("165.0"))
        self.assertEqual(rating.target_median, Decimal("168.0"))
        self.assertEqual(rating.target_low, Decimal("130.0"))
        self.assertEqual(rating.target_high, Decimal("195.0"))
        # From info: analyst_price_targets has no count.
        self.assertEqual(rating.nb_analysts, 24)
        # The votes of the current month (0m), not of the last row (-3m).
        self.assertEqual(rating.strong_buy, 8)
        self.assertEqual(rating.buy, 10)
        self.assertEqual(rating.hold, 5)
        self.assertEqual(rating.sell, 1)
        self.assertEqual(rating.strong_sell, 0)

    def test_ratings_consensus(self):
        """The consensus is the majority vote of the current month."""
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        # 0m: 10 buy > 8 strong buy > 5 hold; the -3m row would give "Hold".
        self.assertEqual(self._stored_rating().consensus, "Buy")

    def test_votes_are_picked_by_period_whatever_the_order(self):
        mock_ticker = _make_mock_ticker()
        mock_ticker.recommendations = mock_ticker.recommendations.iloc[::-1]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual((rating.strong_buy, rating.buy, rating.hold), (8, 10, 5))

    def test_without_period_the_first_row_is_the_current_month(self):
        mock_ticker = _make_mock_ticker()
        mock_ticker.recommendations = mock_ticker.recommendations.drop(columns="period")
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual((rating.strong_buy, rating.buy, rating.hold), (8, 10, 5))
        self.assertEqual(rating.consensus, "Buy")

    def test_an_older_month_is_not_stored_as_the_current_votes(self):
        mock_ticker = _make_mock_ticker()
        recs = mock_ticker.recommendations
        mock_ticker.recommendations = recs[recs["period"] != "0m"]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        # No -1m votes, and no "0 votes" either: the votes are unknown (NULL).
        self.assertEqual(self._votes(rating), (None,) * 5)
        self.assertIsNone(rating.consensus)
        self.assertEqual(rating.target_mean, Decimal("165.0"))

    def _store_old_rating(self):
        """A row of an earlier enrichment, every column filled."""
        session = self.Session()
        session.add(
            AnalystRatings(
                asset_id=1,
                consensus="Hold",
                target_mean=Decimal("100.0"),
                target_median=Decimal("101.0"),
                target_low=Decimal("90.0"),
                target_high=Decimal("110.0"),
                nb_analysts=30,
                strong_buy=1,
                buy=2,
                hold=20,
                sell=3,
                strong_sell=4,
            )
        )
        session.commit()
        session.close()

    @staticmethod
    def _votes(rating):
        return (rating.strong_buy, rating.buy, rating.hold, rating.sell, rating.strong_sell)

    @staticmethod
    def _targets(rating):
        return (rating.target_mean, rating.target_median, rating.target_low, rating.target_high)

    def test_a_refresh_without_current_month_clears_the_old_votes(self):
        """No 0m row: the old votes are not left next to a NULL consensus."""
        self._store_old_rating()
        mock_ticker = _make_mock_ticker()
        recs = mock_ticker.recommendations
        mock_ticker.recommendations = recs[recs["period"] != "0m"]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual(self._votes(rating), (None,) * 5)
        self.assertIsNone(rating.consensus)
        # The rest of the row is this fetch's.
        self.assertEqual(rating.target_mean, Decimal("165.0"))
        self.assertEqual(rating.nb_analysts, 24)

    def test_a_refresh_without_price_targets_clears_the_old_targets(self):
        self._store_old_rating()
        mock_ticker = _make_mock_ticker()
        mock_ticker.analyst_price_targets = {}
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual(self._targets(rating), (None,) * 4)
        self.assertEqual(self._votes(rating), (8, 10, 5, 1, 0))
        self.assertEqual(rating.nb_analysts, 24)

    def test_a_refresh_with_empty_target_dataframe_clears_the_old_targets(self):
        self._store_old_rating()
        mock_ticker = _make_mock_ticker()
        mock_ticker.analyst_price_targets = pd.DataFrame()
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        self.assertEqual(self._targets(self._stored_rating()), (None,) * 4)

    def test_a_refresh_without_a_count_clears_the_old_count(self):
        self._store_old_rating()
        mock_ticker = _make_mock_ticker()
        del mock_ticker.info["numberOfAnalystOpinions"]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertIsNone(rating.nb_analysts)
        self.assertEqual(rating.target_mean, Decimal("165.0"))

    def test_a_refresh_stores_the_same_row_as_an_insert(self):
        """A row's content does not depend on whether it existed before."""
        mock_ticker = _make_mock_ticker()
        recs = mock_ticker.recommendations
        mock_ticker.recommendations = recs[recs["period"] != "0m"]
        mock_ticker.analyst_price_targets = {}
        columns = [c.name for c in AnalystRatings.__table__.columns]
        ignored = {"id", "fetched_at"}

        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)
        inserted = self._stored_rating()
        session = self.Session()
        session.query(AnalystRatings).delete()
        session.commit()
        session.close()
        self._store_old_rating()
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)
        refreshed = self._stored_rating()

        for column in set(columns) - ignored:
            self.assertEqual(getattr(refreshed, column), getattr(inserted, column), column)
        self.assertEqual(self._votes(inserted), (None,) * 5)
        self.assertEqual(self._targets(inserted), (None,) * 4)

    def test_price_targets_as_a_dataframe(self):
        """Some yfinance versions give the targets as a DataFrame."""
        mock_ticker = _make_mock_ticker()
        mock_ticker.analyst_price_targets = pd.DataFrame(
            [{"current": 152.48, "low": 160.0, "high": 200.0, "mean": 178.57, "median": 180.0}]
        )
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual(rating.target_mean, Decimal("178.57"))
        self.assertEqual(rating.target_median, Decimal("180.0"))
        self.assertEqual(rating.target_low, Decimal("160.0"))
        self.assertEqual(rating.target_high, Decimal("200.0"))
        self.assertEqual(rating.nb_analysts, 24)

    def test_a_zero_target_is_kept(self):
        """A real 0.0 is stored, not replaced by another figure."""
        mock_ticker = _make_mock_ticker()
        mock_ticker.analyst_price_targets = {
            "current": 162.0,
            "low": 0.0,
            "high": 195.0,
            "mean": 0.0,
            "median": 0.0,
        }
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual(rating.target_mean, Decimal("0"))
        self.assertEqual(rating.target_median, Decimal("0"))
        self.assertEqual(rating.target_low, Decimal("0"))

    def test_a_missing_median_stays_empty(self):
        mock_ticker = _make_mock_ticker()
        del mock_ticker.analyst_price_targets["median"]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertIsNone(rating.target_median)
        self.assertEqual(rating.target_mean, Decimal("165.0"))

    def test_info_without_a_count_of_analysts(self):
        mock_ticker = _make_mock_ticker()
        del mock_ticker.info["numberOfAnalystOpinions"]
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertIsNone(rating.nb_analysts)
        self.assertEqual(rating.target_mean, Decimal("165.0"))

    def test_a_second_fetch_rewrites_the_stored_ratings(self):
        """Rows stored before the fix are rewritten on the next enrichment."""
        session = self.Session()
        session.add(
            AnalystRatings(
                asset_id=1,
                target_mean=Decimal("162.0"),
                target_median=Decimal("165.0"),
                nb_analysts=None,
                hold=12,
            )
        )
        session.commit()
        session.close()
        mock_ticker = _make_mock_ticker()
        self.enricher._fetch_ratings(1, mock_ticker, mock_ticker.info)

        rating = self._stored_rating()
        self.assertEqual(rating.target_mean, Decimal("165.0"))
        self.assertEqual(rating.target_median, Decimal("168.0"))
        self.assertEqual(rating.nb_analysts, 24)
        self.assertEqual(rating.hold, 5)

    def test_ratings_no_data(self):
        """Must not crash without data."""
        mock_ticker = MagicMock()
        mock_ticker.analyst_price_targets = None
        mock_ticker.recommendations = None
        self.enricher._fetch_ratings(1, mock_ticker, {})

        session = self.Session()
        count = session.query(AnalystRatings).filter_by(asset_id=1).count()
        self.assertEqual(count, 0)
        session.close()


# ---------------------------------------------------------------------------
# Test _fetch_earnings_trend (issue #64)
# ---------------------------------------------------------------------------


def _epoch(day: date) -> int:
    """A date as Yahoo gives the dates of info: seconds since 1970, at midnight UTC."""
    return int(pd.Timestamp(day, tz="UTC").timestamp())


# Yahoo's info for two fiscal calendars, as reported in issue #64 (2026-11-19).
_PODD_INFO = {
    "mostRecentQuarter": _epoch(date(2026, 9, 30)),
    "lastFiscalYearEnd": _epoch(date(2025, 12, 31)),
    "nextFiscalYearEnd": _epoch(date(2026, 12, 31)),
}
_AAPL_INFO = {
    "mostRecentQuarter": _epoch(date(2026, 9, 26)),
    "lastFiscalYearEnd": _epoch(date(2026, 9, 26)),
    "nextFiscalYearEnd": _epoch(date(2027, 9, 26)),
}


def _trend_items(end_dates: dict) -> list[dict]:
    """Raw items of Yahoo's earningsTrend module, with the ``endDate`` given per period."""
    items = []
    for period in ("0q", "+1q", "0y", "+1y", "+5y", "-5y"):
        item = {"maxAge": 1, "period": period, "growth": {"raw": 0.1}}
        if period in end_dates:
            item["endDate"] = end_dates[period]
        items.append(item)
    return items


class TestTrendPeriodEnds(unittest.TestCase):
    """The pure dating of the relative periods: no network, no database."""

    def test_yahoo_end_date_wins_over_info(self):
        items = _trend_items(
            {"0q": "2027-03-27", "+1q": "2027-06-26", "0y": "2027-09-25", "+1y": "2028-09-30"}
        )

        ends = _trend_period_ends(items, _AAPL_INFO)

        self.assertEqual(
            ends,
            {
                "0q": date(2027, 3, 27),
                "+1q": date(2027, 6, 26),
                "0y": date(2027, 9, 25),
                "+1y": date(2028, 9, 30),
            },
        )

    def test_podd_from_info_keeps_month_ends(self):
        ends = _trend_period_ends(_trend_items({}), _PODD_INFO)

        self.assertEqual(
            ends,
            {
                "0q": date(2026, 12, 31),
                "+1q": date(2027, 3, 31),
                "0y": date(2026, 12, 31),
                "+1y": date(2027, 12, 31),
            },
        )

    def test_aapl_from_info_keeps_the_day_of_a_52_53_week_year(self):
        ends = _trend_period_ends([], _AAPL_INFO)

        self.assertEqual(ends["0q"], date(2026, 12, 26))
        # Approximate: Apple's Q2 FY27 really ends on 2027-03-27 (why endDate wins).
        self.assertEqual(ends["+1q"], date(2027, 3, 26))
        self.assertEqual(ends["0y"], date(2027, 9, 26))
        self.assertEqual(ends["+1y"], date(2028, 9, 26))

    def test_a_fiscal_year_ending_before_the_current_quarter_moves_one_year_on(self):
        # Q4 2026 reported: 0q is already Q1 2027, but lastFiscalYearEnd is still 2025.
        info = {
            "mostRecentQuarter": _epoch(date(2026, 12, 31)),
            "lastFiscalYearEnd": _epoch(date(2025, 12, 31)),
        }

        ends = _trend_period_ends([], info)

        self.assertEqual(ends["0q"], date(2027, 3, 31))
        self.assertEqual(ends["0y"], date(2027, 12, 31))
        self.assertEqual(ends["+1y"], date(2028, 12, 31))

    def test_a_month_end_0q_from_yahoo_does_not_move_a_52_53_week_year(self):
        # Copilot on #88: Yahoo dates 0q on the month end, info keeps the 52/53-week day.
        info = {
            "mostRecentQuarter": _epoch(date(2027, 6, 26)),
            "lastFiscalYearEnd": _epoch(date(2026, 9, 26)),
        }

        ends = _trend_period_ends(_trend_items({"0q": "2027-09-30"}), info)

        self.assertEqual(ends["0q"], date(2027, 9, 30))
        self.assertEqual(ends["0y"], date(2027, 9, 26))
        self.assertEqual(ends["+1y"], date(2028, 9, 26))

    def test_a_53_week_year_from_info_does_not_move_one_year_on(self):
        # Apple FY2023: 53 weeks, Q3 ended 2023-07-01, FY2022 ended 2022-09-24.
        info = {
            "mostRecentQuarter": _epoch(date(2023, 7, 1)),
            "lastFiscalYearEnd": _epoch(date(2022, 9, 24)),
        }

        ends = _trend_period_ends([], info)

        self.assertEqual(ends["0q"], date(2023, 10, 1))
        # Approximate: FY2023 really ended on 2023-09-30, but in the right year.
        self.assertEqual(ends["0y"], date(2023, 9, 24))
        self.assertEqual(ends["+1y"], date(2024, 9, 24))

    def test_the_rollover_still_applies_with_a_month_end_0q_from_yahoo(self):
        # Q4 FY27 reported on a 52/53-week calendar, lastFiscalYearEnd still FY26.
        info = {
            "mostRecentQuarter": _epoch(date(2027, 9, 25)),
            "lastFiscalYearEnd": _epoch(date(2026, 9, 26)),
        }

        ends = _trend_period_ends(_trend_items({"0q": "2027-12-31"}), info)

        self.assertEqual(ends["0y"], date(2028, 9, 26))
        self.assertEqual(ends["+1y"], date(2029, 9, 26))

    def test_a_month_end_year_with_only_0q_from_yahoo(self):
        # PODD-like: Yahoo dates 0q but not the years; the fiscal year ends on Dec 31.
        items = _trend_items({"0q": "2027-03-31"})
        updated = {
            "mostRecentQuarter": _epoch(date(2026, 12, 31)),
            "lastFiscalYearEnd": _epoch(date(2026, 12, 31)),
        }
        stale = {**updated, "lastFiscalYearEnd": _epoch(date(2025, 12, 31))}

        for info in (updated, stale):
            with self.subTest(info=info):
                ends = _trend_period_ends(items, info)
                self.assertEqual(ends["0y"], date(2027, 12, 31))
                self.assertEqual(ends["+1y"], date(2028, 12, 31))

    def test_1y_from_info_follows_the_0y_of_yahoo(self):
        # Yahoo dates 0y but not +1y; info is a year behind and has no quarter.
        info = {"lastFiscalYearEnd": _epoch(date(2026, 9, 26))}

        ends = _trend_period_ends(_trend_items({"0y": "2028-09-30"}), info)

        self.assertEqual(ends["0y"], date(2028, 9, 30))
        self.assertEqual(ends["+1y"], date(2029, 9, 30))

    def test_a_missing_field_leaves_its_periods_undated(self):
        only_quarter = {"mostRecentQuarter": _epoch(date(2026, 9, 30))}
        only_year = {"lastFiscalYearEnd": _epoch(date(2025, 12, 31))}

        self.assertEqual(
            _trend_period_ends([], only_quarter),
            {"0q": date(2026, 12, 31), "+1q": date(2027, 3, 31), "0y": None, "+1y": None},
        )
        self.assertEqual(
            _trend_period_ends([], only_year),
            {"0q": None, "+1q": None, "0y": date(2026, 12, 31), "+1y": date(2027, 12, 31)},
        )
        self.assertEqual(
            _trend_period_ends([], {}), {"0q": None, "+1q": None, "0y": None, "+1y": None}
        )

    def test_an_unreadable_end_date_falls_back_to_info(self):
        items = _trend_items({"0q": 1798675200, "+1q": "not a date", "0y": None, "+1y": {}})

        self.assertEqual(_trend_period_ends(items, _PODD_INFO), _trend_period_ends([], _PODD_INFO))

    def test_unexpected_shapes_give_no_date_and_no_error(self):
        for items in (None, "trend", [None, "0q", 3], {"0q": "2026-12-31"}):
            for info in (None, [], {"mostRecentQuarter": "garbage"}):
                with self.subTest(items=items, info=info):
                    self.assertEqual(
                        _trend_period_ends(items, info),
                        {"0q": None, "+1q": None, "0y": None, "+1y": None},
                    )

    def test_add_months_keeps_month_ends(self):
        self.assertEqual(_add_months(date(2026, 9, 30), 3), date(2026, 12, 31))
        self.assertEqual(_add_months(date(2026, 11, 30), 3), date(2027, 2, 28))
        self.assertEqual(_add_months(date(2027, 2, 28), 3), date(2027, 5, 31))
        self.assertEqual(_add_months(date(2024, 2, 29), 12), date(2025, 2, 28))
        self.assertEqual(_add_months(date(2026, 9, 26), 3), date(2026, 12, 26))


def _estimates(eps_analysts=(18, 17, 20, 19), revenue_analysts=(16, 15, 21, 20)):
    """The earnings and revenue estimates in yfinance's shape (index 0q, +1q, 0y, +1y)."""
    index = pd.Index(["0q", "+1q", "0y", "+1y"], name="period")
    eps = pd.DataFrame(
        {
            "numberOfAnalysts": list(eps_analysts),
            "avg": [1.1, 1.2, 4.5, 5.0],
            "low": [1.0, 1.1, 4.2, 4.6],
            "high": [1.2, 1.3, 4.8, 5.5],
            "yearAgoEps": [0.9, 1.0, 3.9, 4.5],
            "growth": [0.22, 0.2, 0.15, 0.11],
            "currency": "USD",
            "methodology": "normalized",
        },
        index=index,
    )
    revenue = pd.DataFrame(
        {
            "numberOfAnalysts": list(revenue_analysts),
            "avg": [7.1e8, 7.3e8, 2.8e9, 3.2e9],
            "low": [7.0e8, 7.1e8, 2.7e9, 3.0e9],
            "high": [7.2e8, 7.5e8, 2.9e9, 3.4e9],
            "yearAgoRevenue": [6.0e8, 6.4e8, 2.4e9, 2.8e9],
            "growth": [0.18, 0.14, 0.17, 0.14],
            "currency": "USD",
        },
        index=index,
    )
    return eps, revenue


def _trend_ticker(trend_module=None, eps=None, revenue=None):
    """A fake yf.Ticker for the trend step: the estimates and the cached raw module."""
    default_eps, default_revenue = _estimates()
    ticker = MagicMock()
    ticker.earnings_estimate = default_eps if eps is None else eps
    ticker.revenue_estimate = default_revenue if revenue is None else revenue
    ticker._analysis._fetch_earnings_trend.return_value = (
        {"trend": _trend_items({})} if trend_module is None else trend_module
    )
    return ticker


class TestFetchEarningsTrend(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)

    def _rows(self):
        session = self.Session()
        try:
            return {r.period: r for r in session.query(EarningsTrend).filter_by(asset_id=1)}
        finally:
            session.close()

    def test_rows_are_dated_by_yahoo_end_date(self):
        module = {
            "trend": _trend_items(
                {"0q": "2026-12-31", "+1q": "2027-03-31", "0y": "2026-12-31", "+1y": "2027-12-31"}
            )
        }
        ticker = _trend_ticker(module)

        # info says otherwise: Yahoo's endDate wins.
        self.enricher._fetch_earnings_trend(1, ticker, _AAPL_INFO)

        rows = self._rows()
        self.assertEqual(
            {p: r.period_end for p, r in rows.items()},
            {
                "0q": date(2026, 12, 31),
                "+1q": date(2027, 3, 31),
                "0y": date(2026, 12, 31),
                "+1y": date(2027, 12, 31),
            },
        )
        self.assertEqual(float(rows["0y"].eps_avg), 4.5)
        self.assertEqual(rows["0y"].eps_nb_analysts, 20)
        self.assertEqual(float(rows["+1q"].revenue_avg), 7.3e8)
        self.assertEqual((rows["0y"].eps_currency, rows["0y"].revenue_currency), ("USD", "USD"))
        # The dates come from the module of the estimates: the default methodology.
        ticker._analysis._fetch_earnings_trend.assert_called_with(None)

    def test_each_estimate_keeps_its_own_currency_or_none(self):
        """TSMC's ADR: its EPS in US dollars, its revenue in Taiwan dollars."""
        _, revenue = _estimates()
        self.enricher._fetch_earnings_trend(
            1, _trend_ticker(revenue=revenue.assign(currency="TWD")), _AAPL_INFO
        )
        row = self._rows()["+1y"]
        self.assertEqual((row.eps_currency, row.revenue_currency), ("USD", "TWD"))

        self.enricher._fetch_earnings_trend(
            1, _trend_ticker(revenue=revenue.drop(columns="currency")), _AAPL_INFO
        )
        self.assertIsNone(self._rows()["+1y"].revenue_currency)

        self.enricher._fetch_earnings_trend(
            1,
            _trend_ticker(
                eps=_estimates()[0].assign(currency=" USD "),
                revenue=revenue.assign(currency="not a currency"),
            ),
            _AAPL_INFO,
        )
        row = self._rows()["+1y"]
        self.assertEqual((row.eps_currency, row.revenue_currency), ("USD", None))

    def test_rows_are_dated_from_info_without_end_date(self):
        self.enricher._fetch_earnings_trend(1, _trend_ticker(), _PODD_INFO)

        rows = self._rows()
        self.assertEqual(rows["0q"].period_end, date(2026, 12, 31))
        self.assertEqual(rows["+1q"].period_end, date(2027, 3, 31))
        self.assertEqual(rows["0y"].period_end, date(2026, 12, 31))
        self.assertEqual(rows["+1y"].period_end, date(2027, 12, 31))

    def test_rows_without_any_date_are_still_stored(self):
        self.enricher._fetch_earnings_trend(1, _trend_ticker(), {})

        rows = self._rows()
        self.assertEqual(set(rows), {"0q", "+1q", "0y", "+1y"})
        self.assertTrue(all(r.period_end is None for r in rows.values()))
        self.assertEqual(float(rows["0q"].eps_avg), 1.1)

    def test_a_broken_private_api_falls_back_to_info(self):
        raising = _trend_ticker()
        raising._analysis._fetch_earnings_trend.side_effect = AttributeError("renamed")
        shapes = [raising]
        for module in (None, [], {"trend": None}, {"trend": "x"}, {"trend": [None, 1]}):
            ticker = _trend_ticker()
            ticker._analysis._fetch_earnings_trend.return_value = module
            shapes.append(ticker)

        for ticker in shapes:
            with self.subTest(module=ticker._analysis._fetch_earnings_trend.return_value):
                self.enricher._fetch_earnings_trend(1, ticker, _PODD_INFO)

                rows = self._rows()
                self.assertEqual(rows["0q"].period_end, date(2026, 12, 31))
                self.assertEqual(rows["+1y"].period_end, date(2027, 12, 31))

    def test_estimates_without_analysts_are_stored_as_null(self):
        # EPS has no analyst on +1q; revenue has none on 0y: each is handled on its own.
        eps, revenue = _estimates(eps_analysts=(18, 0, 20, 19), revenue_analysts=(16, 15, 0, 20))
        for frame, period in ((eps, "+1q"), (revenue, "0y")):
            frame.loc[period, ["avg", "low", "high", "growth"]] = [0.0, 0.0, 0.0, -1.0]

        self.enricher._fetch_earnings_trend(1, _trend_ticker(eps=eps, revenue=revenue), {})

        rows = self._rows()
        q1, y0 = rows["+1q"], rows["0y"]
        self.assertEqual(q1.eps_nb_analysts, 0)
        self.assertEqual(
            (q1.eps_avg, q1.eps_low, q1.eps_high, q1.eps_growth), (None, None, None, None)
        )
        self.assertEqual(float(q1.revenue_avg), 7.3e8)
        self.assertEqual(q1.revenue_nb_analysts, 15)
        self.assertEqual(y0.revenue_nb_analysts, 0)
        self.assertEqual(
            (y0.revenue_avg, y0.revenue_low, y0.revenue_high, y0.revenue_growth),
            (None, None, None, None),
        )
        self.assertEqual(float(y0.eps_growth), 0.15)

    def test_a_missing_analyst_count_leaves_the_figures(self):
        eps, revenue = _estimates()
        eps = eps.drop(columns="numberOfAnalysts")
        revenue.loc["0q", "numberOfAnalysts"] = np.nan

        self.enricher._fetch_earnings_trend(1, _trend_ticker(eps=eps, revenue=revenue), {})

        q0 = self._rows()["0q"]
        self.assertIsNone(q0.eps_nb_analysts)
        self.assertEqual(float(q0.eps_avg), 1.1)
        self.assertIsNone(q0.revenue_nb_analysts)
        self.assertEqual(float(q0.revenue_avg), 7.1e8)

    def test_a_stored_row_without_date_gets_it_on_refresh(self):
        session = self.Session()
        session.add(EarningsTrend(asset_id=1, period="0q", period_end=None, eps_avg=Decimal("0.5")))
        session.commit()
        session.close()

        self.enricher._fetch_earnings_trend(1, _trend_ticker(), _PODD_INFO)

        session = self.Session()
        rows = session.query(EarningsTrend).filter_by(asset_id=1, period="0q").all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].period_end, date(2026, 12, 31))
        self.assertEqual(float(rows[0].eps_avg), 1.1)
        self.assertEqual(session.query(EarningsTrend).filter_by(asset_id=1).count(), 4)
        session.close()

    def test_no_estimates_is_reported_as_skipped(self):
        empty = pd.DataFrame()
        for eps, revenue in ((empty, empty), (None, None)):
            ticker = _trend_ticker()
            ticker.earnings_estimate, ticker.revenue_estimate = eps, revenue
            with self.subTest(eps=eps):
                with self.assertRaisesRegex(_StepSkipped, "Yahoo returned no estimates"):
                    self.enricher._fetch_earnings_trend(1, ticker, _PODD_INFO)
        self.assertEqual(self._rows(), {})

    def _stored(self):
        """Every stored column of the rows, per period."""
        return {
            period: {
                column.name: getattr(row, column.name)
                for column in EarningsTrend.__table__.columns
                if column.name != "id"
            }
            for period, row in self._rows().items()
        }

    def test_an_estimate_table_without_estimates_leaves_the_stored_rows(self):
        # yfinance builds a row per period even when Yahoo's estimate dicts are empty: the
        # table has the period labels as its index and no column (or only "currency").
        self.enricher._fetch_earnings_trend(1, _trend_ticker(), _PODD_INFO)
        stored = self._stored()
        self.assertEqual(stored["0y"]["period_end"], date(2026, 12, 31))
        periods = ["0q", "+1q", "0y", "+1y"]
        hollow = {
            "no column": pd.DataFrame(index=periods),
            "currency only": pd.DataFrame({"currency": "USD"}, index=periods),
        }

        for attribute in ("earnings_estimate", "revenue_estimate"):
            for shape, frame in hollow.items():
                with self.subTest(attribute=attribute, shape=shape):
                    ticker = _trend_ticker()
                    setattr(ticker, attribute, frame)

                    with self.assertRaisesRegex(_StepSkipped, "Yahoo returned no estimates"):
                        self.enricher._fetch_earnings_trend(1, ticker, _AAPL_INFO)

                    self.assertEqual(self._stored(), stored)


class TestEarningsTrendStep(_DatabaseTestCase):
    """The step inside enrich(): it gets info, and its outcome reaches the summary."""

    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)
        quarters = patch("financials.enrichment.yfinance_enricher.backfill_quarters")
        backfill = quarters.start()
        self.addCleanup(quarters.stop)

        async def no_quarters(*args, **kwargs):
            return 0

        backfill.side_effect = no_quarters

    def _enrich(self, ticker):
        with patch("financials.enrichment.yfinance_enricher.yf.Ticker", return_value=ticker):
            return asyncio.run(self.enricher.enrich(1, "PODD"))

    def test_enrich_dates_the_rows_from_its_info(self):
        ticker = _make_mock_ticker()
        ticker.info.update(_PODD_INFO)

        result = self._enrich(ticker)

        self.assertTrue(result["earnings_trend"])
        self.assertNotIn("earnings_trend", result["skipped"])
        session = self.Session()
        row = session.query(EarningsTrend).filter_by(asset_id=1, period="0y").one()
        self.assertEqual(row.period_end, date(2026, 12, 31))
        session.close()

    def test_enrich_without_info_still_stores_undated_rows(self):
        ticker = _make_mock_ticker()
        ticker.info = {}

        result = self._enrich(ticker)

        self.assertTrue(result["earnings_trend"])
        session = self.Session()
        rows = session.query(EarningsTrend).filter_by(asset_id=1).all()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r.period_end is None for r in rows))
        session.close()

    def test_no_estimates_is_skipped_not_a_success(self):
        ticker = _make_mock_ticker()
        ticker.earnings_estimate = ticker.revenue_estimate = pd.DataFrame()

        result = self._enrich(ticker)

        self.assertFalse(result["earnings_trend"])
        self.assertEqual(result["skipped"]["earnings_trend"], "Yahoo returned no estimates")
        self.assertEqual(result["errors"], [])

    def test_estimates_without_columns_are_skipped_and_keep_the_stored_rows(self):
        first = _make_mock_ticker()
        first.info.update(_PODD_INFO)
        self.assertTrue(self._enrich(first)["earnings_trend"])
        session = self.Session()
        before = {
            r.period: (r.period_end, r.eps_avg, r.revenue_avg) for r in session.query(EarningsTrend)
        }
        session.close()

        for attribute in ("earnings_estimate", "revenue_estimate"):
            with self.subTest(attribute=attribute):
                ticker = _make_mock_ticker()
                setattr(ticker, attribute, pd.DataFrame(index=["0q", "+1q", "0y", "+1y"]))

                result = self._enrich(ticker)

                self.assertFalse(result["earnings_trend"])
                self.assertEqual(result["skipped"]["earnings_trend"], "Yahoo returned no estimates")
                self.assertEqual(result["errors"], [])
                session = self.Session()
                after = {
                    r.period: (r.period_end, r.eps_avg, r.revenue_avg)
                    for r in session.query(EarningsTrend)
                }
                session.close()
                self.assertEqual(after, before)
                self.assertEqual(before["0y"][0], date(2026, 12, 31))

    def test_a_failure_reaches_the_errors(self):
        ticker = _make_mock_ticker()
        type(ticker).earnings_estimate = PropertyMock(side_effect=RuntimeError("Yahoo is down"))

        with self.assertLogs("financials.enrichment.yfinance_enricher", "ERROR"):
            result = self._enrich(ticker)

        self.assertFalse(result["earnings_trend"])
        self.assertIn("Yahoo is down", result["errors"])


# ---------------------------------------------------------------------------
# Test enrich() (orchestrator)
# ---------------------------------------------------------------------------


class TestEnrich(_DatabaseTestCase):
    def setUp(self):
        self.engine = _make_engine()
        self.db_service, self.Session = _make_db_service(self.engine)
        session = self.Session()
        _make_test_asset(session)
        session.close()
        self.enricher = YFinanceEnricher(self.db_service)
        # The quarter backfill asks stockanalysis.com. These tests are about the Yahoo steps, and
        # a test never talks to a real source (AGENTS.md rule 10): the step is stubbed here and
        # has its own tests in tests/test_stockanalysis_quarters.py.
        self._quarters = patch("financials.enrichment.yfinance_enricher.backfill_quarters")
        self.backfill = self._quarters.start()
        self.addCleanup(self._quarters.stop)

        async def no_quarters(*args, **kwargs):
            return 0

        self.backfill.side_effect = no_quarters

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_enrich_full(self, mock_yf_ticker_class):
        mock_yf_ticker_class.return_value = _make_mock_ticker()

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertTrue(result["profile"])
        self.assertTrue(result["highlights"])
        self.assertTrue(result["statements"])
        self.assertTrue(result["earnings"])
        self.assertTrue(result["ratings"])
        self.assertNotIn("esg", result)  # Yahoo no longer publishes ESG scores
        self.assertEqual(len(result["errors"]), 0)

    def test_the_quarter_backfill_runs_once_the_statements_are_stored(self):
        with patch(
            "financials.enrichment.yfinance_enricher.yf.Ticker", return_value=_make_mock_ticker()
        ):
            asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertEqual(self.backfill.call_count, 1)
        self.assertEqual(self.backfill.call_args.args[1:], (1, "AIR.PA"))

    def test_the_quarter_backfill_is_skipped_when_the_statements_failed(self):
        # A failed statement load leaves nothing to complete; the backfill would only add a
        # second error to the summary.
        def failing_fetch_statements(asset_id, t, info):
            raise RuntimeError("Simulated statement failure")

        self.enricher._fetch_statements = failing_fetch_statements
        with patch(
            "financials.enrichment.yfinance_enricher.yf.Ticker", return_value=_make_mock_ticker()
        ):
            result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertFalse(result["statements"])
        self.assertEqual(self.backfill.call_count, 0)

    def test_a_failing_quarter_backfill_is_reported_and_the_rest_stands(self):
        # The Yahoo steps succeeded; a source that cannot be reached must not turn the whole
        # enrichment into an exception - /fundamental/deep awaits enrich() and has to serve the
        # Yahoo data anyway. The answer is None, not 0: "nothing to add" is a result, "could not
        # ask" is not, and False == 0 would hide the difference.
        async def failing(*args, **kwargs):
            raise httpx.ConnectError("stockanalysis is unreachable")

        self.backfill.side_effect = failing
        with patch(
            "financials.enrichment.yfinance_enricher.yf.Ticker", return_value=_make_mock_ticker()
        ):
            result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertIsNone(result["quarters"])
        self.assertTrue(result["statements"])
        self.assertIn("quarters: stockanalysis is unreachable", result["errors"])

    def test_a_programming_error_in_the_backfill_is_not_swallowed(self):
        # Only the failures of the source itself are caught: an AttributeError there is a bug,
        # and a summary that reports it as "no quarters" would keep the bug out of sight.
        async def broken(*args, **kwargs):
            raise ValueError("a column that does not exist")

        self.backfill.side_effect = broken
        with patch(
            "financials.enrichment.yfinance_enricher.yf.Ticker", return_value=_make_mock_ticker()
        ):
            with self.assertRaises(ValueError):
                asyncio.run(self.enricher.enrich(1, "AIR.PA"))

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_enrich_partial_failure(self, mock_yf_ticker_class):
        """A failing method must not block the others."""
        mock_ticker = _make_mock_ticker()
        mock_yf_ticker_class.return_value = mock_ticker

        # Patch _fetch_earnings so that it raises
        original_fetch_earnings = self.enricher._fetch_earnings

        def failing_fetch_earnings(asset_id, t):
            raise RuntimeError("Simulated API error")

        self.enricher._fetch_earnings = failing_fetch_earnings

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertTrue(result["highlights"])
        self.assertTrue(result["statements"])
        self.assertFalse(result["earnings"])
        self.assertTrue(result["ratings"])
        self.assertGreater(len(result["errors"]), 0)

        # Restore
        self.enricher._fetch_earnings = original_fetch_earnings

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_info_is_read_once_for_every_step(self, mock_yf_ticker_class):
        """yfinance 1.7 gives parallel readers of .info one answer, the others get {}."""
        mock_ticker = _make_mock_ticker()
        info = mock_ticker.info
        info["financialCurrency"] = "EUR"
        info["sector"] = "Industrials"
        reads = []

        def read_info(_):
            reads.append(1)
            return info if len(reads) == 1 else {}

        type(mock_ticker).info = property(read_info)
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertEqual(len(reads), 1)
        self.assertEqual(result["skipped"], {})
        session = self.Session()
        self.assertEqual(session.query(FundamentalsHighlights).filter_by(asset_id=1).count(), 1)
        currencies = {row.currency for row in session.query(FinancialStatement)}
        self.assertEqual(currencies, {"EUR"})
        rating = session.query(AnalystRatings).filter_by(asset_id=1).one()
        self.assertEqual(rating.nb_analysts, 24)
        session.close()
        metadata = self.db_service.update_asset_profile_from_metadata.call_args.args[1]
        self.assertEqual(metadata["sector"], "Industrials")

    def _store_profiles(self):
        """The real profile write, on the test database."""
        repository = AssetRepository(self.engine, self.Session)
        self.db_service.update_asset_profile_from_metadata = (
            repository.update_asset_profile_from_metadata
        )
        session = self.Session()
        # As the CSV import stores it: catalogue ticker, no exchange.
        session.add(
            AssetListing(id=10, asset_id=1, ticker="AIR", exchange="", currency="", is_primary=True)
        )
        asset = session.get(Asset, 1)
        asset.sector = None
        asset.display_name = "Airbus (catalogue)"
        session.commit()
        session.close()
        return repository

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_profile_is_stored_for_the_verified_listing(self, mock_yf_ticker_class):
        self._store_profiles()
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update(
            {
                "symbol": "AIR.PA",
                "longName": "Airbus SE",
                "exchange": "PAR",
                "currency": "EUR",
                "sector": "Industrials",
                "industry": "Aerospace & Defense",
                "longBusinessSummary": "Airbus designs aircraft.",
                "isin": "NL0000235190",
            }
        )
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        self.assertTrue(result["profile"])
        session = self.Session()
        asset = session.get(Asset, 1)
        self.assertEqual(asset.sector, "Industrials")
        self.assertEqual(asset.industry, "Aerospace & Defense")
        self.assertEqual(asset.long_business_summary, "Airbus designs aircraft.")
        self.assertEqual(asset.display_name, "Airbus (catalogue)")  # existing values are kept
        # The symbol was verified for listing 10: its ticker need not be Yahoo's.
        listing = session.get(AssetListing, 10)
        self.assertEqual((listing.exchange, listing.currency), ("PAR", "EUR"))
        session.close()

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_profile_of_another_instrument_is_not_stored(self, mock_yf_ticker_class):
        self._store_profiles()
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update({"symbol": "AIR.PA", "sector": "Utilities", "isin": "FR0000000000"})
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        self.assertFalse(result["profile"])
        self.assertEqual(
            result["skipped"],
            {"profile": "Yahoo info belongs to another instrument (ISIN mismatch)"},
        )
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["highlights"])  # the other steps still run
        session = self.Session()
        self.assertIsNone(session.get(Asset, 1).sector)
        self.assertEqual(session.get(AssetListing, 10).exchange, "")
        session.close()

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_profile_of_another_quote_type_names_the_check(self, mock_yf_ticker_class):
        self._store_profiles()
        session = self.Session()
        session.get(Asset, 1).quote_type = "EQUITY"
        session.commit()
        session.close()
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update({"symbol": "AIR.PA", "quoteType": "ETF", "sector": "Utilities"})
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        self.assertFalse(result["profile"])
        self.assertEqual(
            result["skipped"]["profile"],
            "Yahoo info belongs to another instrument (quote type mismatch)",
        )

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_profile_with_nothing_left_to_fill_is_a_success(self, mock_yf_ticker_class):
        self._store_profiles()
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update(
            {"symbol": "AIR.PA", "exchange": "PAR", "currency": "EUR", "sector": "Industrials"}
        )
        mock_yf_ticker_class.return_value = mock_ticker
        asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        # The second run finds every field it could fill already filled.
        result = asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        self.assertTrue(result["profile"])
        self.assertNotIn("profile", result["skipped"])
        self.assertEqual(result["errors"], [])

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_profile_database_error_is_reported(self, mock_yf_ticker_class):
        from sqlalchemy.exc import OperationalError

        repository = self._store_profiles()
        broken = MagicMock()
        broken.get.side_effect = OperationalError("SELECT", {}, Exception("database is locked"))
        repository.get_session = lambda: broken
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update({"symbol": "AIR.PA", "sector": "Industrials"})
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

        self.assertFalse(result["profile"])
        self.assertNotIn("profile", result["skipped"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("database is locked", result["errors"][0])
        broken.rollback.assert_called_once()

    @patch("financials.enrichment.yfinance_enricher.yf.Ticker")
    def test_empty_info_is_reported_as_skipped(self, mock_yf_ticker_class):
        mock_ticker = _make_mock_ticker()
        mock_ticker.info = {"trailingPegRatio": None}
        mock_yf_ticker_class.return_value = mock_ticker

        result = asyncio.run(self.enricher.enrich(1, "AIR.PA"))

        self.assertFalse(result["profile"])
        self.assertFalse(result["highlights"])
        self.assertFalse(result["solvency"])
        self.assertEqual(
            result["skipped"],
            {
                "profile": "Yahoo returned no info",
                "highlights": "Yahoo returned no info",
                "statements_currency": "Yahoo returned no info",
                "ratings_nb_analysts": "Yahoo returned no info",
            },
        )
        self.assertEqual(result["errors"], [])
        # The steps that do not need info still run.
        self.assertTrue(result["statements"])
        self.assertTrue(result["earnings"])
        self.assertTrue(result["ratings"])
        self.assertTrue(result["earnings_trend"])
        session = self.Session()
        self.assertEqual(session.query(FundamentalsHighlights).filter_by(asset_id=1).count(), 0)
        self.assertGreater(session.query(FinancialStatement).filter_by(asset_id=1).count(), 0)
        rating = session.query(AnalystRatings).filter_by(asset_id=1).one()
        self.assertIsNone(rating.nb_analysts)
        self.assertEqual(rating.target_mean, Decimal("165.0"))
        session.close()

    def _enrich_with_sector_and_industry(self):
        mock_ticker = _make_mock_ticker()
        mock_ticker.info.update(
            {"symbol": "AIR.PA", "sector": "Industrials", "industry": "Aerospace & Defense"}
        )
        with patch("financials.enrichment.yfinance_enricher.yf.Ticker", return_value=mock_ticker):
            return asyncio.run(self.enricher.enrich(1, "AIR.PA", 10))

    def test_yahoo_sector_and_industry_are_not_stored_as_gics(self):
        """Yahoo publishes no GICS: its sector and industry go to the profile only."""
        self._store_profiles()

        result = self._enrich_with_sector_and_industry()

        self.assertTrue(result["profile"])
        self.assertNotIn("gics", result)
        session = self.Session()
        asset = session.get(Asset, 1)
        self.assertEqual((asset.sector, asset.industry), ("Industrials", "Aerospace & Defense"))
        gics = (asset.gic_sector, asset.gic_group, asset.gic_industry, asset.gic_sub_industry)
        self.assertEqual(gics, (None, None, None, None))
        session.close()

    def test_stored_gics_values_are_left_untouched(self):
        """Values written by earlier versions are neither overwritten nor cleared."""
        self._store_profiles()
        session = self.Session()
        asset = session.get(Asset, 1)
        asset.gic_sector = "Old sector"
        asset.gic_group = "Old group"
        asset.gic_industry = "Old industry"
        asset.gic_sub_industry = "Old sub-industry"
        session.commit()
        session.close()

        self._enrich_with_sector_and_industry()

        session = self.Session()
        asset = session.get(Asset, 1)
        gics = (asset.gic_sector, asset.gic_group, asset.gic_industry, asset.gic_sub_industry)
        self.assertEqual(gics, ("Old sector", "Old group", "Old industry", "Old sub-industry"))
        self.assertEqual(asset.sector, "Industrials")
        session.close()


if __name__ == "__main__":
    unittest.main()
