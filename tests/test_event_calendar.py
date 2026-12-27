"""The calendar of the upcoming ex-dividend and earnings dates (issue #114).

The reader runs on SQLite; the PostgreSQL side is in tests/test_timescale_integration.py.
"""

from datetime import date, datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.event_calendar import EventCalendarRepository
from database.fundamentals import FundamentalsRepository
from financials.enrichment.event_dates import next_earnings
from models import Asset, AssetListing, Base, FundamentalsHighlights
from routers import calendar as calendar_router
from routers.dependencies import get_event_calendar_repository, get_query_service

TODAY = date(2026, 12, 27)
READ_AT = datetime(2026, 12, 26, 8, tzinfo=timezone.utc)


def _epoch(*parts) -> int:
    return int(datetime(*parts, tzinfo=timezone.utc).timestamp())


class TestYahooDates:
    """The shapes of Yahoo's info measured on 2026-12-27."""

    def test_the_next_report_is_read_and_not_the_last_one(self):
        apple = {
            "earningsTimestamp": _epoch(2026, 11, 2, 21),
            "earningsTimestampStart": _epoch(2027, 1, 28, 21),
            "earningsTimestampEnd": _epoch(2027, 1, 28, 21),
            "isEarningsDateEstimate": True,
            "exchangeTimezoneName": "America/New_York",
        }
        assert next_earnings(apple) == {
            "next_earnings_start": date(2027, 1, 28),
            "next_earnings_end": date(2027, 1, 28),
            "next_earnings_estimated": True,
        }

    def test_the_last_report_alone_gives_no_date(self):
        only_last = {"earningsTimestamp": _epoch(2026, 11, 2, 21), "isEarningsDateEstimate": False}
        assert set(next_earnings(only_last).values()) == {None}

    @pytest.mark.parametrize(
        ("zone", "expected"),
        [
            ("Australia/Sydney", date(2027, 2, 10)),  # 08:30 on the 10th
            ("America/New_York", date(2027, 2, 9)),
            ("Nowhere/Unknown", date(2027, 2, 9)),
            ("../etc", date(2027, 2, 9)),
            (None, date(2027, 2, 9)),
        ],
    )
    def test_the_day_is_the_one_of_the_exchange(self, zone, expected):
        info = {
            "earningsTimestampStart": _epoch(2027, 2, 9, 21, 30),
            "exchangeTimezoneName": zone,
        }
        assert next_earnings(info)["next_earnings_start"] == expected

    def test_a_range_is_kept_and_an_end_before_the_start_is_not(self):
        info = {"earningsTimestampStart": _epoch(2027, 2, 8, 12)}
        after = next_earnings({**info, "earningsTimestampEnd": _epoch(2027, 2, 12, 12)})
        before = next_earnings({**info, "earningsTimestampEnd": _epoch(2027, 2, 1, 12)})
        assert after["next_earnings_end"] == date(2027, 2, 12)
        assert before["next_earnings_end"] == date(2027, 2, 8)
        assert after["next_earnings_estimated"] is None  # Yahoo does not say

    @pytest.mark.parametrize("value", [None, True, "soon", 0, -5, float("nan"), 1e30])
    def test_an_unusable_date_is_unknown(self, value):
        assert next_earnings({"earningsTimestampStart": value})["next_earnings_start"] is None


class AsyncSession:
    """Runs the statements of the async code on a synchronous SQLite session."""

    def __init__(self, factory):
        self._session = factory()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self._session.close()

    async def execute(self, statement):
        return self._session.execute(statement)


