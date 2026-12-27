"""The day a listing started on its exchange tells its earlier (OTC) bars apart.

Celsius: over the counter until 23 May 2017, on the Nasdaq from the 24th. The reader and
the writer run on SQLite; only the HTTP dependencies are replaced.
"""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.listed_since import MANUAL_SOURCE, ListedSinceRepository
from database.query import QueryService
from historical.ingestion_service import HistoricalIngestionService
from models import Asset, AssetListing, Base, PriceEOD
from risk.service import closes_before_listing
from routers import assets as assets_router
from routers import historical as historical_router
from routers.dependencies import (
    get_cache_service,
    get_ingestion_service,
    get_query_service,
    get_redis_client,
)

LISTED = date(2017, 5, 24)
DAYS = [date(2017, 5, day) for day in (22, 23, 24, 25)]
ALL = [day.isoformat() for day in DAYS]
SINCE = ALL[2:]
RANGE = "from=2017-05-01&to=2017-05-31"


class AsyncSession:
    """Runs the statements of the async code on a synchronous SQLite session."""

    def __init__(self, factory):
        self._session = factory()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self._session.close()

    async def execute(self, statement, params=None):
        return self._session.execute(statement, params or {})

    async def get(self, *args, **kwargs):
        return self._session.get(*args, **kwargs)

    async def commit(self):
        self._session.commit()


class Cache:
    """Both Redis clients of the price routes, on dictionaries."""

    enabled = True

    def __init__(self):
        self.entries = {}

    def generate_key(self, ticker, period=None, cache_type="eod", **filters):
        return json.dumps([cache_type, ticker, period, filters], sort_keys=True)

    def get(self, key):
        return self.entries.get(key)

    def set(self, key, value, cache_type=None):
        self.entries[key] = value

    def get_ttl(self, _category):
        return 60


class Redis:
    def __init__(self):
        self.entries = {}

    async def get(self, key):
        return self.entries.get(key)

    async def setex(self, key, ttl, value):
        self.entries[key] = value


@pytest.fixture
def catalogue():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as session:
        session.add(Asset(id=1, ticker="CELH", name="Celsius", isin="US15118V2079"))
        session.add(
            AssetListing(id=10, asset_id=1, ticker="CELH", currency="USD", exchange="NASDAQ")
        )
        session.flush()
        session.add_all(
            PriceEOD(
                asset_id=1,
                asset_listing_id=10,
                resolution="1D",
                timestamp=datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
                close=5.0,
            )
            for day in DAYS
        )
        session.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def dates(catalogue):
    return ListedSinceRepository(lambda: AsyncSession(catalogue))


@pytest.fixture
def client(catalogue):
    application = FastAPI()
    application.include_router(assets_router.router)
    application.include_router(historical_router.router)
    query = QueryService(session_factory=lambda: AsyncSession(catalogue))

    async def history(ticker, start_date=None, end_date=None, interval="1D", **_listing):
        """The SQL of the reader is PostgreSQL's (tests/test_timescale_integration.py)."""
        return [
            {"time": datetime(d.year, d.month, d.day, tzinfo=timezone.utc), "close": 5.0,
             "open": 5.0, "high": 5.0, "low": 5.0, "volume": 1}
            for d in DAYS
            if (not start_date or d >= start_date) and (not end_date or d <= end_date)
        ]

    query.get_history = AsyncMock(side_effect=history)
    ingestion = MagicMock()
    ingestion.invalidate_cache = AsyncMock()
    ingestion.ingest = AsyncMock(
        return_value=SimpleNamespace(status="failed", error="no data", source_used=None)
    )
    cache, redis = Cache(), Redis()
    application.dependency_overrides[get_query_service] = lambda: query
    application.dependency_overrides[get_ingestion_service] = lambda: ingestion
    application.dependency_overrides[get_cache_service] = lambda: cache
    application.dependency_overrides[get_redis_client] = lambda: redis
    client = TestClient(application)
    client.application, client.query, client.ingestion = application, query, ingestion
    return client


def put(client, day, ticker="CELH"):
    return client.put(f"/listings/{ticker}/listed-since", json={"listed_since": day})


def eod_days(client, extra=""):
    return [b["Date"] for b in client.get(f"/eod/CELH?{RANGE}{extra}").json()["data"]]


def history_days(client, extra=""):
    bars = client.get(f"/ticker/CELH/history?end_date=2017-05-31{extra}").json()["data"]
    return [bar["time"][:10] for bar in bars]


class TestReading:
    def test_every_bar_by_default_even_when_the_date_is_known(self, client):
        assert put(client, "2017-05-24").status_code == 200
        assert eod_days(client) == ALL
        assert history_days(client) == ALL

    def test_the_bars_before_the_listing_are_left_out_when_asked(self, client):
        put(client, "2017-05-24")
        assert eod_days(client, "&since_listing=true") == SINCE
        assert history_days(client, "&since_listing=true") == SINCE

    def test_a_later_start_is_kept(self, client):
        put(client, "2017-05-24")
        assert history_days(client, "&since_listing=true&start_date=2017-05-25") == ALL[3:]

    @pytest.mark.parametrize("fmt", ["json", "csv"])
    def test_eod_refuses_when_the_date_is_unknown(self, client, fmt):
        response = client.get(f"/eod/CELH?{RANGE}&since_listing=true&fmt={fmt}")
        assert response.status_code == 422
        assert "PUT /listings/CELH/listed-since" in response.json()["message"]
        client.query.get_history.assert_not_awaited()

    def test_history_refuses_when_the_date_is_unknown(self, client):
        response = client.get("/ticker/CELH/history?since_listing=true")
        assert response.status_code == 422
        assert "is unknown" in response.json()["detail"]

    def test_an_unknown_ticker_is_not_told_to_set_a_date(self, client):
        """A misspelt ticker answers as without the parameter, not "set its date"."""
        client.query.get_history = AsyncMock(return_value=[])
        history = client.get("/ticker/NOPE/history?since_listing=true")
        assert (history.status_code, history.json()["data"]) == (200, [])
        assert client.get(f"/eod/NOPE?{RANGE}&since_listing=true").status_code == 404

    def test_a_period_wholly_before_the_listing_ingests_nothing(self, client):
        put(client, "2017-05-24")
        response = client.get("/eod/CELH?from=2017-05-01&to=2017-05-23&since_listing=true")
        assert response.status_code == 404
        assert "2017-05-24" in response.json()["reason"]
        client.ingestion.ingest.assert_not_awaited()


