"""The FinanceToolkit inputs built from the answers of a Fonrex instance.

FinanceToolkit is not installed: the frames are checked against the format its
``Toolkit`` takes (two index levels, ticker and line, for the statements; two column
levels, field and ticker, for the prices), and the statements are read from the real
``GET /statements/{ticker}`` route on the fixed statements of the reference values.
"""

from datetime import date, datetime, timezone
from decimal import Decimal

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_ratios_route import DATA, FakeStatements, service

from financials.statement_years import SEC, YAHOO, StatementYear
from integrations.financetoolkit import fonrex_financetoolkit as ft
from main import app
from ratios.inputs import ConceptChange, Line
from valuation.currency import MINOR_UNITS


def line(value, source="sec", concept=None, derived=False):
    return {"value": value, "source": source, "concept": concept, "derived": derived}


def statements_answer(**extra):
    answer = {
        "ticker": "ACME",
        "years": [
            {
                "period_end": "2025-09-27",
                "currency": "USD",
                "lines": {
                    "revenue": line(100.0),
                    "gross_profit": line(40.0),
                    "operating_income": line(20.0),
                    "depreciation_amortization": line(5.0),
                    "operating_cashflow": line(30.0),
                    "capex": line(8.0),
                    "dividends_paid": line(3.0),
                    "stock_repurchases": line(4.0),
                    "total_debt": line(50.0, derived=True, concept="Borrowings + Leases"),
                    "cash_and_equivalents": line(12.0),
                    "total_equity": line(70.0),
                },
                "concept_changes": {
                    "ppe_net": {"previous": "PropertyPlantAndEquipmentNet", "current": "Other"}
                },
            },
            {
                "period_end": "2024-09-28",
                "currency": "USD",
                "lines": {"revenue": line(90.0), "interest_expense": line(2.0, "yahoo")},
            },
        ],
        "warnings": [],
    }
    answer.update(extra)
    return answer


def history_answer(currency="USD"):
    """A ``GET /ticker/{symbol}/history`` answer: bars at midnight UTC, most recent first."""
    return {
        "ticker": "ACME",
        "listing": {"ticker": "ACME", "currency": currency},
        "interval": "1D",
        "count": 2,
        "data": [
            {
                "time": f"{day}T00:00:00Z",
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "adj_close": price,
                "volume": 10,
                "dividend": dividend,
            }
            for day, price, dividend in (("2025-09-26", 150.0, 0.0), ("2025-09-25", 148.0, 2.0))
        ],
    }


