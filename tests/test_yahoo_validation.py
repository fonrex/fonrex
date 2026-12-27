"""Yahoo's figures go through the checks of ``/fundamental`` (issue #109).

The answers are real ones of ``yfinance`` (``tests/fixtures/providers/yahoo``), read by the
real provider, runner and formatter: a payload written by hand under the names of the
checks (``dividend_yield``) hid that no figure of Yahoo was checked.
"""

import copy
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from financials import formatter
from financials.formatter import LIKE_FOR_LIKE_PROVIDERS, FinancialsFormatter
from financials.models import FinancialMetrics
from financials.provider_runner import FinancialProviderRunner
from financials.providers import yfinance_provider
from financials.providers.yfinance_provider import YFinanceProvider
from monitoring.canary_monitor import CanaryMonitor
from monitoring.figures import (
    OTHER_QUANTITIES,
    PROVIDER_FIELD_KEYS,
    YAHOO_CHECKED_FIELDS,
    clear_figure,
    quantity_of,
    read_figure,
    to_number,
)
from monitoring.units import PROVIDER_PERCENT_FIELDS
from monitoring.validation_layer import FIELD_RANGES, ValidationLayer
from schemas.monitoring import HealthStatus

FIXTURES = Path(__file__).parent / "fixtures/providers/yahoo"
# Stored columns named otherwise than the checked field of the same quantity
STORED_NAMES = {"eps_trailing", "diluted_eps_ttm", "net_margin", "target_mean"}


def yahoo_info(symbol: str) -> dict:
    return json.loads((FIXTURES / f"info_{symbol}.json").read_text())


class RecordingRepository:
    def __init__(self):
        self.entries = []

    async def save_validation_logs(self, entries):
        self.entries.extend(entries)


async def run(monkeypatch, info: dict, repository=None, **scraped) -> dict:
    """The checked results of a request answered by Yahoo and scraped providers."""
    ticker = MagicMock(info=info, isin="-", institutional_holders=None, mutualfund_holders=None)
    monkeypatch.setattr(yfinance_provider.yf, "Ticker", lambda symbol: ticker)

    def answering(figures):
        class Provider:
            async def get_financials(self, ticker):
                return FinancialMetrics(**figures)

        return Provider

    classes = {name: answering(figures) for name, figures in scraped.items()}
    classes["YahooFinance"] = YFinanceProvider
    runner = FinancialProviderRunner(
        {name: {"type": "async", "class": cls} for name, cls in classes.items()},
        validation_layer=ValidationLayer(repository),
    )
    # Named, so that the fields the model does not declare (currency) are kept
    results, _ = await runner.run(info["symbol"], None, list(classes), {})
    return results


def changed(symbol: str, **figures) -> dict:
    return {**yahoo_info(symbol), **figures}


class TestDeclarations:
    def test_every_served_figure_with_a_range_is_checked(self):
        sections = (
            formatter.HIGHLIGHTS,
            formatter.VALUATION,
            formatter.SHARES_STATS,
            formatter.TECHNICALS,
            formatter.SPLITS_DIVIDENDS,
            formatter.ANALYST_RATINGS,
        )
        unchecked = {
            field.yahoo
            for section in sections
            for field in section.values()
            if field.yahoo
            and (field.stored in FIELD_RANGES or field.stored in STORED_NAMES)
            and field.yahoo not in YAHOO_CHECKED_FIELDS
        }
        assert not unchecked, f"Add {sorted(unchecked)} to PROVIDER_FIELD_KEYS"
        # Served by Yahoo only, without a stored column
        assert YAHOO_CHECKED_FIELDS["targetMeanPrice"] == "target_price"
        assert YAHOO_CHECKED_FIELDS["forwardEps"] == "eps_forward"

    def test_every_declared_field_has_a_range(self):
        for provider, fields in (*PROVIDER_FIELD_KEYS.items(), *OTHER_QUANTITIES.items()):
            assert provider in PROVIDER_PERCENT_FIELDS
            assert not set(fields) - set(FIELD_RANGES)

    def test_the_keys_are_those_of_a_real_answer(self):
        info = yahoo_info("AAPL")
        for field, keys in PROVIDER_FIELD_KEYS["YahooFinance"].items():
            assert any(key in info for key in keys), field

    def test_a_fallback_is_a_trailing_figure(self):
        """What the document serves in place of a Yahoo figure is what it is compared with."""
        for provider in LIKE_FOR_LIKE_PROVIDERS:
            others = OTHER_QUANTITIES.get(provider, {})
            assert not {"pe_ratio", "eps", "dividend_yield"} & set(others)


