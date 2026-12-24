"""The statements, ratios and scores of a listing, and GET /statements/{ticker},
GET /ratios/{ticker} and GET /scores/{ticker}.

The statements are the fixed ones of ``tests/fixtures/ratios/statements.json`` (those of
the FinanceToolkit reference values), read as the port gives them; the database is
replaced by fakes of the reader and of the prices.
"""

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from financials.statement_years import (
    FILING_ONLY_LINES,
    LINES,
    SEC,
    YAHOO,
    StatementYear,
    merge_years,
)
from financials.statement_years_reader import StoredStatements
from financials.xbrl_mapping import Figure, FiscalYear
from main import app
from models import FinancialStatement
from ratios.estimates import Estimate
from ratios.inputs import ConceptChange, Line, MarketInputs
from ratios.market import market_inputs
from valuation.fiscal_year_prices import LastClose, Listing
from valuation.ratios_service import RatiosError, RatiosService

FIXTURE = Path(__file__).parent / "fixtures" / "ratios" / "statements.json"
DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
LAST = date(2025, 12, 31)


def filing_years(currency="USD") -> list[FiscalYear]:
    return [
        FiscalYear(
            date.fromisoformat(end),
            currency,
            {
                name: Figure(Decimal(str(value)), "us-gaap", name, currency, "x", "10-K", LAST)
                for name, value in lines.items()
            },
            classified_balance_sheet=True,
        )
        for end, lines in sorted(DATA["years"].items(), reverse=True)
    ]


class FakeStatements:
    def __init__(self, years=None, warnings=(), financial=False):
        self.years = merge_years(filing_years(), SEC, []) if years is None else years
        self.warnings = list(warnings)
        self.financial = financial

    async def read(self, asset_id, ticker):
        return StoredStatements(
            self.years, SEC if self.years else None, self.financial, self.warnings
        )


class FakeRates:
    def __init__(self, rates=None):
        self.by_pair = rates or {}

    async def rates(self, base, quote, start=None, end=None):
        return self.by_pair.get((base, quote), {})


class FakePrices:
    def __init__(
        self, listing=True, price=Decimal(str(DATA["market"]["price"])), fx=None, currency="USD"
    ):
        self.found = listing
        self.price = price
        self.fx_rates = fx
        self.currency = currency

    async def listing(self, ticker, currency, exchange, isin):
        if not self.found:
            return None
        return Listing(1, 2, ticker.upper(), "US0000000001", self.currency, "XNYS")

    async def market(self, listing, years):
        closes = {LAST: self.price} if self.price is not None else {}
        return {
            year.period_end: market_inputs(
                closes,
                year.period_end,
                shares_diluted=year.lines["shares_diluted"].value,
            )
            for year in years
        }


class FakeLevels:
    """The stored GNP price-level index of FRED, and its readings."""

    ROWS = [
        (date(1968, 1, 1), Decimal("18.246")),
        (date(2023, 1, 1), Decimal("122.361")),
        (date(2024, 1, 1), Decimal("125.496")),
    ]

    def __init__(self, rows=None, failure=None):
        self.rows = self.ROWS if rows is None else rows
        self.failure = failure
        self.refreshed = 0

    async def refresh(self):
        self.refreshed += 1
        return type("Load", (), {"reason": self.failure})()

    async def series(self, area, start=None, end=None):
        assert area == "USA"
        return list(self.rows)


def service(statements=None, prices=None) -> RatiosService:
    return RatiosService(statements or FakeStatements(), prices or FakePrices())


# ── The service ───────────────────────────────────────────────────────────────