class TestCache:
    @pytest.mark.parametrize("days", [eod_days, history_days])
    def test_the_two_requests_never_share_an_answer(self, client, days):
        put(client, "2017-05-24")
        for _ in range(2):  # the second time from the cache
            assert days(client) == ALL
            assert days(client, "&since_listing=true") == SINCE
        assert client.query.get_history.await_count == 2

    @pytest.mark.parametrize("days", [eod_days, history_days])
    def test_a_corrected_date_is_not_answered_from_the_cache(self, client, days):
        put(client, "2017-05-24")
        assert days(client, "&since_listing=true") == SINCE
        put(client, "2017-05-25")
        assert days(client, "&since_listing=true") == ALL[3:]


class TestSetting:
    def test_the_answer_and_the_listing_say_who_gave_the_date(self, client, catalogue):
        response = put(client, "2017-05-24", ticker="celh")
        assert response.json() == {
            "ticker": "CELH",
            "isin": "US15118V2079",
            "currency": "USD",
            "exchange": "NASDAQ",
            "listed_since": "2017-05-24",
            "source": MANUAL_SOURCE,
        }
        # The cached /risk answers may lack the warning.
        assert client.ingestion.invalidate_cache.await_count == 2
        with catalogue() as session:
            from database.assets import AssetRepository

            shown = AssetRepository._listing_to_dict(session.get(AssetListing, 10))
        assert (shown["listed_since"], shown["listed_since_source"]) == ("2017-05-24", "manual")

    def test_the_risk_answers_of_every_spelling_are_dropped(self, client):
        """``/risk/CELH.US`` cached, the date set on ``CELH``: the ingestion's own cleaning."""
        redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        service = HistoricalIngestionService(MagicMock(), MagicMock(), redis_client=redis)
        client.ingestion.invalidate_cache.side_effect = service.invalidate_cache
        kept = "risk:CELHX:3y"

        async def fill():
            for key in ("risk:CELH:3y", "risk:CELH.US:3y", kept):
                await redis.set(key, "{}")

        with client:  # one event loop for the client of Redis
            client.portal.call(fill)
            put(client, "2017-05-24")
            assert client.portal.call(redis.keys) == [kept]

    def test_null_forgets_the_date(self, client):
        put(client, "2017-05-24")
        response = put(client, None)
        assert (response.json()["listed_since"], response.json()["source"]) == (None, None)
        assert client.get("/ticker/CELH/history?since_listing=true").status_code == 422

    def test_refusals(self, client):
        future = (date.today() + timedelta(days=30)).isoformat()
        assert put(client, future).status_code == 422
        # A missing field is not an order to forget the date.
        assert client.put("/listings/CELH/listed-since", json={}).status_code == 422
        assert put(client, "2017-05-24", ticker="NOPE").status_code == 404
        malformed = client.put(
            "/listings/CELH/listed-since?isin=US15", json={"listed_since": "2017-05-24"}
        )
        assert malformed.status_code == 422

    def test_nothing_is_written_on_a_refused_schema(self, client):
        client.application.state.db_available = False
        assert put(client, "2017-05-24").status_code == 503

    async def test_a_date_set_by_hand_is_replaced_by_hand_only(self, dates):
        first = await dates.store("CELH", date(2017, 5, 23), source="sec")
        assert (first.listed_since, first.source) == (date(2017, 5, 23), "sec")
        await dates.store("CELH", LISTED)
        for other in (date(2010, 1, 22), None):
            kept = await dates.store("CELH", other, source="sec")
            assert (kept.listed_since, kept.source) == (LISTED, MANUAL_SOURCE)

    async def test_a_listing_deleted_meanwhile_is_not_found(self, catalogue):
        session = AsyncSession(catalogue)
        session.get = AsyncMock(return_value=None)
        assert await ListedSinceRepository(lambda: session).store("CELH", LISTED) is None

    def test_a_date_never_goes_without_its_source(self, catalogue):
        with catalogue() as session:
            session.get(AssetListing, 10).listed_since = LISTED
            with pytest.raises(IntegrityError):
                session.commit()


class TestRiskWarning:
    CLOSES = dict.fromkeys(DAYS, 5.0)

    def test_closes_of_before_the_listing_are_counted(self):
        warning = closes_before_listing(self.CLOSES, LISTED)
        assert warning.startswith("2 of 4 daily closes are from before 2017-05-24")

    def test_no_warning_from_the_first_session_or_without_date(self):
        assert closes_before_listing(self.CLOSES, DAYS[0]) is None
        assert closes_before_listing(self.CLOSES, None) is None