@pytest.fixture
def catalogue():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    def dates(asset_id, **values):
        values = {"fetched_at": READ_AT, "event_dates_read_at": READ_AT, **values}
        return FundamentalsHighlights(asset_id=asset_id, **values)

    with factory() as session:
        for number, (ticker, currency, exchange) in enumerate(
            [
                ("JPM", "USD", "NYSE"),
                ("AAPL", "USD", "NASDAQ"),
                ("NESN", "CHF", "SIX"),
                ("SPY", "USD", "ARCA"),
                ("OLD", "USD", "NYSE"),
                ("GONE", "USD", "NYSE"),
            ],
            start=1,
        ):
            session.add(
                Asset(id=number, ticker=ticker, name=f"{ticker} name", isin=f"XX{number:010d}",
                      is_active=ticker != "GONE")
            )
            session.add(
                AssetListing(id=number * 10, asset_id=number, ticker=ticker, currency=currency,
                             exchange=exchange, is_primary=True)
            )
        # A second listing of JPM: one event for the instrument, not two.
        session.add(AssetListing(id=11, asset_id=1, ticker="CMC", currency="EUR", exchange="XETRA"))
        session.flush()
        session.add_all(
            [
                # An older row of the same instrument, never read once a newer one exists.
                dates(1, fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                      dividend_ex_date=date(2027, 1, 2)),
                dates(1, dividend_ex_date=date(2027, 1, 6), dividend_pay_date=date(2027, 1, 31),
                      next_earnings_start=date(2027, 1, 14), next_earnings_end=date(2027, 1, 14),
                      next_earnings_estimated=False),
                dates(2, dividend_ex_date=date(2026, 11, 12), next_earnings_estimated=True,
                      next_earnings_start=date(2027, 1, 24), next_earnings_end=date(2027, 1, 28)),
                # The payment kept by Yahoo is the one of the year before.
                dates(3, dividend_ex_date=date(2027, 1, 20), dividend_pay_date=date(2025, 4, 24)),
                dates(4),
                # Enriched before the earnings date was stored.
                dates(5, event_dates_read_at=None),
                dates(6, dividend_ex_date=date(2027, 1, 6)),
            ]
        )
        session.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def client(catalogue, monkeypatch):
    monkeypatch.setattr(calendar_router, "_today", lambda: TODAY)
    application = FastAPI()
    application.include_router(calendar_router.router)
    repository = EventCalendarRepository(lambda: AsyncSession(catalogue))
    application.dependency_overrides[get_event_calendar_repository] = lambda: repository
    return TestClient(application)


def _events(answer):
    return [(event["ticker"], event["type"], event["date"]) for event in answer["events"]]