class TestStatements:
    def test_the_lines_under_the_names_of_financetoolkit(self):
        frames, _ = ft.statement_frames("ACME", statements_answer())
        income, balance, cash = frames["income"], frames["balance"], frames["cash"]
        assert list(income.columns) == ["2025-09-27", "2024-09-28"]
        assert income.loc["Revenue", "2025-09-27"] == 100.0
        assert income.loc["Operating Income", "2025-09-27"] == income.loc["EBIT", "2025-09-27"]
        assert balance.loc["Total Shareholder Equity", "2025-09-27"] == 70.0
        assert balance.loc["Total Equity", "2025-09-27"] == 70.0
        assert cash.loc["Operating Cash Flow", "2025-09-27"] == 30.0
        assert income.loc["Interest Expense", "2024-09-28"] == 2.0

    def test_outflows_are_negative_and_expenses_positive(self):
        frames, _ = ft.statement_frames("ACME", statements_answer())
        cash = frames["cash"]
        assert cash.loc["Capital Expenditure", "2025-09-27"] == -8.0
        assert cash.loc["Property, Plant and Equipment", "2025-09-27"] == -8.0
        assert cash.loc["Dividends Paid", "2025-09-27"] == -3.0
        assert cash.loc["Common Stock Purchased", "2025-09-27"] == -4.0
        assert frames["income"].loc["Depreciation and Amortization", "2025-09-27"] == 5.0

    def test_a_net_inflow_keeps_its_sign(self):
        answer = statements_answer()
        answer["years"][0]["lines"]["capex"] = line(-8.0)
        frames, _ = ft.statement_frames("ACME", answer)
        assert frames["cash"].loc["Capital Expenditure", "2025-09-27"] == 8.0
        # The same capex as the free cash flow reads: 30 - (-8).
        assert frames["cash"].loc["Free Cash Flow", "2025-09-27"] == 38.0

    def test_computed_lines_only_from_lines_all_published(self):
        frames, _ = ft.statement_frames("ACME", statements_answer())
        income, balance, cash = frames["income"], frames["balance"], frames["cash"]
        assert income.loc["Cost of Goods Sold", "2025-09-27"] == 60.0
        assert income.loc["EBITDA", "2025-09-27"] == 25.0
        assert cash.loc["Free Cash Flow", "2025-09-27"] == 22.0
        # Short-term investments not published count as zero, as in the ratios.
        assert balance.loc["Net Debt", "2025-09-27"] == 38.0
        # 2024: revenue without gross profit gives no cost of goods sold.
        assert pd.isna(income.loc["Cost of Goods Sold", "2024-09-28"])
        assert "Goodwill and Intangible Assets" not in balance.index

    def test_a_line_not_published_is_absent_never_zero(self):
        frames, _ = ft.statement_frames("ACME", statements_answer())
        assert "Inventory" not in frames["balance"].index
        assert pd.isna(frames["income"].loc["Gross Profit", "2024-09-28"])

    def test_preferred_stock_is_zero_each_year_and_said(self):
        frames, warnings = ft.statement_frames("ACME", statements_answer())
        assert list(frames["balance"].loc["Preferred Stock"]) == [0.0, 0.0]
        assert (
            "ACME: Preferred Stock written as 0 for 2025-09-27, 2024-09-28, as in the "
            "enterprise value and price to book of Fonrex, which has no figure for it"
        ) in warnings

    def test_minority_interests_are_zero_only_when_not_published(self):
        answer = statements_answer()
        answer["years"][0]["lines"]["minority_interest"] = line(6.0)
        frames, warnings = ft.statement_frames("ACME", answer)
        assert list(frames["balance"].loc["Minority Interest"]) == [6.0, 0.0]
        assert (
            "ACME: Minority Interest written as 0 for 2024-09-28, as in the enterprise value "
            "and price to book of Fonrex, which has no figure for it"
        ) in warnings

    def test_no_year_no_preferred_stock(self):
        frames, warnings = ft.statement_frames("ACME", statements_answer(years=[]))
        assert frames["balance"].empty
        assert not any("Preferred Stock" in text for text in warnings)

    def test_what_the_reader_must_know(self):
        answer = statements_answer(financial_company=True, warnings=["no SEC filer"])
        answer["years"][1]["currency"] = "EUR"
        _, warnings = ft.statement_frames("ACME", answer)
        assert warnings[0] == "ACME: no SEC filer"
        assert any("several currencies (EUR, USD)" in text for text in warnings)
        assert any("a bank or an insurer" in text for text in warnings)
        assert "ACME 2025-09-27: derived by Fonrex: total_debt" in warnings
        assert (
            "ACME 2025-09-27: ppe_net read from Other instead of "
            "PropertyPlantAndEquipmentNet the year before"
        ) in warnings