class TestService:
    async def test_the_ratios_of_each_fiscal_year_most_recent_first(self):
        result = await service().ratios("XYZ", years=3)
        assert [item.year.period_end for item in result.years] == [
            date(2025, 12, 31),
            date(2024, 12, 31),
            date(2023, 12, 31),
        ]
        latest = result.years[0].families
        assert float(latest["profitability"]["roe"].value) == pytest.approx(0.20004683881003643)
        assert float(latest["valuation"]["pe"].value) == pytest.approx(23.704122568657567)
        # The first year stored has no year before: no ratio on mean balances.
        assert result.years[2].families["profitability"]["roa"].reason.value == "no_previous_year"
        # Only the last year end has a stored close.
        assert result.years[1].market.blocking_reason.value == "no_price"

    async def test_years_limits_the_fiscal_years_given_not_those_read(self):
        result = await service().ratios("XYZ", years=1)
        assert len(result.years) == 1
        # The year before is read for the means even when it is not given.
        assert result.years[0].families["profitability"]["roa"].value is not None

    async def test_the_scores_of_each_fiscal_year(self):
        result = await service().scores("XYZ", years=1)
        scores = result.years[0].scores
        assert float(scores["piotroski"].value) == 8
        assert float(scores["altman_z_double_prime"].value) == pytest.approx(3.4484248747836586)
        assert float(scores["altman_z_original"].value) == pytest.approx(3.7958792544043427)
        assert float(scores["beneish"].value) == pytest.approx(-2.534695023610528)
        assert float(scores["ohlson"].value) == pytest.approx(-3.2888315467896025)

    async def test_ohlson_of_euro_statements_reads_the_rate_to_the_dollar(self):
        years = merge_years(filing_years("EUR"), SEC, [])
        fx = FakeRates({("EUR", "USD"): {date(2025, 12, 30): Decimal("1.08")}})
        result = await service(FakeStatements(years), FakePrices(fx=fx, currency="EUR")).scores(
            "XYZ", years=2
        )
        ohlson = result.years[0].scores["ohlson"]
        assert float(ohlson.components["size"].value) == pytest.approx(
            float((Decimal("114388.1") * Decimal("1.08")).ln())
        )
        # No rate stored at the end of 2024: no size, no score.
        assert result.years[1].scores["ohlson"].components["size"].reason.value == "no_fx_rate"

    async def test_ohlson_reads_the_price_level_index_of_the_year_before(self):
        levels = FakeLevels()
        result = await RatiosService(FakeStatements(), FakePrices(), levels).scores("XYZ", years=2)
        latest, before = (item.scores["ohlson"] for item in result.years)
        index_2024 = Decimal("125.496") / Decimal("18.246") * 100
        assert latest.components["size"].value == (Decimal("114388.1") / index_2024).ln()
        assert "price-level index of 2024" in latest.notes[0]
        # O about -0.63, a probability of about 35 %: above Ohlson's cut-off.
        assert latest.zone == "likely_bankrupt"
        assert float(latest.probability) == pytest.approx(0.3475790679818927)
        assert "price-level index of 2023" in before.notes[0]
        assert not result.price_level_missing
        assert levels.refreshed == 0  # read again only when the service is told to

    async def test_the_index_is_read_again_from_fred_once_per_request(self):
        levels = FakeLevels()
        statements = RatiosService(
            FakeStatements(), FakePrices(), levels, refresh_price_levels=True
        )
        await statements.scores("XYZ", years=3)
        assert levels.refreshed == 1

    async def test_a_failed_reading_of_fred_keeps_the_stored_index(self):
        levels = FakeLevels(failure="FRED did not answer")
        statements = RatiosService(
            FakeStatements(), FakePrices(), levels, refresh_price_levels=True
        )
        latest = (await statements.scores("XYZ", years=1)).years[0].scores["ohlson"]
        assert latest.zone == "likely_bankrupt"
        assert len(latest.notes) == 1

    async def test_a_failed_reading_of_fred_without_index_stored_says_both(self):
        levels = FakeLevels(rows=[], failure="FRED did not answer")
        statements = RatiosService(
            FakeStatements(), FakePrices(), levels, refresh_price_levels=True
        )
        result = await statements.scores("XYZ", years=1)
        ohlson = result.years[0].scores["ohlson"]
        assert ohlson.zone is None
        assert ohlson.notes[1] == (
            "no GNP price-level index stored: load it with scripts/load_short_rates.py "
            "--source fred; last reading of FRED: FRED did not answer"
        )
        assert result.price_level_missing

    async def test_the_index_of_an_earlier_year_is_said(self):
        rows = [(date(1968, 1, 1), Decimal("18.246")), (date(2023, 1, 1), Decimal("122.361"))]
        result = await RatiosService(FakeStatements(), FakePrices(), FakeLevels(rows)).scores(
            "XYZ", years=1
        )
        ohlson = result.years[0].scores["ohlson"]
        assert "price-level index of 2023" in ohlson.notes[0]
        assert ohlson.notes[1] == (
            "GNP price-level index of 2024 not published yet: the one of 2023 taken"
        )
        assert not result.price_level_missing

    async def test_ohlson_without_store_of_the_index_says_so(self):
        result = await service().scores("XYZ", years=1)
        ohlson = result.years[0].scores["ohlson"]
        assert ohlson.zone is None
        assert ohlson.notes[1] == "no store of the GNP price-level index"

    async def test_a_bank_is_given_no_distress_or_manipulation_score(self):
        result = await service(FakeStatements(financial=True)).scores("JPM", years=1)
        scores = result.years[0].scores
        for name in (
            "altman_z_double_prime",
            "altman_z_original",
            "beneish",
            "ohlson",
            "piotroski",
        ):
            assert scores[name].reason.value == "financial_company", name

    async def test_the_statements_of_each_fiscal_year_without_prices(self):
        class NoMarket(FakePrices):
            async def market(self, listing, years):
                raise AssertionError("the statements read no share price")

        result = await service(prices=NoMarket()).statement_lines("XYZ", years=2)
        assert [year.period_end for year in result.years] == [
            date(2025, 12, 31),
            date(2024, 12, 31),
        ]
        assert (result.filing_source, result.financial_company) == (SEC, False)
        assert result.years[0].lines["revenue"].value == Decimal("91877.9")

    async def test_the_statements_of_no_listing_or_no_year(self):
        with pytest.raises(RatiosError) as no_listing:
            await service(prices=FakePrices(listing=False)).statement_lines("ACME")
        assert no_listing.value.status == 404
        with pytest.raises(RatiosError) as nothing:
            await service(FakeStatements(years=[])).statement_lines("ACME")
        assert nothing.value.status == 404

    async def test_no_listing_and_no_statements(self):
        with pytest.raises(RatiosError) as no_listing:
            await service(prices=FakePrices(listing=False)).ratios("ACME")
        assert (no_listing.value.status, str(no_listing.value)) == (
            404,
            "No listing found for ACME",
        )
        with pytest.raises(RatiosError) as nothing:
            await service(FakeStatements(years=[])).ratios("ACME")
        assert nothing.value.status == 404
        assert "GET /fundamental/deep?ticker=ACME&refresh=true" in str(nothing.value)