class TestRealAnswers:
    @pytest.mark.parametrize("symbol", ["AAPL", "ULVR.L"])
    async def test_a_real_answer_is_kept_whole_with_its_keys_and_units(self, monkeypatch, symbol):
        info = yahoo_info(symbol)
        repository = RecordingRepository()

        results = await run(monkeypatch, copy.deepcopy(info), repository)

        kept = results["YahooFinance"]
        assert {key: kept.get(key) for key in info} == info
        statuses = {entry["field"]: entry["status"] for entry in repository.entries}
        for field in PROVIDER_FIELD_KEYS["YahooFinance"]:
            known = read_figure("YahooFinance", info, field) is not None
            assert statuses[field] == ("ok" if known else "null"), field

    async def test_the_yield_is_checked_as_a_ratio(self, monkeypatch):
        repository = RecordingRepository()

        results = await run(monkeypatch, yahoo_info("AAPL"), repository)

        entry = next(e for e in repository.entries if e["field"] == "dividend_yield")
        assert entry["value_received"] == Decimal("0.0031")
        assert results["YahooFinance"]["dividendYield"] == 0.31
        document = FinancialsFormatter.to_eodhd(results)
        assert document["Highlights"]["DividendYield"] == 0.0031


class TestRejectedFiguresAreNotServed:
    async def test_out_of_range_goes_to_the_next_source(self, monkeypatch):
        results = await run(
            monkeypatch,
            changed("AAPL", trailingPE=5000.0),
            Barrons={"pe_ratio": 38.2},
            Marketwatch={"pe_ratio": 38.3},
        )

        document = FinancialsFormatter.to_eodhd(results)

        assert document["Highlights"]["PERatio"] == 38.2
        assert document["Sources"]["Highlights"]["PERatio"] == "Barrons"
        assert document["Sources"]["Valuation"]["TrailingPE"] == "Barrons"

    async def test_an_outlier_goes_to_the_next_source(self, monkeypatch):
        results = await run(
            monkeypatch,
            changed("AAPL", trailingPE=120.0),
            Barrons={"pe_ratio": 38.2},
            Marketwatch={"pe_ratio": 38.3},
        )

        document = FinancialsFormatter.to_eodhd(results)

        assert results["YahooFinance"]["trailingPE"] is None
        assert document["Sources"]["Highlights"]["PERatio"] == "Barrons"

    async def test_a_figure_is_cleared_under_each_of_its_keys(self, monkeypatch):
        """The check cleared ``eps``; the document read ``trailingEps``."""
        results = await run(monkeypatch, changed("AAPL", trailingEps=50000.0, payoutRatio=99.0))

        yahoo = results["YahooFinance"]
        assert yahoo["eps"] is None and yahoo["trailingEps"] is None
        assert yahoo["epsTrailingTwelveMonths"] is None
        assert yahoo["payout_ratio"] is None and yahoo["payoutRatio"] is None
        document = FinancialsFormatter.to_eodhd(results)
        assert document["Highlights"]["EarningsShare"] is None
        assert document["Highlights"]["DilutedEpsTTM"] is None
        assert document["SplitsDividends"]["PayoutRatio"] is None
        assert "EarningsShare" not in document["Sources"]["Highlights"]

    async def test_an_infinite_figure_is_rejected_and_logged_without_value(self, monkeypatch):
        repository = RecordingRepository()

        results = await run(monkeypatch, changed("AAPL", trailingPE="Infinity"), repository)

        assert results["YahooFinance"]["trailingPE"] is None
        entry = next(e for e in repository.entries if e["field"] == "pe_ratio")
        assert (entry["status"], entry["value_received"]) == ("out_of_range", None)

    async def test_yahoo_takes_part_in_the_consensus_on_the_others(self, monkeypatch):
        results = await run(
            monkeypatch,
            yahoo_info("AAPL"),
            Barrons={"pe_ratio": 38.2},
            Marketwatch={"pe_ratio": 3.8},
        )

        assert results["Marketwatch"]["pe_ratio"] is None
        assert results["YahooFinance"]["trailingPE"] == 38.49332