class TestPrices:
    def test_daily_prices_oldest_first(self):
        frame, warnings = ft.price_frame("ACME", history_answer(), "USD")
        assert list(frame.index) == [pd.Timestamp("2025-09-25"), pd.Timestamp("2025-09-26")]
        assert list(frame.columns) == [
            *("Open", "High", "Low", "Close", "Adj Close", "Volume", "Dividends")
        ]
        assert list(frame["Dividends"]) == [2.0, 0.0]
        assert warnings == []

    @pytest.mark.parametrize("currency", ["GBp", "GBX"])
    def test_pence_are_divided_into_pounds(self, currency):
        frame, warnings = ft.price_frame("ACME", history_answer(currency), "GBP")
        assert frame["Adj Close"].iloc[-1] == 1.5
        assert list(frame["Dividends"]) == [0.02, 0.0]
        assert frame["Volume"].iloc[-1] == 10
        assert warnings == ["ACME: prices in GBX divided by 100 into GBP"]

    def test_prices_and_statements_in_two_currencies_are_said(self):
        _, warnings = ft.price_frame("ACME", history_answer("USD"), "EUR")
        assert warnings == [
            "ACME: prices in USD, statements in EUR: the valuation ratios of "
            "FinanceToolkit would mix both currencies"
        ]

    def test_the_day_is_the_session_date_with_or_without_a_zone(self):
        answer = history_answer()
        answer["data"][0]["time"] = "2025-09-26T00:00:00"
        frame, _ = ft.price_frame("ACME", answer, "USD")
        assert list(frame.index) == [pd.Timestamp("2025-09-25"), pd.Timestamp("2025-09-26")]

    def test_a_price_not_stored_is_nan_never_zero(self):
        answer = history_answer()
        answer["data"][0].update(open=None, high=None, low=None, adj_close=None)
        frame, _ = ft.price_frame("ACME", answer, "USD")
        latest = frame.loc[pd.Timestamp("2025-09-26")]
        assert latest[["Open", "High", "Low"]].isna().all()
        # An adjusted close not stored is the close, as /eod gives it.
        assert latest["Adj Close"] == latest["Close"] == 150.0

    def test_an_unknown_dividend_is_nan_never_zero(self):
        answer = history_answer()
        answer["data"][0]["dividend"] = None
        frame, _ = ft.price_frame("ACME", answer, "USD")
        assert frame["Dividends"].iloc[0] == 2.0
        assert pd.isna(frame["Dividends"].iloc[-1])

    def test_no_prices(self):
        frame, warnings = ft.price_frame("ACME", {"data": []})
        assert frame.empty
        assert warnings == [
            "ACME: no daily prices stored: ingest them with POST /historical/ingest "
            "and a full-access key"
        ]

    def test_the_minor_units_are_those_of_fonrex(self):
        assert {
            code: (major, Decimal(factor)) for code, (major, factor) in ft.MINOR_UNITS.items()
        } == (MINOR_UNITS)