# ── The routes ────────────────────────────────────────────────────────────────


class AsyncStore:
    def __init__(self):
        self.entries: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key):
        return self.entries.get(key)

    async def setex(self, key, ttl, value):
        self.entries[key] = value
        self.ttls[key] = ttl


@pytest.fixture
def client():
    names = ("ratios_service", "redis_client", "db_available")
    originals = {name: getattr(app.state, name, None) for name in names}
    with TestClient(app) as test_client:
        started = {name: getattr(app.state, name, None) for name in names}
        app.state.ratios_service = service()
        app.state.redis_client = AsyncStore()
        app.state.db_available = True
        yield test_client
        for name, value in started.items():
            setattr(app.state, name, value)
    for name, value in originals.items():
        setattr(app.state, name, value)


class TestRatiosRoute:
    def test_the_ratios_by_fiscal_year(self, client):
        answer = client.get("/ratios/xyz?years=2").json()
        assert answer["ticker"] == "XYZ"
        assert answer["listing"]["currency"] == "USD"
        assert (answer["years_asked"], answer["statements"]) == (2, {"filing": "sec"})
        latest = answer["years"][0]
        assert (latest["period_end"], latest["currency"], latest["primary_source"]) == (
            "2025-12-31",
            "USD",
            "sec",
        )
        assert latest["market"]["price"] == pytest.approx(142.37)
        roe = latest["profitability"]["roe"]
        assert roe["value"] == pytest.approx(0.20004683881003643)
        assert (roe["unit"], roe["sources"], roe["mixed_sources"]) == ("ratio", ["sec"], False)
        assert latest["valuation"]["pe"]["sources"] == ["prices", "sec"]
        assert answer["years"][1]["valuation"]["pe"] == {
            "value": None,
            "unit": "times",
            "reason": "no_price",
            "missing": [],
            "sources": [],
            "mixed_sources": False,
            "derived_inputs": [],
            "warnings": [],
        }

    def test_cached_then_measured_again_on_demand(self, client):
        first = client.get("/ratios/XYZ").json()
        app.state.ratios_service = service(prices=FakePrices(price=Decimal(100)))
        assert client.get("/ratios/XYZ").json() == first
        again = client.get("/ratios/XYZ?force_refresh=true").json()
        assert again["years"][0]["market"]["price"] == 100

    @pytest.mark.parametrize("other", ["years=2", "currency=EUR", "exchange=XNYS", "isin=X"])
    def test_two_requests_differing_by_one_parameter_are_two_answers(self, client, other):
        client.get("/ratios/XYZ")
        client.get(f"/ratios/XYZ?{other}")
        assert len(app.state.redis_client.entries) == 2

    def test_an_answer_without_exchange_rate_is_not_kept(self, client):
        years = merge_years(filing_years("EUR"), SEC, [])

        class NoRate(FakePrices):
            async def market(self, listing, years_):
                return {
                    year.period_end: market_inputs(
                        {LAST: Decimal(10)},
                        year.period_end,
                        fx={},
                        shares_diluted=year.lines["shares_diluted"].value,
                    )
                    for year in years_
                }

        app.state.ratios_service = service(FakeStatements(years), NoRate())
        answer = client.get("/ratios/XYZ").json()
        assert answer["years"][0]["market"]["reason"] == "no_fx_rate"
        assert app.state.redis_client.entries == {}

    def test_an_entry_of_an_older_shape_is_measured_again(self, client):
        app.state.redis_client.entries["ratios:XYZ:5y:::"] = '{"ticker": "XYZ"}'
        assert client.get("/ratios/XYZ").json()["years"]

    def test_without_redis(self, client):
        app.state.redis_client = None
        assert client.get("/ratios/XYZ").status_code == 200

    @pytest.mark.parametrize("query", ["years=0", "years=11"])
    def test_parameters_refused(self, client, query):
        assert client.get(f"/ratios/XYZ?{query}").status_code == 422

    def test_no_listing(self, client):
        app.state.ratios_service = service(prices=FakePrices(listing=False))
        response = client.get("/ratios/ACME")
        assert (response.status_code, response.json()["detail"]) == (
            404,
            "No listing found for ACME",
        )

    def test_without_service_or_database(self, client):
        app.state.ratios_service = None
        assert client.get("/ratios/XYZ").status_code == 503
        app.state.ratios_service = service()
        app.state.db_available = False
        response = client.get("/ratios/XYZ")
        assert (response.status_code, response.json()["detail"]) == (
            503,
            "Database schema unavailable or outdated",
        )


