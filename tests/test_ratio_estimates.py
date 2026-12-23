"""The ratios of the fiscal years not published yet: the engine, the reading of the stored
estimates, the service and GET /ratios/{ticker}.

The figures of Airbus are those stored in October 2026: a close of 187.80 on 2026-10-09
and Yahoo's estimates of 2026 and 2027.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from financials.statement_years import StatementYear
from financials.statement_years_reader import StoredStatements
from main import app
from ratios.estimates import Estimate, estimated_valuation, upcoming
from ratios.inputs import Line, MarketInputs
from ratios.reasons import Reason
from valuation.estimates_reader import StoredEstimates
from valuation.fiscal_year_prices import LastClose, Listing
from valuation.ratios_service import RatiosService

END = date(2025, 12, 31)
CLOSE = date(2026, 10, 9)
READ = datetime(2026, 10, 11, tzinfo=timezone.utc)
LINES = {
    "revenue": 73420000000,
    "net_income": 5221000000,
    "shares_diluted": 790892128,
    "total_debt": 11023000000,
    "cash_and_equivalents": 14128000000,
    "short_term_investments": 0,
    "minority_interest": 80000000,
}


def airbus() -> StatementYear:
    lines = {name: Line(Decimal(value), "esef") for name, value in LINES.items()}
    return StatementYear(END, "EUR", "esef", lines)


def estimate(period="0y", end=date(2026, 12, 31), **changes) -> Estimate:
    figures = {
        "eps": Decimal("7.2725"),
        "eps_growth": Decimal("0.0555"),
        "eps_currency": "EUR",
        "eps_analysts": 19,
        "revenue": Decimal("80882252880"),
        "revenue_currency": "EUR",
        "revenue_analysts": 22,
    }
    return Estimate(period, end, READ, **(figures | changes))


NEXT = {
    "period": "+1y",
    "end": date(2027, 12, 31),
    "eps": Decimal("8.7002"),
    "eps_growth": Decimal("0.1963"),
    "revenue": Decimal("90430219330"),
}


def measured(eps_fx=Decimal(1), **changes):
    dated, _ = upcoming([estimate(**changes)], END)
    price = Decimal("187.8")
    return estimated_valuation(
        dated[0],
        airbus().inputs(),
        MarketInputs(price, CLOSE, Decimal(LINES["shares_diluted"])),
        MarketInputs(price, CLOSE, Decimal(1), fx_rate=eps_fx),
    )


# ── The engine ────────────────────────────────────────────────────────────────


def test_the_ratios_of_an_estimated_year():
    ratios = measured()
    # 187.8 x 790,892,128 = 148.53 billion; net cash of 3.105 billion, minorities of 0.08.
    expected = {
        "eps": 7.2725,
        "market_cap": 148529541638.4,
        "pe": 25.8233,
        "peg": 4.65285,
        "ps": 1.836367,
        "enterprise_value": 145504541638.4,
        "ev_sales": 1.798967,
    }
    assert {name: float(ratio.value) for name, ratio in ratios.items()} == pytest.approx(
        expected, rel=1e-5
    )
    assert ratios["pe"].sources == {"yahoo", "prices"}
    assert ratios["ev_sales"].sources == {"yahoo", "prices", "esef"}
    assert "net debt of the fiscal year 2025-12-31, not estimated" in ratios["ev_sales"].warnings


def test_the_price_is_converted_to_the_currency_of_the_eps():
    ratios = measured(eps_currency="USD", eps_fx=Decimal("1.1"))
    assert float(ratios["pe"].value) == pytest.approx(187.8 * 1.1 / 7.2725)
    assert float(ratios["ps"].value) == pytest.approx(1.836367, rel=1e-5)
    assert ratios["eps"].warnings == ("EPS in USD, the statements in EUR",)
    assert measured(eps_currency=None)["eps"].warnings == ("currency of the estimated EPS unknown",)
    assert measured()["eps"].warnings == ()


@pytest.mark.parametrize(
    ("changes", "reasons"),
    [
        ({"eps": None}, {"pe": Reason.LINE_NOT_PUBLISHED, "peg": Reason.LINE_NOT_PUBLISHED}),
        ({"eps_currency": None}, {"pe": Reason.CURRENCY_UNKNOWN, "peg": Reason.CURRENCY_UNKNOWN}),
        ({"eps_fx": None}, {"pe": Reason.NO_FX_RATE, "peg": Reason.NO_FX_RATE}),
        ({"eps_growth": None}, {"peg": Reason.LINE_NOT_PUBLISHED}),
        ({"eps_growth": Decimal("-0.1")}, {"peg": Reason.NON_POSITIVE_GROWTH}),
        ({"eps": Decimal(-1)}, {"peg": Reason.NON_POSITIVE_GROWTH}),
        (
            {"revenue_currency": None},
            {"ps": Reason.CURRENCY_UNKNOWN, "ev_sales": Reason.CURRENCY_UNKNOWN},
        ),
        (
            {"revenue_currency": "USD"},
            {"ps": Reason.CURRENCY_MISMATCH, "ev_sales": Reason.CURRENCY_MISMATCH},
        ),
    ],
)
def test_the_reason_of_each_ratio_that_cannot_be_measured(changes, reasons):
    ratios = measured(**changes)
    for name, reason in reasons.items():
        assert (ratios[name].value, ratios[name].reason) == (None, reason), name


def test_a_loss_expected_gives_a_negative_pe():
    assert measured(eps=Decimal(-2))["pe"].value == Decimal("-93.9")


def test_only_the_dated_years_not_published_yet_are_kept():
    kept, warnings = upcoming([estimate(), estimate(**NEXT)], END)
    assert [item.period_end.year for item in kept] == [2027, 2026]
    assert warnings == []
    # Published since the estimates were read, a 52/53-week year next to a month end.
    kept, warnings = upcoming([estimate(end=date(2026, 1, 3)), estimate(end=None)], END)
    assert kept == []
    assert "2026-01-03 is published" in warnings[0]
    assert "without fiscal year end" in warnings[1]


# ── The stored estimates ──────────────────────────────────────────────────────


class FakeSession:
    def __init__(self, rows):
        self.rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        return False

    async def execute(self, statement):
        return SimpleNamespace(scalars=lambda: self.rows)


def row(period, **changes):
    figures = {
        "period": period,
        "period_end": date(2026, 12, 31),
        "fetched_at": READ,
        "eps_avg": Decimal("250"),
        "eps_growth": Decimal("0.1"),
        "eps_currency": "GBp",
        "eps_nb_analysts": 3,
        "revenue_avg": Decimal(1000),
        "revenue_currency": "GBP",
        "revenue_nb_analysts": 4,
    }
    return SimpleNamespace(**(figures | changes))


async def test_the_stored_estimates_current_year_first_pence_read_in_pounds():
    rows = [row("+1y", eps_avg=None, revenue_currency=None), row("0y")]
    current, following = await StoredEstimates(lambda: FakeSession(rows)).read(1)
    assert (current.period, current.eps, current.eps_currency) == ("0y", Decimal("2.5"), "GBP")
    assert (current.revenue, current.revenue_currency) == (Decimal(1000), "GBP")
    assert (following.period, following.eps, following.revenue_currency) == ("+1y", None, None)


async def test_no_estimate_stored():
    assert await StoredEstimates(lambda: FakeSession([])).read(1) == []


# ── The service and the route ─────────────────────────────────────────────────


class FakeStatements:
    def __init__(self, year=None):
        self.year = year or airbus()

    async def read(self, asset_id, ticker):
        return StoredStatements([self.year], "esef", False, [])


class FakePrices:
    fx_rates = None

    def __init__(self, close=Decimal("187.8"), day=CLOSE, split=None):
        self.close, self.day, self.split = close, day, split

    async def listing(self, ticker, currency, exchange, isin):
        return Listing(1, 2, "AIR", "NL0000235190", "EUR", "XPAR")

    async def market(self, listing, years):
        return {year.period_end: MarketInputs(None, None, None) for year in years}

    async def last_close(self, listing):
        return LastClose(self.close, self.day, "EUR") if self.close is not None else None

    async def last_split(self, listing_id, after):
        return self.split if self.split is not None and self.split > after else None

    async def rate(self, base, quote, day):
        return Decimal(1) if base == quote else None


class FakeEstimates:
    def __init__(self, *estimates):
        self.estimates = list(estimates)

    async def read(self, asset_id):
        assert asset_id == 2
        return self.estimates


def service(*estimates, prices=None, year=None):
    return RatiosService(
        FakeStatements(year), prices or FakePrices(), estimates=FakeEstimates(*estimates)
    )


async def test_the_estimated_years_of_a_listing():
    result = await service(estimate(), estimate(**NEXT)).ratios("AIR")
    following, current = result.estimates
    assert (following.dated.period_end.year, current.dated.period_end.year) == (2027, 2026)
    assert float(following.ratios["pe"].value) == pytest.approx(21.5857, rel=1e-5)
    assert current.balance_sheet_date == END
    assert (current.market.price_date, result.warnings) == (CLOSE, [])


async def test_an_old_close_is_said_and_a_recent_one_is_not():
    old = await service(estimate(), prices=FakePrices(day=date(2020, 1, 2))).ratios("AIR")
    assert old.estimates[0].warnings == [
        "last stored close of 2020-01-02: ingest the prices to update it"
    ]
    recent = datetime.now(timezone.utc).date() - timedelta(days=1)
    fresh = await service(estimate(), prices=FakePrices(day=recent)).ratios("AIR")
    assert fresh.estimates[0].warnings == []


async def test_undated_estimates_are_left_out_and_the_answer_says_how_to_read_them():
    result = await service(estimate(end=None)).ratios("AIR")
    assert result.estimates == []
    assert "stored without fiscal year end" in result.warnings[0]
    assert "GET /fundamental/deep?ticker=AIR&refresh=true" in result.warnings[1]


async def test_a_split_since_the_year_end_stops_the_figures_on_its_shares():
    prices = FakePrices(split=date(2026, 5, 4))  # before the estimates were read
    ratios = (await service(estimate(), prices=prices).ratios("AIR")).estimates[0].ratios
    assert ratios["ps"].reason is Reason.SHARE_SPLIT_SUSPECTED
    assert ratios["pe"].value is not None
    assert ratios["eps"].value == Decimal("7.2725")
    prices = FakePrices(split=date(2026, 10, 12), day=date(2026, 10, 13))  # after
    ratios = (await service(estimate(), prices=prices).ratios("AIR")).estimates[0].ratios
    assert ratios["pe"].reason is Reason.SHARE_SPLIT_SUSPECTED
    assert (ratios["eps"].value, ratios["eps"].reason) == (None, Reason.SHARE_SPLIT_SUSPECTED)


async def test_without_close_or_number_of_shares():
    ratios = (await service(estimate(), prices=FakePrices(None)).ratios("AIR")).estimates[0].ratios
    assert ratios["pe"].reason is Reason.NO_PRICE
    assert ratios["eps"].value == Decimal("7.2725")
    lines = {name: line for name, line in airbus().lines.items() if name != "shares_diluted"}
    without = StatementYear(END, "EUR", "esef", lines)
    ratios = (await service(estimate(), year=without).ratios("AIR")).estimates[0].ratios
    assert ratios["ps"].reason is Reason.NO_SHARES
    assert ratios["pe"].value is not None


async def test_without_store_of_estimates():
    result = await RatiosService(FakeStatements(), FakePrices()).ratios("AIR")
    assert (result.estimates, result.warnings) == ([], [])


class AsyncStore:
    def __init__(self):
        self.entries = {}

    async def get(self, key):
        return self.entries.get(key)

    async def setex(self, key, ttl, value):
        self.entries[key] = value


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        names = ("ratios_service", "redis_client", "db_available")
        started = {name: getattr(app.state, name, None) for name in names}
        app.state.redis_client = AsyncStore()
        app.state.db_available = True
        yield test_client
        for name, value in started.items():
            setattr(app.state, name, value)


def test_the_route_gives_the_estimates_apart_from_the_years(client):
    app.state.ratios_service = service(estimate(), estimate(**NEXT))
    answer = client.get("/ratios/AIR").json()
    assert [year["period_end"] for year in answer["years"]] == ["2025-12-31"]
    current = answer["estimates"][1]
    assert (current["period_end"], current["period"], current["source"]) == (
        "2026-12-31",
        "0y",
        "yahoo",
    )
    assert (current["eps_analysts"], current["revenue_currency"]) == (19, "EUR")
    assert current["market"]["price_date"] == "2026-10-09"
    assert current["valuation"]["pe"]["value"] == pytest.approx(25.8233, rel=1e-5)
    assert client.get("/ratios/AIR").json() == answer  # from the cache
    table = client.get("/openbb/ratios/AIR").json()
    pe = next(line for line in table if line["Ratio"] == "pe")
    assert pe["2026-12-31 (est.)"] == pytest.approx(25.8233, rel=1e-5)


def test_an_answer_without_the_rate_of_the_eps_is_not_kept(client):
    app.state.ratios_service = service(estimate(eps_currency="USD"))
    answer = client.get("/ratios/AIR").json()
    assert answer["estimates"][0]["valuation"]["pe"]["reason"] == "no_fx_rate"
    assert app.state.redis_client.entries == {}
    # An unknown currency is not a missing rate: asking again would change nothing.
    app.state.ratios_service = service(estimate(eps_currency=None))
    client.get("/ratios/AIR")
    assert len(app.state.redis_client.entries) == 1