class TestStoredFigures:
    """The database holds earlier Yahoo answers, written without any check."""

    async def test_the_rejected_figure_does_not_come_back_from_the_database(self, monkeypatch):
        results = await run(
            monkeypatch,
            changed("AAPL", trailingPE=120.0),
            Barrons={"pe_ratio": 38.2},
            Marketwatch={"pe_ratio": 38.3},
        )

        document = FinancialsFormatter.to_eodhd({**results, "highlights": {"pe_ratio": 119.0}})
        assert document["Sources"]["Highlights"]["PERatio"] == "Barrons"

        document = FinancialsFormatter.to_eodhd({**results, "highlights": {"pe_ratio": 37.0}})
        assert document["Highlights"]["PERatio"] == 37.0
        assert document["Sources"]["Highlights"]["PERatio"] == "database"

    @pytest.mark.parametrize(("stored", "served"), [(120.0, None), (26.0, 26.0)])
    async def test_two_sources_that_reject_each_other_still_judge_it(
        self, monkeypatch, stored, served
    ):
        """Both are cleared: nothing was left to compare the stored figure with."""
        results = await run(
            monkeypatch, changed("AAPL", trailingPE=120.0), GoogleFinance={"pe_ratio": 25.0}
        )
        assert results["YahooFinance"]["trailingPE"] is None
        assert results["GoogleFinance"]["pe_ratio"] is None
        # The raw answer does not show the figure removed.
        assert "25.0" not in json.dumps(results["GoogleFinance"])

        document = FinancialsFormatter.to_eodhd({**results, "highlights": {"pe_ratio": stored}})

        assert document["Highlights"]["PERatio"] == served

    def test_a_stored_yield_is_already_a_ratio(self):
        """0.60 is 60 %, out of range; divided by 100 again, it would pass."""
        for stored, served in ((0.0031, 0.0031), (0.60, None)):
            document = FinancialsFormatter.to_eodhd({"highlights": {"dividend_yield": stored}})
            assert document["Highlights"]["DividendYield"] == served

    def test_a_stored_figure_out_of_range_is_not_served(self):
        document = FinancialsFormatter.to_eodhd(
            {
                "highlights": {"pe_ratio": 5000.0, "eps_trailing": 8.0},
                "YahooFinance": {"error": "timeout"},
                "Barrons": {"error": "timeout", "pe_ratio": 20.0},
                # No currency on Yahoo's side: the amounts are not compared
                "Marketwatch": {"eps": 800.0},
            }
        )

        assert document["Highlights"]["PERatio"] is None
        assert document["Highlights"]["EarningsShare"] == 8.0