class TestCalendarRoute:
    def test_the_next_thirty_days_of_the_catalogue_by_date(self, client):
        answer = client.get("/calendar").json()
        assert (answer["from"], answer["to"]) == ("2026-12-27", "2027-01-26")
        assert _events(answer) == [
            ("JPM", "ex_dividend", "2027-01-06"),
            ("JPM", "earnings", "2027-01-14"),
            ("NESN", "ex_dividend", "2027-01-20"),
            ("AAPL", "earnings", "2027-01-24"),
        ]
        assert answer["total"] == 4
        assert answer["missing"] == []  # said for the tickers asked by name only

    def test_an_event_says_what_is_known_of_it(self, client):
        dividend, report = client.get("/calendar?tickers=JPM").json()["events"]
        assert dividend["pay_date"] == "2027-01-31"
        assert dividend["estimated"] is None
        assert report["estimated"] is False
        assert (report["name"], report["exchange"], report["currency"]) == (
            "JPM name", "NYSE", "USD",
        )
        assert report["source"] == "yfinance"
        assert report["read_at"].startswith("2026-12-26T08:00")

    def test_the_payment_of_an_earlier_dividend_is_left_out(self, client):
        (event,) = client.get("/calendar?tickers=NESN&type=ex_dividend").json()["events"]
        assert event["pay_date"] is None

    @pytest.mark.parametrize(
        ("window", "found"),
        [
            ("from=2027-01-28&to=2027-01-30", True),  # its last day
            ("from=2027-01-20&to=2027-01-24", True),  # its first day
            ("from=2027-01-29&to=2027-01-30", False),
            ("from=2027-01-20&to=2027-01-23", False),
        ],
    )
    @pytest.mark.parametrize("tickers", ["", "&tickers=AAPL"])
    def test_an_expected_range_counts_when_it_meets_the_window(
        self, client, window, found, tickers
    ):
        answer = client.get(f"/calendar?type=earnings&{window}{tickers}").json()
        assert bool(answer["events"]) is found

    @pytest.mark.parametrize("kind", ["earnings", "ex_dividend"])
    def test_one_type_of_event(self, client, kind):
        answer = client.get(f"/calendar?type={kind}").json()
        assert {event["type"] for event in answer["events"]} == {kind}

    @pytest.mark.parametrize("tickers", ["", "&tickers=AAPL"])
    def test_a_report_stored_without_an_end_has_one_day(self, client, catalogue, tickers):
        with catalogue() as session:
            row = session.query(FundamentalsHighlights).filter_by(asset_id=2).one()
            row.next_earnings_end = None
            session.commit()
        window = "from=2027-01-24&to=2027-01-24"
        (event,) = client.get(f"/calendar?type=earnings&{window}{tickers}").json()["events"]
        assert (event["ticker"], event["date_end"]) == ("AAPL", "2027-01-24")

    def test_two_tickers_of_one_listing_give_it_once(self, client, catalogue):
        with catalogue() as session:
            session.add(Asset(id=7, ticker="AIR", name="Airbus", isin="NL0000235190"))
            session.add(AssetListing(id=70, asset_id=7, ticker="AIR", currency="EUR",
                                     exchange="PAR", is_primary=True))
            session.flush()
            session.add(
                FundamentalsHighlights(asset_id=7, fetched_at=READ_AT, event_dates_read_at=READ_AT,
                                       next_earnings_start=date(2027, 1, 5),
                                       next_earnings_end=date(2027, 1, 5))
            )
            session.commit()
        answer = client.get("/calendar?tickers=AIR,AIR.PA,NOPE").json()
        (event,) = answer["events"]
        assert (event["ticker"], event["asked_as"]) == ("AIR", ["AIR", "AIR.PA"])
        assert [(m["ticker"], m["reason"], m["asked_as"]) for m in answer["missing"]] == [
            ("NOPE", "unknown_ticker", ["NOPE"]),
            ("AIR", "not_published", ["AIR", "AIR.PA"]),
        ]

    def test_the_limit_keeps_the_earliest_and_says_how_many_there_are(self, client):
        answer = client.get("/calendar?limit=1").json()
        assert (_events(answer), answer["total"]) == ([("JPM", "ex_dividend", "2027-01-06")], 4)

    def test_a_date_not_known_is_said_with_its_reason(self, client):
        answer = client.get("/calendar?tickers=aapl, SPY,OLD,NOPE,NESN").json()
        missing = {(m["ticker"], m["type"]): (m["reason"], m["last_known"])
                   for m in answer["missing"]}
        assert missing == {
            ("AAPL", "ex_dividend"): ("past", "2026-11-12"),
            ("SPY", "ex_dividend"): ("not_published", None),
            ("SPY", "earnings"): ("not_published", None),
            ("OLD", "ex_dividend"): ("not_read", None),
            ("OLD", "earnings"): ("not_read", None),
            ("NOPE", None): ("unknown_ticker", None),
            ("NESN", "earnings"): ("not_published", None),
        }

    def test_a_known_date_outside_the_window_is_not_missing(self, client):
        answer = client.get("/calendar?tickers=JPM&from=2027-03-01").json()
        assert (answer["events"], answer["missing"]) == ([], [])

    def test_a_past_window_gives_the_past_date(self, client):
        answer = client.get("/calendar?tickers=AAPL&type=ex_dividend&from=2026-11-01").json()
        assert _events(answer) == [("AAPL", "ex_dividend", "2026-11-12")]
        assert answer["missing"] == []

    def test_a_ticker_asked_twice_gives_its_events_once(self, client):
        assert client.get("/calendar?tickers=JPM,jpm").json()["total"] == 2

    @pytest.mark.parametrize(
        "query",
        [
            "from=2027-02-01&to=2027-01-01",
            "from=2027-01-01&to=2028-02-01",
            "from=9999-12-31",
            "type=split",
            "tickers=,",
            "tickers=",
            "tickers=" + ",".join(f"T{number}" for number in range(51)),
            "limit=0",
        ],
    )
    def test_a_request_out_of_bounds_is_refused(self, client, query):
        assert client.get(f"/calendar?{query}").status_code == 422


def test_an_outdated_schema_is_a_503():
    application = FastAPI()
    application.include_router(calendar_router.router)
    application.dependency_overrides[get_query_service] = lambda: None
    application.state.db_available = False
    assert TestClient(application).get("/calendar").status_code == 503


def test_the_deep_read_model_keeps_the_estimate_a_boolean(catalogue):
    repository = FundamentalsRepository(catalogue.kw["bind"], catalogue)
    assert repository.get_deep_fundamentals(2)["highlights"]["next_earnings_estimated"] is True