class TestToolkitInputs:
    def test_the_format_toolkit_takes(self):
        inputs = ft.toolkit_inputs(
            {"ACME": statements_answer(), "OTHER": statements_answer()},
            {"ACME": history_answer(), "OTHER": history_answer()},
        )
        assert inputs.tickers == ["ACME", "OTHER"]
        for frame in (inputs.balance, inputs.income, inputs.cash):
            assert frame.index.nlevels == 2
            assert set(frame.index.get_level_values(0)) == {"ACME", "OTHER"}
        assert inputs.income.loc[("ACME", "Revenue"), "2025-09-27"] == 100.0
        assert inputs.historical.columns.nlevels == 2
        assert inputs.historical[("Adj Close", "OTHER")].iloc[-1] == 150.0
        assert inputs.start_date == "2023-09-29"

    def test_known_dividends_reach_the_toolkit_without_a_warning(self):
        inputs = ft.toolkit_inputs({"ACME": statements_answer()}, {"ACME": history_answer()})
        assert list(inputs.historical[("Dividends", "ACME")]) == [2.0, 0.0]
        assert not any("dividends per share" in text for text in inputs.warnings)

    def test_dividends_known_for_no_ticker_are_left_out(self):
        # FinanceToolkit adds NaN dividends up to 0: it would give a yield of 0.
        unknown, former = history_answer(), history_answer()
        for bar in unknown["data"]:
            bar["dividend"] = None
        for bar in former["data"]:  # an instance older than the field
            del bar["dividend"]
        inputs = ft.toolkit_inputs(
            {"ACME": statements_answer(), "OTHER": statements_answer()},
            {"ACME": unknown, "OTHER": former},
        )
        assert "Dividends" not in inputs.historical.columns.get_level_values(0)
        assert (
            "ACME, OTHER: dividends per share unknown, no dividend yield: ingest the prices "
            "again with POST /historical/ingest and a full-access key"
        ) in inputs.warnings

    def test_the_days_of_unknown_dividends_are_said(self):
        partly = history_answer()
        partly["data"][0]["dividend"] = None
        inputs = ft.toolkit_inputs(
            {"ACME": statements_answer(), "OTHER": statements_answer()},
            {"ACME": history_answer(), "OTHER": partly},
        )
        assert pd.isna(inputs.historical[("Dividends", "OTHER")].iloc[-1])
        said = [text for text in inputs.warnings if "dividends per share" in text]
        assert said == [
            "OTHER: dividends per share unknown on 1 day(s) from 2025-09-26 to 2025-09-26: "
            "FinanceToolkit counts them as 0, so its dividend yield is too low or 0 there: "
            "ingest the prices again with POST /historical/ingest and a full-access key"
        ]

    def test_the_arguments_set_up_no_download(self):
        inputs = ft.toolkit_inputs({"ACME": statements_answer()}, {"ACME": history_answer()})
        kwargs = inputs.toolkit_kwargs()
        assert (kwargs["api_key"], kwargs["use_cached_data"], kwargs["benchmark_ticker"]) == (
            "",
            False,
            None,
        )
        assert kwargs["start_date"] == "2023-09-29"
        assert kwargs["historical"] is inputs.historical

    def test_a_ticker_without_prices_gets_empty_ones(self):
        # FinanceToolkit computes the market ratios of no ticker when one is missing.
        inputs = ft.toolkit_inputs(
            {"ACME": statements_answer(), "OTHER": statements_answer()}, {"ACME": history_answer()}
        )
        assert inputs.historical[("Close", "ACME")].iloc[-1] == 150.0
        assert inputs.historical[("Close", "OTHER")].isna().all()
        assert list(inputs.historical.index) == list(inputs.historical[("Close", "ACME")].index)
        # A column missing for one ticker takes the dividend yield away from all.
        assert inputs.historical[("Dividends", "OTHER")].isna().all()
        assert list(inputs.historical[("Dividends", "ACME")]) == [2.0, 0.0]
        assert not any("dividends per share" in text for text in inputs.warnings)
        assert "OTHER: no daily prices read" in inputs.warnings
        assert (
            "OTHER: prices left empty, so that FinanceToolkit downloads none: "
            "no market ratio for it"
        ) in inputs.warnings

    def test_no_prices_at_all_still_give_a_frame(self):
        # An empty frame would make FinanceToolkit download the prices of every ticker.
        inputs = ft.toolkit_inputs({"ACME": statements_answer()}, {})
        assert not inputs.historical.empty
        assert list(inputs.historical.index) == [
            pd.Timestamp("2024-09-28"),
            pd.Timestamp("2025-09-27"),
        ]
        assert inputs.historical.isna().all().all()

    def test_no_ticker(self):
        with pytest.raises(ValueError, match="No ticker with statements: none asked"):
            ft.toolkit_inputs({}, {})


class FakeQuery:
    """The stored bars of the listing, as ``QueryService.get_history`` reads them."""

    def __init__(self):
        self.without_prices = set()

    async def get_history(self, ticker, start_date=None, end_date=None, interval="1D", **_):
        if ticker in self.without_prices:
            return []
        return [
            {
                "time": datetime(2025, 9, day, tzinfo=timezone.utc),
                "open": None,
                "high": price,
                "low": price,
                "close": price,
                "adj_close": None,
                "volume": 10,
            }
            for day, price in ((26, 150.0), (25, 148.0))
        ]

    async def get_listing(self, ticker, currency=None, exchange=None, isin=None):
        return {"ticker": ticker, "isin": None, "currency": "USD", "exchange": "XNAS"}


class InstanceClient:
    """The instance: ``/statements`` and ``/ticker/{symbol}/history`` answered by the real
    routes."""

    def __init__(self, client, query):
        self.client = client
        self.query = query
        self.calls = []

    @property
    def without_prices(self):
        return self.query.without_prices

    def get(self, url, *, params=None):
        self.calls.append((url, dict(params or {})))
        return self.client.get(url, params=params)


@pytest.fixture
def instance():
    names = ("ratios_service", "query_service", "redis_client", "db_available")
    originals = {name: getattr(app.state, name, None) for name in names}
    with TestClient(app) as test_client:
        started = {name: getattr(app.state, name, None) for name in names}
        query = FakeQuery()
        app.state.ratios_service = service()
        app.state.query_service = query
        app.state.redis_client = None
        app.state.db_available = True
        yield InstanceClient(test_client, query)
        for name, value in started.items():
            setattr(app.state, name, value)
    for name, value in originals.items():
        setattr(app.state, name, value)