class TestOnlyTheSameQuantitiesAreCompared:
    async def test_estimates_do_not_reject_a_trailing_figure(self, monkeypatch):
        """A company whose profit recovers: trailing P/E 90, 30 on this year's estimate."""
        results = await run(
            monkeypatch,
            changed("AAPL", trailingPE=90.0),
            Boursorama={"pe_ratio": 30.0},
            ZoneBourse={"pe_ratio": 31.0},
        )

        assert results["YahooFinance"]["trailingPE"] == 90.0
        assert results["Boursorama"]["pe_ratio"] == 30.0
        assert results["ZoneBourse"]["pe_ratio"] == 31.0

    async def test_the_margin_of_a_quarter_is_not_the_one_of_twelve_months(self, monkeypatch):
        results = await run(monkeypatch, yahoo_info("AAPL"), GoogleFinance={"profit_margin": 2.0})

        assert results["YahooFinance"]["profitMargins"] == yahoo_info("AAPL")["profitMargins"]
        assert results["GoogleFinance"]["profit_margin"] == 2.0

    async def test_amounts_are_compared_in_the_same_currency_only(self, monkeypatch):
        info = yahoo_info("ULVR.L")
        others = {"eps": info["trailingEps"] * 100, "week_52_high": info["fiftyTwoWeekHigh"]}

        results = await run(
            monkeypatch,
            info,
            Barrons={"currency": "GBX", **others},
            Marketwatch={"currency": "GBX", **others},
            Investing={"currency": "GBX", "week_52_high": 55.26},
        )

        # Earnings in pounds against pence: not compared, none rejected.
        assert results["YahooFinance"]["trailingEps"] == info["trailingEps"]
        assert results["Barrons"]["eps"] == others["eps"]
        # Prices in pence on both sides (GBp is GBX): compared.
        assert results["YahooFinance"]["fiftyTwoWeekHigh"] == info["fiftyTwoWeekHigh"]
        assert results["Investing"]["week_52_high"] is None

    async def test_amounts_of_unknown_currency_are_not_compared(self):
        """Without ``provider``, the runner leaves the currency of the scraped pages out."""
        results = await ValidationLayer().validate_results(
            "ULVR.L", {"Barrons": {"eps": 369.0}, "Investing": {"eps": 3.69}}
        )

        assert results == {"Barrons": {"eps": 369.0}, "Investing": {"eps": 3.69}}

    def test_yahoo_gives_the_earnings_per_share_of_london_in_pounds(self):
        info = yahoo_info("ULVR.L")

        assert info["currency"] == "GBp"
        assert info["currentPrice"] / 100 / info["trailingEps"] == pytest.approx(
            info["trailingPE"], rel=1e-3
        )
        assert quantity_of("YahooFinance", info, "eps") == ("trailing", "GBP")
        assert quantity_of("YahooFinance", info, "target_price") == ("trailing", "GBX")


def test_a_boolean_is_not_a_figure():
    assert to_number(True) is None
    assert to_number(False) is None


def test_a_figure_of_an_object_is_cleared_where_it_exists():
    metrics = FinancialMetrics(eps=3.0)

    clear_figure("YahooFinance", metrics, "eps")

    assert metrics.eps is None
    assert not hasattr(metrics, "trailingEps")

    answer = {"trailingEps": 3.0}
    clear_figure("YahooFinance", answer, "eps")
    assert answer == {"trailingEps": None}


def test_the_canary_reports_an_infinite_figure_without_storing_it():
    result = CanaryMonitor()._check_canary_value(
        "YahooFinance", "TSLA", "pe_ratio", Decimal("Infinity"), 30.0, 800.0
    )

    assert result.status == HealthStatus.out_of_range
    assert result.value_received is None and result.deviation_pct is None


async def test_the_canary_reads_the_keys_of_yahoo(monkeypatch):
    from monitoring import canary_monitor

    class Provider:
        async def get_financials(self, ticker):
            return FinancialMetrics(**yahoo_info("AAPL"))

    ranges = {"pe_ratio": (20.0, 45.0), "dividend_yield": (0.003, 0.01)}
    monkeypatch.setattr(canary_monitor, "_get_provider_class", lambda name: Provider)
    monkeypatch.setattr(canary_monitor, "CANARY_ASSETS", {"AAPL": ranges})

    results = await CanaryMonitor().run_provider("YahooFinance")

    assert [result.status for result in results] == [HealthStatus.ok] * 2