class TestStatementsRoute:
    def test_the_lines_by_fiscal_year_with_their_source(self, client):
        answer = client.get("/statements/xyz?years=2").json()
        assert (answer["ticker"], answer["years_asked"], answer["statements"]) == (
            "XYZ",
            2,
            {"filing": "sec"},
        )
        assert answer["financial_company"] is False
        assert "positive amounts" in answer["signs"]
        latest = answer["years"][0]
        assert (latest["period_end"], latest["currency"], latest["primary_source"]) == (
            "2025-12-31",
            "USD",
            "sec",
        )
        assert latest["classified_balance_sheet"] is True
        assert latest["lines"]["capex"] == {
            "value": 4902.3,
            "source": "sec",
            "concept": "capex",
            "derived": False,
        }
        assert set(latest["lines"]) == set(DATA["years"]["2025-12-31"])
        assert [year["period_end"] for year in answer["years"]] == ["2025-12-31", "2024-12-31"]

    def test_a_derived_line_a_yahoo_line_and_a_changed_concept(self, client):
        year = StatementYear(
            date(2025, 12, 31),
            "EUR",
            SEC,
            {
                "revenue": Line(Decimal("10"), SEC, "Revenue"),
                "income_before_tax": Line(
                    Decimal("3"), SEC, "ProfitLoss + IncomeTaxExpense", derived=True
                ),
                "inventory": Line(Decimal("2"), YAHOO),
            },
            classified_balance_sheet=None,
            warnings=("ppe_net read from another concept than in 2024",),
            concept_changes={"ppe_net": ConceptChange("PropertyPlantAndEquipment", "Other")},
        )
        app.state.ratios_service = service(FakeStatements(years=[year], warnings=["note"]))
        answer = client.get("/statements/XYZ").json()
        lines = answer["years"][0]["lines"]
        assert lines["income_before_tax"]["derived"] is True
        assert lines["inventory"] == {
            "value": 2.0,
            "source": "yahoo",
            "concept": None,
            "derived": False,
        }
        assert answer["years"][0]["concept_changes"] == {
            "ppe_net": {"previous": "PropertyPlantAndEquipment", "current": "Other"}
        }
        assert answer["years"][0]["warnings"] == ["ppe_net read from another concept than in 2024"]
        assert answer["warnings"] == ["note"]

    def test_never_cached(self, client):
        client.get("/statements/XYZ")
        assert app.state.redis_client.entries == {}

    def test_a_bank_is_said(self, client):
        app.state.ratios_service = service(FakeStatements(financial=True))
        assert client.get("/statements/JPM").json()["financial_company"] is True

    @pytest.mark.parametrize("query", ["years=0", "years=11"])
    def test_parameters_refused(self, client, query):
        assert client.get(f"/statements/XYZ?{query}").status_code == 422

    def test_no_listing_and_no_service(self, client):
        app.state.ratios_service = service(prices=FakePrices(listing=False))
        assert client.get("/statements/ACME").status_code == 404
        app.state.ratios_service = None
        assert client.get("/statements/XYZ").status_code == 503