class TestFromTheInstance:
    def test_the_statements_route_feeds_the_toolkit(self, instance):
        inputs = ft.fetch_inputs(instance, ["XYZ"], years=3)
        latest = DATA["years"]["2025-12-31"]
        income = inputs.income.loc["XYZ"]
        assert list(income.columns) == ["2025-12-31", "2024-12-31", "2023-12-31"]
        assert income.loc["Revenue", "2025-12-31"] == pytest.approx(latest["revenue"])
        assert inputs.cash.loc[("XYZ", "Capital Expenditure"), "2025-12-31"] == pytest.approx(
            -latest["capex"]
        )
        assert inputs.balance.loc[("XYZ", "Minority Interest"), "2025-12-31"] == pytest.approx(
            latest["minority_interest"]
        )
        prices = inputs.historical.xs("XYZ", axis=1, level=1)
        assert list(prices.index) == [pd.Timestamp("2025-09-25"), pd.Timestamp("2025-09-26")]
        assert prices["Open"].isna().all()
        assert prices["Adj Close"].iloc[-1] == 150.0
        assert instance.calls == [
            ("/statements/XYZ", {"years": 3}),
            ("/ticker/XYZ/history", {"interval": "1D"}),
        ]

    def test_the_listing_chosen_is_asked(self, instance):
        ft.fetch_inputs(instance, ["XYZ"], listings={"XYZ": {"exchange": "XNYS"}})
        assert instance.calls[0] == ("/statements/XYZ", {"years": 10, "exchange": "XNYS"})
        assert instance.calls[1] == ("/ticker/XYZ/history", {"interval": "1D", "exchange": "XNYS"})

    def test_a_derived_line_and_a_changed_concept_reach_the_warnings(self, instance):
        year = StatementYear(
            date(2025, 12, 31),
            "EUR",
            SEC,
            {
                "revenue": Line(Decimal("10"), SEC, "Revenue"),
                "income_before_tax": Line(Decimal("3"), SEC, "a + b", derived=True),
                "inventory": Line(Decimal("2"), YAHOO),
            },
            concept_changes={"ppe_net": ConceptChange("A", "B")},
        )
        app.state.ratios_service = service(FakeStatements(years=[year]))
        inputs = ft.fetch_inputs(instance, ["XYZ"])
        assert "XYZ 2025-12-31: derived by Fonrex: income_before_tax" in inputs.warnings
        assert "XYZ 2025-12-31: ppe_net read from B instead of A the year before" in inputs.warnings
        assert any("prices in USD, statements in EUR" in text for text in inputs.warnings)

    def test_a_ticker_without_prices_is_kept(self, instance):
        instance.without_prices.add("XYZ")
        inputs = ft.fetch_inputs(instance, ["XYZ"])
        assert inputs.tickers == ["XYZ"]
        assert inputs.historical[("Close", "XYZ")].isna().all()
        assert (
            "XYZ: no daily prices stored: ingest them with POST /historical/ingest "
            "and a full-access key"
        ) in inputs.warnings
        # The read-only route: /eod would ingest the listing with a read-only key.
        assert not any(url.startswith("/eod/") for url, _ in instance.calls)

    def test_a_ticker_without_statements_is_left_out(self, instance):
        app.state.ratios_service = service(FakeStatements(years=[]))
        with pytest.raises(ValueError, match="XYZ: no statements: "):
            ft.fetch_inputs(instance, ["XYZ"])
        # Its prices are not asked.
        assert [url for url, _ in instance.calls] == ["/statements/XYZ"]

    def test_the_ticker_is_quoted_in_the_path(self, instance):
        app.state.ratios_service = service(FakeStatements(years=[]))
        with pytest.raises(ValueError):
            ft.fetch_inputs(instance, ["BRK/B"])
        assert instance.calls[0][0] == "/statements/BRK%2FB"

    def test_an_error_of_the_instance_is_raised(self, instance):
        app.state.ratios_service = None
        with pytest.raises(Exception, match="503 Service Unavailable"):
            ft.fetch_inputs(instance, ["XYZ"])