class TestScoresRoute:
    def test_the_scores_by_fiscal_year_with_their_components(self, client):
        answer = client.get("/scores/XYZ?years=1").json()
        latest = answer["years"][0]
        assert latest["piotroski"]["value"] == 8
        assert latest["piotroski"]["components"]["asset_turnover_improved"]["value"] == 0
        z2 = latest["altman_z_double_prime"]
        assert (z2["model"], z2["zone"]) == ("z_double_prime", "safe")
        assert z2["value"] == pytest.approx(3.4484248747836586)
        assert latest["beneish"]["zone"] == "unlikely_manipulator"
        ohlson = latest["ohlson"]
        assert ohlson["probability"] == pytest.approx(0.035956326570800036)
        assert ohlson["notes"][0].startswith("size: ln of total assets in US dollars")

    def test_a_score_with_a_missing_component_says_which(self, client):
        answer = client.get("/scores/XYZ?years=3").json()
        oldest = answer["years"][2]
        assert oldest["beneish"]["value"] is None
        assert oldest["beneish"]["reason"] == "missing_components"
        assert oldest["beneish"]["components"]["sgi"]["reason"] == "no_previous_year"

    def test_an_answer_without_the_price_level_index_is_not_kept(self, client):
        app.state.ratios_service = RatiosService(
            FakeStatements(), FakePrices(), FakeLevels(rows=[])
        )
        client.get("/scores/XYZ?years=1")
        assert app.state.redis_client.entries == {}
        app.state.ratios_service = RatiosService(FakeStatements(), FakePrices(), FakeLevels())
        client.get("/scores/XYZ?years=1")
        assert list(app.state.redis_client.entries) == ["scores:XYZ:1y:::"]

    def test_cached_under_its_own_key(self, client):
        client.get("/ratios/XYZ")
        client.get("/scores/XYZ")
        assert sorted(app.state.redis_client.entries) == ["ratios:XYZ:5y:::", "scores:XYZ:5y:::"]

    def test_without_service(self, client):
        app.state.ratios_service = None
        assert client.get("/scores/XYZ").status_code == 503


def stored(*, lacking=(), oldest_lacking=(), years=3) -> FakeStatements:
    """Fiscal years carrying every line of the ratios, less ``lacking`` in each of them and
    ``oldest_lacking`` in the oldest."""
    filings = filing_years()[:years]
    for filing in filings:
        for name in ("eps_diluted", "dividend_per_share"):
            filing.figures[name] = Figure(Decimal("2"), "us-gaap", name, "USD", "x", "10-K", LAST)
        for name in lacking:
            del filing.figures[name]
    for name in oldest_lacking:
        del filings[-1].figures[name]
    return FakeStatements(merge_years(filings, SEC, []))


class FakeEstimates:
    """One estimated year, as Yahoo gives it."""

    async def read(self, asset_id):
        return [
            Estimate(
                "0y",
                date(2026, 12, 31),
                datetime(2026, 10, 11, tzinfo=timezone.utc),
                eps=Decimal("6"),
                eps_growth=Decimal("0.05"),
                eps_currency="USD",
                eps_analysts=9,
                revenue=Decimal("95000"),
                revenue_currency="USD",
                revenue_analysts=9,
            )
        ]


class PricesWithLastClose(FakePrices):
    async def last_close(self, listing):
        return LastClose(price=Decimal("150"), day=date(2026, 10, 9), currency="USD")

    async def last_split(self, listing_id, since):
        return None

    async def rate(self, base, quote, day):
        return Decimal(1)


class TestHowLongAnAnswerIsKept:
    """/scores asked with /fundamental/deep: the lines only Yahoo gives were not stored yet
    (Airbus on 2026-12-23), and the Beneish score stayed null for a day."""

    DAY, MINUTES = 86400, 300

    def ttl(self, client, path, statements, *, prices=None, estimates=True) -> int:
        app.state.redis_client = AsyncStore()
        app.state.ratios_service = RatiosService(
            statements,
            prices or PricesWithLastClose(),
            FakeLevels(rows=[*FakeLevels.ROWS, (date(2022, 1, 1), Decimal("118"))]),
            estimates=FakeEstimates() if estimates else None,
        )
        assert client.get(path).status_code == 200
        (ttl,) = app.state.redis_client.ttls.values()
        return ttl

    def test_scores_lacking_a_line_of_yahoo(self, client):
        lacking = stored(lacking=("sga_expense", "long_term_debt"))
        assert self.ttl(client, "/scores/XYZ?years=1", lacking) == self.MINUTES
        beneish = client.get("/scores/XYZ?years=1").json()["years"][0]["beneish"]
        assert beneish["value"] is None
        assert beneish["components"]["sgai"]["missing"] == ["sga_expense"]
        assert beneish["components"]["lvgi"]["missing"] == ["long_term_debt"]

    @pytest.mark.parametrize("path", ["/scores/XYZ?years=1", "/ratios/XYZ?years=1"])
    def test_a_complete_answer(self, client, path):
        assert self.ttl(client, path, stored()) == self.DAY

    @pytest.mark.parametrize("line", ["inventory", "interest_expense"])
    def test_ratios_lacking_a_line_of_yahoo(self, client, line):
        assert self.ttl(client, "/ratios/XYZ?years=1", stored(lacking=(line,))) == self.MINUTES

    def test_a_line_yahoo_never_gives_is_not_waited_for(self, client):
        lacking = stored(lacking=("dividend_per_share",))
        assert self.ttl(client, "/ratios/XYZ?years=1", lacking) == self.DAY

    @pytest.mark.parametrize("path", ["/scores/XYZ", "/ratios/XYZ"])
    def test_an_older_year_lacking_a_line_and_the_year_before(self, client, path):
        old = stored(oldest_lacking=("sga_expense", "inventory"))
        assert self.ttl(client, path, old) == self.DAY

    @pytest.mark.parametrize("path", ["/scores/XYZ?years=1", "/ratios/XYZ?years=1"])
    def test_the_latest_year_without_the_years_before(self, client, path):
        # Yahoo's older years may still come.
        assert self.ttl(client, path, stored(years=1)) == self.MINUTES

    def test_scores_of_a_first_filing_of_two_years(self, client):
        # Piotroski needs the total assets of N-2.
        assert self.ttl(client, "/scores/XYZ?years=1", stored(years=2)) == self.MINUTES

    def test_ratios_without_estimates(self, client):
        path = "/ratios/XYZ?years=1"
        assert self.ttl(client, path, stored(), estimates=False) == self.MINUTES

    def test_the_number_of_shares_lacking_in_the_estimates_only(self, client):
        class NoYearEndClose(PricesWithLastClose):
            async def market(self, listing, years):
                return {year.period_end: MarketInputs(None, None, None) for year in years}

        lacking = stored(lacking=("shares_diluted", "shares_basic"))
        path = "/ratios/XYZ?years=1"
        assert self.ttl(client, path, lacking, prices=NoYearEndClose()) == self.MINUTES
        answer = client.get(path).json()
        assert "no_shares" not in json.dumps(answer["years"])
        assert "no_shares" in json.dumps(answer["estimates"])

    def test_the_lines_only_a_filing_gives_have_no_column(self):
        columns = set(FinancialStatement.__table__.columns.keys())
        assert set(LINES) - columns == FILING_ONLY_LINES


class TestOpenBB:
    def test_the_ratios_widget_shares_the_answer_of_the_route(self, client):
        rows = client.get("/openbb/ratios/XYZ?years=2").json()
        roe = next(row for row in rows if row["Ratio"] == "roe")
        assert roe["2025-12-31"] == "20.00%"
        assert list(app.state.redis_client.entries) == ["ratios:XYZ:2y:::"]

    def test_the_scores_widget(self, client):
        rows = client.get("/openbb/scores/XYZ?years=1").json()
        assert rows[0]["Score"] == "Piotroski F-score"
        assert rows[0]["2025-12-31"] == 8
        assert list(app.state.redis_client.entries) == ["scores:XYZ:1y:::"]

    def test_the_widgets_without_service(self, client):
        app.state.ratios_service = None
        assert client.get("/openbb/ratios/XYZ").status_code == 503
        assert client.get("/openbb/scores/XYZ").status_code == 503
