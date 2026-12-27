"""Migrations and price storage checked on a real TimescaleDB.

The rest of the suite builds its schema on SQLite from the models and never runs
Alembic: hypertables, compression, continuous aggregates and ``ON CONFLICT`` on
PostgreSQL are out of its reach. These tests run the real migrations on a real
database.

They are skipped unless ``FONREX_TEST_DATABASE_URL`` points to a TimescaleDB
server with a role allowed to create databases, for instance the one of
``docker compose``::

    FONREX_TEST_DATABASE_URL=postgresql://fonrex:fonrex_password@localhost:5432/fonrex \\
        pytest tests/test_timescale_integration.py

A temporary database is created next to the one named in the URL and dropped at
the end; the database of the URL itself is never touched.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from database.price_series import session_date, session_timestamp
from database.query import QueryService
from database.technical import SqlAlchemyTechnicalRepository
from historical.ingestion_service import HistoricalIngestionService
from historical.normalization import normalize_bars
from historical.yahoo_symbols import YahooCandidate, YahooQuote, YahooSymbolResolver
from technical.contracts import MarketSeries
from zipline_bundle.data_source import FonRexBundleDataSource

SERVER_URL = os.environ.get("FONREX_TEST_DATABASE_URL")
PROJECT_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not SERVER_URL,
    reason="set FONREX_TEST_DATABASE_URL to a TimescaleDB server to run the database tests",
)

# Prices as they were stored before revision 014: identified by (time, asset_id),
# at the UTC instant of midnight on the exchange.
OLD_SHAPE_DATA = """
INSERT INTO assets (id, ticker, name, exchange, currency, is_active, isin) VALUES
 (1, 'VWCE', 'World ETF', 'XETRA', 'EUR', true, 'IE00BK5BQT80'),
 (2, 'AAPL', 'Apple', 'NASDAQ', 'USD', true, 'US0378331005'),
 (3, 'ORPHAN', 'No listing', 'NYSE', 'USD', true, NULL);
INSERT INTO asset_listings
 (id, asset_id, ticker, exchange, currency, source, is_primary, is_active, created_at, updated_at)
VALUES
 (10, 1, 'VWCE', 'XETRA', 'EUR', 'csv', false, true, now(), now()),
 (11, 1, 'VWRA', 'LSE', 'USD', 'csv', true, true, now(), now()),
 (20, 2, 'AAPL', 'NASDAQ', 'USD', 'csv', true, true, now(), now());
SELECT setval('asset_listings_id_seq', 100);
INSERT INTO prices_eod
 (time, asset_id, asset_listing_id, open, high, low, close, adj_close, volume, resolution)
VALUES
 -- Xetra listing: midnight in Frankfurt is 23:00Z the day before
 ('2024-01-07 23:00+00', 1, 10, 90, 91, 89, 90.5, 90.5, 1000, '1D'),
 ('2024-01-08 23:00+00', 1, 10, 91, 92, 90, 91.5, 91.5, 1100, '1D'),
 -- London listing of the same instrument, in another currency
 ('2024-01-08 00:00+00', 1, 11, 100, 101, 99, 100.5, 100.5, 2000, '1D'),
 ('2024-01-09 00:00+00', 1, 11, 101, 102, 100, 101.5, 101.5, 2100, '1D'),
 -- New York: midnight is 05:00Z the same day
 ('2024-01-08 05:00+00', 2, 20, 180, 181, 179, 180.5, 180.5, 5000, '1D'),
 -- row that names no listing
 ('2024-01-09 05:00+00', 2, NULL, 181, 182, 180, 181.5, 181.5, 5100, '1D'),
 -- TradingView fallback: opening of the session, 14:30Z
 ('2024-01-10 14:30+00', 2, 20, 182, 183, 181, 182.5, 182.5, 5200, '1D'),
 -- one session fetched from both sources
 ('2024-01-11 05:00+00', 2, 20, 183, 184, 182, 183.5, 183.5, 5300, '1D'),
 ('2024-01-11 14:30+00', 2, 20, 183, 184, 182, 183.4, 183.4, 10, '1D'),
 -- weekly bar
 ('2024-01-15 05:00+00', 2, 20, 180, 190, 179, 188, 188, 30000, '1W'),
 -- Tokyo (15:00Z the day before) and Sydney in summer time (13:00Z the day before)
 ('2024-01-16 15:00+00', 2, 20, 1, 1, 1, 1.0, 1.0, 1, '1D'),
 ('2024-01-17 13:00+00', 2, 20, 2, 2, 2, 2.0, 2.0, 2, '1D'),
 -- old rows, in a chunk compressed before the migration
 ('2020-03-02 05:00+00', 2, 20, 70, 71, 69, 70.5, 70.5, 900, '1D'),
 ('2020-03-01 23:00+00', 1, 10, 60, 61, 59, 60.5, 60.5, 800, '1D'),
 -- instrument that has prices but no listing
 ('2024-01-08 05:00+00', 3, NULL, 10, 11, 9, 10.5, 10.5, 50, '1D');
SELECT compress_chunk(c) FROM show_chunks('prices_eod', older_than => DATE '2021-01-01') c;
INSERT INTO fundamentals_highlights
 (asset_id, dividend_yield, dividend_rate, pe_ratio, eps_trailing)
VALUES
 -- stored when Yahoo published a ratio: 1.80 of dividend for a price of 100
 (1, 0.018, 1.80, 20, 5),
 -- stored as Yahoo publishes it now, in percent: 1.08 for a price of 333.6
 (2, 0.32, 1.08, 38.3, 8.71),
 -- a percentage on a row without the figures that give the price
 (3, 1.45, NULL, NULL, NULL);
"""


def _alembic(url: str, *arguments: str) -> None:
    """Run Alembic in its own process (its logging setup must not leak into pytest)."""
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-3000:]
    if arguments[0] == "upgrade":
        _pause_background_jobs(url)


# Jobs the migrations schedule on the price tables (compression, refresh of the
# weekly and monthly aggregates).
BACKGROUND_JOBS = ["policy_compression", "policy_refresh_continuous_aggregate"]


def _pause_background_jobs(url: str, timeout: float = 60) -> None:
    """Unschedule the TimescaleDB jobs of the test database, and wait for a running one.

    A job created by an upgrade starts within seconds, at a moment no test chose:
    one compressing a chunk while the duplicate cleanup deleted from it ended in a
    deadlock. The tests that need a compression or a refresh run it themselves
    (``compress_chunk``, ``refresh_continuous_aggregate``).
    """
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            if not connection.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).scalar():
                return
            connection.execute(
                text("""
                    SELECT alter_job(job_id, scheduled => false)
                    FROM timescaledb_information.jobs WHERE proc_name = ANY(:jobs)
                """),
                {"jobs": BACKGROUND_JOBS},
            )
        deadline = time.monotonic() + timeout
        while True:
            with engine.connect() as connection:
                running = connection.execute(
                    text("""
                        SELECT count(*) FROM timescaledb_information.job_stats s
                        JOIN timescaledb_information.jobs j USING (job_id)
                        WHERE j.proc_name = ANY(:jobs) AND s.job_status = 'Running'
                    """),
                    {"jobs": BACKGROUND_JOBS},
                ).scalar()
            if not running:
                return
            assert time.monotonic() < deadline, f"{running} TimescaleDB job(s) still running"
            time.sleep(0.2)
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def database_url():
    """A temporary database on the test server, dropped at the end."""
    server = make_url(SERVER_URL)
    name = f"fonrex_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield server.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="module")
def engine(database_url):
    """Database migrated to 013, filled with old-shape prices, then migrated to head.

    Sessions run in the New York time zone, to show that nothing read from the
    table depends on the time zone of the session.
    """
    _alembic(database_url, "upgrade", "013")
    setup = create_engine(database_url, poolclass=NullPool)
    with setup.begin() as connection:
        connection.execute(text(OLD_SHAPE_DATA))
        name = make_url(database_url).database
        connection.execute(text(f"ALTER DATABASE \"{name}\" SET timezone = 'America/New_York'"))
    setup.dispose()
    _alembic(database_url, "upgrade", "head")

    engine = create_engine(database_url, poolclass=NullPool)
    yield engine
    engine.dispose()


def _series(engine, listing_id: int, resolution: str = "1D") -> dict[date, float]:
    with engine.connect() as connection:
        rows = connection.execute(
            text("""
                SELECT (time AT TIME ZONE 'UTC')::date, close FROM prices_eod
                WHERE asset_listing_id = :listing AND resolution = :resolution
                ORDER BY time
            """),
            {"listing": listing_id, "resolution": resolution},
        ).all()
    return dict(rows)


def _bar(day: date, close: float) -> dict:
    return {
        "timestamp": session_timestamp(day),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 100,
        "source": "yfinance",
    }


@pytest.fixture
def ingestion(engine):
    database = MagicMock()
    database.get_session.side_effect = sessionmaker(bind=engine)
    return HistoricalIngestionService(db_service=database, query_service=MagicMock())


class TestMigrationOfExistingPrices:
    def test_every_bar_is_at_midnight_utc(self, engine):
        with engine.connect() as connection:
            off_midnight = connection.execute(
                text("SELECT count(*) FROM prices_eod WHERE time <> date_trunc('day', time, 'UTC')")
            ).scalar()
        assert off_midnight == 0

    def test_european_sessions_are_no_longer_dated_the_day_before(self, engine):
        assert _series(engine, 10) == {
            date(2020, 3, 2): 60.5,
            date(2024, 1, 8): 90.5,
            date(2024, 1, 9): 91.5,
        }

    def test_listings_of_one_instrument_have_separate_series(self, engine):
        assert _series(engine, 11) == {date(2024, 1, 8): 100.5, date(2024, 1, 9): 101.5}

    def test_american_asian_and_fallback_rows_get_their_session_date(self, engine):
        assert _series(engine, 20) == {
            date(2020, 3, 2): 70.5,  # was in a compressed chunk
            date(2024, 1, 8): 180.5,
            date(2024, 1, 9): 181.5,  # the row that named no listing
            date(2024, 1, 10): 182.5,  # TradingView opening, same day
            date(2024, 1, 11): 183.5,  # two fetches merged, the larger volume kept
            date(2024, 1, 17): 1.0,  # Tokyo midnight
            date(2024, 1, 18): 2.0,  # Sydney summer midnight
        }

    def test_weekly_bars_live_next_to_daily_bars(self, engine):
        assert _series(engine, 20, "1W") == {date(2024, 1, 15): 188.0}

    def test_instrument_without_listing_gets_one_and_keeps_its_prices(self, engine):
        with engine.connect() as connection:
            listing = connection.execute(
                text("SELECT id, ticker, source, is_primary FROM asset_listings WHERE asset_id = 3")
            ).one()
        assert (listing.ticker, listing.source, listing.is_primary) == (
            "ORPHAN",
            "migration_014",
            True,
        )
        assert _series(engine, listing.id) == {date(2024, 1, 8): 10.5}

    def test_table_is_a_compressed_hypertable_keyed_by_listing(self, engine):
        with engine.connect() as connection:
            key = connection.execute(
                text("""
                    SELECT array_agg(a.attname::text ORDER BY k.position)
                    FROM pg_index i
                    CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, position)
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                    WHERE i.indrelid = 'prices_eod'::regclass AND i.indisprimary
                """)
            ).scalar()
            compression = connection.execute(
                text("""
                    SELECT compression_enabled FROM timescaledb_information.hypertables
                    WHERE hypertable_name = 'prices_eod'
                """)
            ).scalar()
            # The jobs view names the aggregate of a refresh policy, or its
            # materialisation hypertable in older TimescaleDB versions.
            jobs = connection.execute(
                text("""
                    SELECT j.proc_name::text, COALESCE(a.view_name, j.hypertable_name)::text
                    FROM timescaledb_information.jobs j
                    LEFT JOIN timescaledb_information.continuous_aggregates a
                      ON a.materialization_hypertable_schema = j.hypertable_schema
                     AND a.materialization_hypertable_name = j.hypertable_name
                    WHERE j.proc_name IN (
                        'policy_compression', 'policy_refresh_continuous_aggregate'
                    )
                    ORDER BY 1, 2
                """)
            ).all()
        assert key == ["asset_listing_id", "resolution", "time"]
        assert compression is True
        assert [tuple(job) for job in jobs] == [
            ("policy_compression", "prices_eod"),
            ("policy_refresh_continuous_aggregate", "prices_monthly"),
            ("policy_refresh_continuous_aggregate", "prices_weekly"),
        ]


class TestIngestionOnPostgres:
    def test_listings_and_resolutions_do_not_overwrite_each_other(self, ingestion, engine):
        day = date(2024, 2, 5)
        for listing_id, asset_id, resolution, close in (
            (10, 1, "1D", 90.0),
            (11, 1, "1D", 100.0),
            (11, 1, "1W", 105.0),
        ):
            bars = normalize_bars([_bar(day, close)], asset_id, listing_id, resolution)
            assert ingestion._upsert_prices_eod_sync(bars) == 1

        assert _series(engine, 10)[day] == 90.0
        assert _series(engine, 11)[day] == 100.0
        assert _series(engine, 11, "1W")[day] == 105.0

    def test_a_bar_of_a_compressed_chunk_is_updated_in_place(self, ingestion, engine):
        with engine.begin() as connection:
            compressed = connection.execute(
                text("""
                    SELECT count(compress_chunk(c, if_not_compressed => true))
                    FROM show_chunks('prices_eod', older_than => DATE '2021-01-01') c
                """)
            ).scalar()
        assert compressed >= 1

        bars = normalize_bars([_bar(date(2020, 3, 2), 77.0)], 2, 20, "1D")
        ingestion._upsert_prices_eod_sync(bars)

        assert _series(engine, 20)[date(2020, 3, 2)] == 77.0
        assert _series(engine, 10)[date(2020, 3, 2)] == 60.5  # the other listing is untouched

    def test_forced_refresh_replaces_the_range(self, ingestion, engine):
        first, stray, last = date(2024, 3, 4), date(2024, 3, 5), date(2024, 3, 6)
        seed = normalize_bars([_bar(first, 1.0), _bar(stray, 2.0)], 2, 20, "1D")
        ingestion._upsert_prices_eod_sync(seed)

        fresh = normalize_bars([_bar(first, 1.5), _bar(last, 3.5)], 2, 20, "1D")
        ingestion._upsert_prices_eod_sync(fresh, replace=True)

        march = {day: close for day, close in _series(engine, 20).items() if day.month == 3}
        assert march == {date(2020, 3, 2): 77.0, first: 1.5, last: 3.5}


class TestReadsOnPostgres:
    @pytest.fixture
    async def query_service(self, database_url):
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        yield QueryService(session_factory=async_sessionmaker(async_engine))
        await async_engine.dispose()

    async def test_history_of_a_ticker_is_the_series_of_its_listing(self, query_service):
        day = date(2024, 1, 8)

        eur = await query_service.get_history("VWCE", start_date=day, end_date=day)
        usd = await query_service.get_history("VWRA", start_date=day, end_date=day)

        assert [(row["time"], row["close"]) for row in eur] == [(session_timestamp(day), 90.5)]
        assert [(row["time"], row["close"]) for row in usd] == [(session_timestamp(day), 100.5)]

    async def test_range_is_given_in_session_dates(self, query_service):
        assert await query_service.get_history_range("VWRA") == {
            "min_date": date(2024, 1, 8),
            "max_date": date(2024, 2, 5),
            "count": 3,
        }

    async def test_weekly_history_falls_back_on_the_aggregate_of_the_listing(self, query_service):
        weeks = await query_service.get_history(
            "VWCE", start_date=date(2024, 1, 8), end_date=date(2024, 1, 14), interval="weekly"
        )

        assert len(weeks) == 1
        assert weeks[0]["time"] == datetime(2024, 1, 8, tzinfo=timezone.utc)  # a Monday
        assert (weeks[0]["open"], weeks[0]["close"], weeks[0]["volume"]) == (90.0, 91.5, 2100)

    async def test_technical_data_is_read_per_listing(self, engine):
        repository = SqlAlchemyTechnicalRepository(sessionmaker(bind=engine))

        series = await repository.resolve_series("VWCE")
        frame = await repository.load_ohlcv(
            series, "1D", from_date=date(2024, 1, 8), to_date=date(2024, 1, 9)
        )

        assert series == MarketSeries(asset_id=1, listing_id=10)
        assert list(frame.index) == [
            pd.Timestamp("2024-01-08", tz="UTC"),
            pd.Timestamp("2024-01-09", tz="UTC"),
        ]
        assert list(frame["close"]) == [90.5, 91.5]

    def test_zipline_bundle_reads_the_primary_listing_on_its_session_dates(self, engine):
        source = FonRexBundleDataSource(engine=engine, tickers=["VWRA", "VWCE"])

        bars = list(source.iter_tickers(pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-31")))

        assert [entry.metadata.symbol for entry in bars] == ["VWRA"]
        assert list(bars[0].frame.index) == [pd.Timestamp("2024-01-08"), pd.Timestamp("2024-01-09")]
        assert list(bars[0].frame["close"]) == [100.5, 101.5]


class TestSourceSymbolOnPostgres:
    """The verified symbol of a listing is stored in its ``YahooFinance`` mapping."""

    class Yahoo:
        def __init__(self):
            self.searched = []

        def search(self, isin):
            self.searched.append(isin)
            return [YahooCandidate("VWCE.DE", "ETF", 20001.0)]

        def quote(self, symbol):
            return YahooQuote("EUR", 120.0)

    @pytest.fixture
    def resolver(self, engine):
        database = MagicMock()
        database.get_session.side_effect = sessionmaker(bind=engine)
        yahoo = self.Yahoo()
        resolver = YahooSymbolResolver(database, yahoo)
        resolver.yahoo = yahoo
        return resolver

    def test_symbol_is_stored_then_reused(self, resolver, engine):
        assert resolver.resolve_sync(10).symbol == "VWCE.DE"  # EUR listing
        assert resolver.resolve_sync(10).symbol == "VWCE.DE"

        assert resolver.yahoo.searched == ["IE00BK5BQT80"]  # asked once
        with engine.connect() as connection:
            stored = connection.execute(
                text("""
                    SELECT provider_ticker, source, is_active, last_verified_at IS NOT NULL
                    FROM asset_mappings
                    WHERE asset_listing_id = 10 AND provider_name = 'YahooFinance'
                """)
            ).one()
        assert tuple(stored) == ("VWCE.DE", "isin_search", True, True)

    def test_listing_in_another_currency_is_refused_and_not_asked_again(self, resolver):
        first = resolver.resolve_sync(11)  # USD listing of the same instrument
        second = resolver.resolve_sync(11)

        assert not first.found and "VWCE.DE (EUR)" in first.reason
        assert not second.found and "checked on" in second.reason
        assert resolver.yahoo.searched == ["IE00BK5BQT80"]

    def test_symbol_set_by_hand_as_documented_in_the_readme(self, resolver, engine):
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO asset_mappings (asset_id, asset_listing_id, provider_name,
                        provider_ticker, source, is_active, failure_count, created_at, updated_at)
                    SELECT l.asset_id, l.id, 'YahooFinance', 'VWRA.L', 'manual', true, 0, now(), now()
                    FROM asset_listings l WHERE l.ticker = 'VWRA' AND l.currency = 'USD'
                    ON CONFLICT (asset_listing_id, provider_name)
                    DO UPDATE SET provider_ticker = EXCLUDED.provider_ticker,
                                  source = 'manual', is_active = true
                """)
            )

        assert resolver.resolve_sync(11).symbol == "VWRA.L"


class TestStoredDividendYieldsAreRatios:
    def _yields(self, engine) -> dict[int, float]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT asset_id, dividend_yield FROM fundamentals_highlights")
            ).all()
        return {asset_id: float(value) for asset_id, value in rows}

    def test_percentages_are_converted_and_ratios_left_alone(self, engine):
        assert self._yields(engine) == {1: 0.018, 2: 0.0032, 3: 0.0145}

    def test_running_the_correction_again_changes_nothing(self, database_url, engine):
        _alembic(database_url, "downgrade", "014")
        _alembic(database_url, "upgrade", "head")

        assert self._yields(engine) == {1: 0.018, 2: 0.0032, 3: 0.0145}


class TestAdjustmentSchemeOnPostgres:
    """Revision 016: the adjustment scheme of each stored series (``historical/adjustment.py``)."""

    def _schemes(self, engine) -> list[tuple]:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT asset_listing_id, resolution, scheme FROM price_series_adjustments")
            ).all()

    def test_series_stored_before_have_no_scheme_and_recording_it_is_an_upsert(self, engine):
        from historical.adjustment import ADJUSTMENT_SCHEME, record_series_scheme

        assert self._schemes(engine) == []  # fetched again in full at their next ingestion

        session = sessionmaker(bind=engine)()
        try:
            record_series_scheme(session, 20, "1D")
            record_series_scheme(session, 20, "1D")
            session.commit()
        finally:
            session.close()
        assert self._schemes(engine) == [(20, "1D", ADJUSTMENT_SCHEME)]

    def test_stored_range_and_edge_bars_are_read_in_session_dates(self, engine):
        from historical.adjustment import edge_bars, stored_series

        session = sessionmaker(bind=engine)()
        try:
            stored = stored_series(session, 11, "1D")
            newest = edge_bars(session, 11, "1D", True, 1)
            oldest = edge_bars(session, 11, "1D", False, 2)
        finally:
            session.close()
        # Listing 11 holds the two migrated sessions, and a bar written by an earlier test.
        assert stored.first == date(2024, 1, 8)
        assert [session_date(bar["time"]) for bar in newest] == [stored.last]
        assert [(session_date(bar["time"]), bar["close"]) for bar in oldest] == [
            (date(2024, 1, 8), 100.5),
            (date(2024, 1, 9), 101.5),
        ]

    def test_downgrade_drops_the_table_and_upgrade_creates_it_again(self, database_url, engine):
        _alembic(database_url, "downgrade", "015")
        with engine.connect() as connection:
            table = connection.execute(text("SELECT to_regclass('price_series_adjustments')"))
            assert table.scalar() is None
        _alembic(database_url, "upgrade", "head")
        assert self._schemes(engine) == []


class TestMacroRatesFromSeveralSources:
    """Revision 017: ECB series names fit, and each row says its source."""

    def test_an_ecb_series_is_stored_next_to_fred(self, engine):
        series_id = "YC.B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y"
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO macro_rates_cache
                        (series_id, source, label, value, unit, observation_date)
                    VALUES (:series_id, 'ecb', 'AAA 10Y', -0.005215, 'ratio', DATE '2020-08-03')
                """),
                {"series_id": series_id},
            )
            stored = connection.execute(
                text("SELECT source, value FROM macro_rates_cache WHERE series_id = :series_id"),
                {"series_id": series_id},
            ).one()
        assert (stored.source, float(stored.value)) == ("ecb", -0.005215)

    def test_downgrade_drops_the_long_names_then_upgrade_marks_fred_rows(
        self, database_url, engine
    ):
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO macro_rates_cache (series_id, label, value, unit, observation_date)
                    VALUES ('DGS10', '10Y', 0.0412, 'percent', DATE '2026-10-08')
                """)
            )

        _alembic(database_url, "downgrade", "016")
        with engine.connect() as connection:
            names = connection.execute(text("SELECT series_id FROM macro_rates_cache")).scalars()
            assert list(names) == ["DGS10"]

        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            sources = connection.execute(
                text("SELECT DISTINCT source FROM macro_rates_cache")
            ).scalars()
            assert list(sources) == ["fred"]


class TestStatementsCurrencyIsRecordedOrUnknown:
    """Revision 018: the USD written by default on every statement becomes unknown."""

    @staticmethod
    def _currencies(engine) -> dict[str, str | None]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT statement_type, currency FROM financial_statements
                    WHERE period_end = DATE '2025-12-31'
                """)
            ).all()
        return dict(rows)

    @staticmethod
    def _default(engine) -> str | None:
        with engine.connect() as connection:
            return connection.execute(
                text("""
                    SELECT column_default FROM information_schema.columns
                    WHERE table_name = 'financial_statements' AND column_name = 'currency'
                """)
            ).scalar()

    def test_default_usd_becomes_unknown_and_comes_back_on_downgrade(self, database_url, engine):
        _alembic(database_url, "downgrade", "017")
        with engine.begin() as connection:
            asset_id = connection.execute(text("SELECT min(id) FROM assets")).scalar()
            connection.execute(
                text("""
                    INSERT INTO financial_statements
                        (asset_id, statement_type, period_type, period_end)
                    VALUES (:asset, 'income', 'annual', DATE '2025-12-31')
                """),
                {"asset": asset_id},
            )
        assert self._currencies(engine) == {"income": "USD"}

        _alembic(database_url, "upgrade", "head")
        assert self._currencies(engine) == {"income": None}
        assert self._default(engine) is None

        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO financial_statements
                        (asset_id, statement_type, period_type, period_end, currency)
                    VALUES (:asset, 'balance', 'annual', DATE '2025-12-31', 'EUR')
                """),
                {"asset": asset_id},
            )
        _alembic(database_url, "downgrade", "017")
        assert self._currencies(engine) == {"income": "USD", "balance": "EUR"}
        assert "USD" in self._default(engine)

        _alembic(database_url, "upgrade", "head")
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM financial_statements WHERE period_end = DATE '2025-12-31'")
            )


class TestTheQuarterlyInsertOnPostgres:
    """``statement_store.insert_rows`` builds ``ON CONFLICT DO NOTHING`` for this dialect."""

    PERIOD = date(2030, 6, 30)

    def _revenue(self, engine, asset_id: int) -> Decimal | None:
        with engine.connect() as connection:
            return connection.execute(
                text(
                    """
                    SELECT revenue FROM financial_statements
                    WHERE asset_id = :asset AND statement_type = 'income'
                      AND period_type = 'quarterly' AND period_end = :end
                    """
                ),
                {"asset": asset_id, "end": self.PERIOD},
            ).scalar()

    def test_a_quarter_is_written_once_and_never_replaced(self, database_url, engine):
        # The guarantee the store exists for: two enrichments may both believe a period is
        # missing, and the database - not a value read before the request - decides.
        from database.service import DatabaseService
        from financials.enrichment import statement_store

        service = DatabaseService(database_url)
        try:
            with engine.begin() as connection:
                asset_id = connection.execute(text("SELECT min(id) FROM assets")).scalar()
            row = {
                "asset_id": asset_id,
                "statement_type": "income",
                "period_type": "quarterly",
                "period_end": self.PERIOD,
                "currency": "EUR",
                "revenue": Decimal("100.00"),
            }
            assert statement_store.insert_rows(service, [row]) == 1
            assert statement_store.insert_rows(service, [{**row, "revenue": Decimal("999.00")}]) == 0
            assert self._revenue(engine, asset_id) == Decimal("100.00")
        finally:
            with engine.begin() as connection:
                connection.execute(
                    text("DELETE FROM financial_statements WHERE period_end = :end"),
                    {"end": self.PERIOD},
                )
            service.engine.dispose()


def _empty_statement_queries() -> tuple[str, str]:
    """The count and the deletion of all-NULL statement rows, as docs/data-model.md gives them."""
    doc = (PROJECT_ROOT / "docs" / "data-model.md").read_text()
    section = doc.split("*Maintenance after the upgrade", 1)[1]
    block = section.split("```sql", 1)[1].split("```", 1)[0]
    count = re.search(r"SELECT count\(\*\)\s+FROM financial_statements.*?;", block, re.S)
    delete = re.search(r"DELETE FROM financial_statements.*?;", block, re.S)
    assert count and delete, "the cleanup SQL of docs/data-model.md was not found"
    return count.group(0), delete.group(0)


class TestEmptyStatementRowsCleanup:
    """The one-off SQL of docs/data-model.md deletes the rows with no figure, and only them."""

    def test_a_row_without_figures_goes_and_a_zero_stays(self, engine):
        count_sql, delete_sql = _empty_statement_queries()
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (93, 'IZEA', 'IZEA Worldwide', 'USD', true, 'US46604H2085', 'EQUITY');
                    INSERT INTO financial_statements
                        (asset_id, statement_type, period_type, period_end, currency,
                         fetched_at, tax_provision)
                    VALUES
                        (93, 'income', 'quarterly', DATE '2025-03-31', 'USD', now(), NULL),
                        (93, 'income', 'quarterly', DATE '2025-06-30', 'USD', now(), 0);
                """)
            )
        try:
            with engine.begin() as connection:
                counted = connection.execute(text(count_sql)).scalar()
                deleted = connection.execute(text(delete_sql)).rowcount
                kept = connection.execute(
                    text("SELECT period_end FROM financial_statements WHERE asset_id = 93")
                ).scalars()
                assert list(kept) == [date(2025, 6, 30)]
            assert deleted == counted >= 1
        finally:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM financial_statements WHERE asset_id = 93"))
                connection.execute(text("DELETE FROM assets WHERE id = 93"))


class TestYahooEpochDatesBecomeUnknown:
    """Revision 019: the 1970-01-01 dates written from Yahoo epoch seconds are dropped."""

    def test_only_the_1970_dates_become_null(self, database_url, engine):
        _alembic(database_url, "downgrade", "018")
        with engine.begin() as connection:
            asset_ids = (
                connection.execute(
                    text("SELECT asset_id FROM fundamentals_highlights ORDER BY asset_id LIMIT 2")
                )
                .scalars()
                .all()
            )
            wrong, right = asset_ids
            connection.execute(
                text("""
                    UPDATE fundamentals_highlights
                    SET dividend_ex_date = DATE '1970-01-01', shares_short_date = DATE '1970-01-01'
                    WHERE asset_id = :asset
                """),
                {"asset": wrong},
            )
            connection.execute(
                text("""
                    UPDATE fundamentals_highlights
                    SET dividend_ex_date = DATE '2026-08-11', shares_short_date = DATE '2026-09-15'
                    WHERE asset_id = :asset
                """),
                {"asset": right},
            )

        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT asset_id, dividend_ex_date, shares_short_date
                    FROM fundamentals_highlights WHERE asset_id IN (:wrong, :right)
                """),
                {"wrong": wrong, "right": right},
            ).all()
        dates = {asset_id: (ex_date, short_date) for asset_id, ex_date, short_date in rows}
        assert dates == {
            wrong: (None, None),
            right: (date(2026, 8, 11), date(2026, 9, 15)),
        }


# Price relations a migration must not hold while it waits: the tables, the
# aggregates, their chunks and materialisation hypertables (named "_hyper_…",
# "_materialized_hypertable_…", "_compressed_hypertable_…"). The catalog of the
# jobs is not one of them.
PRICE_RELATIONS_HELD = r"""
    SELECT DISTINCT c.relname::text
    FROM pg_locks l
    JOIN pg_class c ON c.oid = l.relation
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE l.pid = :pid AND l.granted
      AND (c.relname IN ('prices_eod', 'prices_weekly', 'prices_monthly')
           OR (n.nspname = '_timescaledb_internal' AND c.relname LIKE '\_%'))
"""


def _migrate_while_prices_are_read(database_url: str, engine, *arguments: str) -> set[str]:
    """Run Alembic while another session reads ``prices_eod``, as a TimescaleDB job does.

    Return the price relations the migration held while it waited for that
    session: holding any of them is what let a background job and the migration
    wait for each other (deadlock).
    """
    name = make_url(database_url).database
    reader = engine.connect()
    transaction = reader.begin()
    reader.execute(text("SELECT count(*) FROM prices_eod")).scalar()
    process = subprocess.Popen(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    held = None
    try:
        deadline = time.monotonic() + 30
        while held is None and time.monotonic() < deadline and process.poll() is None:
            with engine.connect() as observer:
                pid = observer.execute(
                    text("""
                        SELECT pid FROM pg_stat_activity
                        WHERE datname = :name AND wait_event_type = 'Lock'
                          AND pid <> :reader
                          -- not a TimescaleDB job waiting too
                          AND backend_type = 'client backend'
                    """),
                    {"name": name, "reader": reader.connection.dbapi_connection.get_backend_pid()},
                ).scalar()
                if pid is not None:
                    held = set(observer.execute(text(PRICE_RELATIONS_HELD), {"pid": pid}).scalars())
            time.sleep(0.05)
    finally:
        transaction.rollback()
        reader.close()
        _stdout, stderr = process.communicate(timeout=120)
    assert process.returncode == 0, stderr[-3000:]
    assert held is not None, "the migration did not wait for the session reading prices_eod"
    return held


class TestMigrationIsReversible:
    def test_migration_waits_for_a_job_on_the_prices_without_holding_them(
        self, database_url, engine
    ):
        """A compression or refresh job running during the migration is waited for.

        The migration takes the price tables before anything else. Holding a chunk
        while waiting, it deadlocked with a compression job (CI, downgrade then
        upgrade).
        """
        assert _migrate_while_prices_are_read(database_url, engine, "downgrade", "013") == set()
        assert _migrate_while_prices_are_read(database_url, engine, "upgrade", "head") == set()

    def test_downgrade_then_upgrade(self, database_url, engine):
        """The former key holds one bar per instrument and instant: going back
        keeps the series of the primary listing, which survives the round trip."""
        primary_listing_before = _series(engine, 11)
        single_listing_before = _series(engine, 20)

        _alembic(database_url, "downgrade", "013")
        with engine.connect() as connection:
            old_key = connection.execute(
                text("""
                    SELECT count(*) FROM pg_constraint
                    WHERE conrelid = 'prices_eod'::regclass
                      AND conname = 'prices_eod_timestamp_asset_id_key'
                """)
            ).scalar()
        assert old_key == 1

        _alembic(database_url, "upgrade", "head")
        assert _series(engine, 11) == primary_listing_before
        assert _series(engine, 20) == single_listing_before


class TestDividendColumnsOnPostgres:
    """Revision 032: ``dividend`` and ``split_ratio`` on a compressed hypertable."""

    DAY = date(2020, 3, 2)  # a bar of listing 20, in a chunk older than the policy

    @staticmethod
    def _compress_old_chunks(engine) -> None:
        with engine.begin() as connection:
            compressed = connection.execute(
                text("""
                    SELECT count(compress_chunk(c, if_not_compressed => true))
                    FROM show_chunks('prices_eod', older_than => DATE '2021-01-01') c
                """)
            ).scalar()
        assert compressed >= 1

    @staticmethod
    def _columns(engine) -> list[tuple]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT column_name::text, data_type::text, is_nullable::text, column_default
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'prices_eod'
                      AND column_name IN ('dividend', 'split_ratio')
                    ORDER BY column_name
                """)
            ).all()
        return [tuple(row) for row in rows]

    @staticmethod
    def _scheme_length(engine) -> int:
        with engine.connect() as connection:
            return connection.execute(
                text("""
                    SELECT character_maximum_length FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'price_series_adjustments' AND column_name = 'scheme'
                """)
            ).scalar()

    @staticmethod
    def _price_jobs(engine) -> list[tuple]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT proc_name::text, schedule_interval::text,
                           (config - 'hypertable_id' - 'mat_hypertable_id')::text
                    FROM timescaledb_information.jobs WHERE proc_name = ANY(:jobs)
                    ORDER BY 1, 3
                """),
                {"jobs": BACKGROUND_JOBS},
            ).all()
        return [tuple(row) for row in rows]

    def test_compressed_bars_survive_the_round_trip_and_stay_unknown(self, database_url, engine):
        known = "close:splits"
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM price_series_adjustments"))
            connection.execute(
                text("""
                    INSERT INTO price_series_adjustments
                        (asset_listing_id, resolution, scheme, fetched_at)
                    VALUES (20, '1D', :long, now()), (11, '1D', :known, now())
                """),
                {"long": "x" * 80, "known": known},
            )
        self._compress_old_chunks(engine)
        before = _series(engine, 20)
        jobs_before = self._price_jobs(engine)
        assert self.DAY in before
        assert len(jobs_before) == 3

        _alembic(database_url, "downgrade", "031")
        assert self._columns(engine) == []
        assert self._scheme_length(engine) == 40
        assert self._price_jobs(engine) == jobs_before
        _pause_background_jobs(database_url)
        with engine.begin() as connection:
            schemes = connection.execute(
                text("SELECT asset_listing_id, scheme FROM price_series_adjustments")
            ).all()
            connection.execute(text("DELETE FROM price_series_adjustments"))
        assert [tuple(row) for row in schemes] == [(11, known)]
        assert _series(engine, 20) == before

        self._compress_old_chunks(engine)
        _alembic(database_url, "upgrade", "head")
        assert self._columns(engine) == [
            ("dividend", "double precision", "YES", None),
            ("split_ratio", "double precision", "YES", None),
        ]
        assert self._scheme_length(engine) == 80
        assert _series(engine, 20) == before
        with engine.connect() as connection:
            filled = connection.execute(
                text("""
                    SELECT count(*) FROM prices_eod
                    WHERE dividend IS NOT NULL OR split_ratio IS NOT NULL
                """)
            ).scalar()
        assert filled == 0  # unknown, never zero

    def test_a_dividend_is_written_on_a_bar_of_a_compressed_chunk(self, ingestion, engine):
        self._compress_old_chunks(engine)
        close = _series(engine, 20)[self.DAY]
        bar = normalize_bars([_bar(self.DAY, close)], 2, 20, "1D")[0]
        ingestion._upsert_prices_eod_sync([{**bar, "dividend": 0.77, "split_ratio": 0.0}])

        with engine.connect() as connection:
            stored = connection.execute(
                text("""
                    SELECT close, dividend, split_ratio FROM prices_eod
                    WHERE asset_listing_id = 20 AND resolution = '1D' AND time = :time
                """),
                {"time": session_timestamp(self.DAY)},
            ).one()
        assert tuple(stored) == (close, 0.77, 0.0)

    async def test_the_history_gives_the_dividend_and_keeps_an_unknown_one_null(
        self, database_url, engine
    ):
        service = QueryService(database_url)
        try:
            known = await service.get_history("AAPL", self.DAY, self.DAY)
            unknown = await service.get_history("VWCE", self.DAY, self.DAY)
        finally:
            await service.close()
        assert [bar["dividend"] for bar in known] == [0.77]
        assert [bar["dividend"] for bar in unknown] == [None]

    def test_a_full_fetch_after_a_split_rewrites_the_dividend_with_the_close(
        self, ingestion, engine
    ):
        self._compress_old_chunks(engine)
        close = _series(engine, 20)[self.DAY]
        raw = {**_bar(self.DAY, close / 4), "dividend": 0.77 / 4, "split_ratio": 0.0}
        ingestion._upsert_prices_eod_sync(normalize_bars([raw], 2, 20, "1D"), replace=True)

        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT close, dividend FROM prices_eod
                    WHERE asset_listing_id = 20 AND resolution = '1D' AND time = :time
                """),
                {"time": session_timestamp(self.DAY)},
            ).all()
        assert [tuple(row) for row in rows] == [(close / 4, 0.77 / 4)]


class TestListingDuplicatesOnPostgres:
    """``scripts/clean_listing_duplicates.py --move-prices`` on compressed chunks."""

    DATA = """
        INSERT INTO assets (id, ticker, name, currency, is_active, isin) VALUES
         (9101, 'DUPL', 'Duplicated ETF', 'USD', true, 'IE00TEST0461');
        INSERT INTO asset_listings
         (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
          created_at, updated_at)
        VALUES
         (9111, 9101, 'DUPL', 'NMS', 'USD', 'csv_import', false, true, now(), now()),
         (9112, 9101, 'DUPL', '', 'USD', 'csv_import', true, true, now(), now());
        INSERT INTO prices_eod
         (time, asset_id, asset_listing_id, open, high, low, close, adj_close, volume,
          resolution)
        VALUES
         ('2020-06-01 00:00+00', 9101, 9111, 50, 50, 50, 50.0, 50.0, 100, '1D'),
         -- no volume on the kept bar: the duplicate's bar of the session fills it
         ('2020-06-02 00:00+00', 9101, 9111, 51, 51, 51, 51.0, 51.0, NULL, '1D'),
         -- the same sessions again, within the tolerance: compared, then dropped
         ('2020-06-01 00:00+00', 9101, 9112, 50, 50, 50, 50.0, 50.0, 100, '1D'),
         ('2020-06-02 00:00+00', 9101, 9112, 51, 51, 51, 51.2, 51.2, 300, '1D'),
         -- sessions the kept listing lacks: moved
         ('2020-06-03 00:00+00', 9101, 9112, 52, 52, 52, 52.0, 52.0, 100, '1D'),
         ('2020-06-08 00:00+00', 9101, 9112, 53, 53, 53, 53.0, 53.0, 100, '1D');
        INSERT INTO price_series_adjustments (asset_listing_id, resolution, scheme, fetched_at)
        VALUES (9111, '1D', 'close:splits;adj_close:splits+dividends', now());
    """

    @staticmethod
    def _schemes(engine) -> list[str]:
        with engine.connect() as connection:
            return list(
                connection.execute(
                    text("""
                        SELECT resolution FROM price_series_adjustments
                        WHERE asset_listing_id = 9111 ORDER BY 1
                    """)
                ).scalars()
            )

    @staticmethod
    def _weekly(engine) -> dict[tuple[int, date], float]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT asset_listing_id, (bucket AT TIME ZONE 'UTC')::date, close
                    FROM prices_weekly WHERE asset_id = 9101 ORDER BY 1, 2
                """)
            ).all()
        return {(listing, day): close for listing, day, close in rows}

    @staticmethod
    def _materialise(engine) -> None:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(
                text("CALL refresh_continuous_aggregate('prices_weekly', '2020-05-25', '2020-06-22')")
            )

    def test_bars_of_compressed_chunks_move_and_the_aggregates_follow(self, engine):
        from scripts.clean_listing_duplicates import clean_duplicates, find_duplicates

        try:
            with engine.begin() as connection:
                connection.execute(text(self.DATA))
                compressed = connection.execute(
                    text("""
                        SELECT count(compress_chunk(c, if_not_compressed => true))
                        FROM show_chunks('prices_eod', older_than => DATE '2021-01-01') c
                    """)
                ).scalar()
            assert compressed >= 1
            self._materialise(engine)
            # Materialised: the aggregates no longer read prices_eod for these weeks.
            assert self._weekly(engine) == {
                (9111, date(2020, 6, 1)): 51.0,
                (9112, date(2020, 6, 1)): 52.0,
                (9112, date(2020, 6, 8)): 53.0,
            }

            session = sessionmaker(bind=engine)()
            try:
                duplicates = find_duplicates(session, isin_filter="IE00TEST0461")
                assert [(d.duplicate_id, d.kept_id) for d in duplicates] == [(9112, 9111)]
                rehearsal = clean_duplicates(session, duplicates, dry_run=True, move_prices=True)
                assert [(m.moved, m.dropped) for m in rehearsal["price_moves"]] == [(2, 2)]
                assert _series(engine, 9111) == {date(2020, 6, 1): 50.0, date(2020, 6, 2): 51.0}
                assert self._schemes(engine) == ["1D"]

                result = clean_duplicates(session, duplicates, dry_run=False, move_prices=True)
            finally:
                session.close()

            assert [(m.moved, m.dropped, m.filled) for m in result["price_moves"]] == [(2, 2, 1)]
            assert result["listings_deleted"] == 1 and result["primaries_moved"] == 1
            with engine.connect() as connection:
                # Updated in its compressed chunk: the kept close stays, the volume is filled.
                kept_bar = connection.execute(
                    text("""
                        SELECT close, volume FROM prices_eod
                        WHERE asset_listing_id = 9111 AND time = '2020-06-02 00:00+00'
                    """)
                ).one()
            assert tuple(kept_bar) == (51.0, 300)
            assert _series(engine, 9111) == {
                date(2020, 6, 1): 50.0,
                date(2020, 6, 2): 51.0,
                date(2020, 6, 3): 52.0,
                date(2020, 6, 8): 53.0,
            }
            assert _series(engine, 9112) == {}
            # The daily series received bars: it is fetched again in full next time.
            assert self._schemes(engine) == []
            with engine.connect() as connection:
                listings = connection.execute(
                    text("SELECT id, is_primary FROM asset_listings WHERE asset_id = 9101")
                ).all()
            assert listings == [(9111, True)]
            # Refreshed by the script after its commit: the duplicate is gone from them.
            assert self._weekly(engine) == {
                (9111, date(2020, 6, 1)): 52.0,
                (9111, date(2020, 6, 8)): 53.0,
            }
        finally:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM prices_eod WHERE asset_id = 9101"))
                connection.execute(text("DELETE FROM assets WHERE id = 9101"))


class TestCleanupOnPostgres:
    """Runs last: it deletes rows the other tests read."""

    def test_old_bars_are_deleted_from_compressed_chunks_too(self, engine):
        from database.maintenance import DatabaseMaintenance

        maintenance = DatabaseMaintenance(engine, sessionmaker(bind=engine))
        # Keep everything since 1 January 2021: only the bars of 2020 are older.
        days_to_keep = (date.today() - date(2021, 1, 1)).days
        with engine.connect() as connection:
            before = connection.execute(text("SELECT count(*) FROM prices_eod")).scalar()
            old = connection.execute(
                text("SELECT count(*) FROM prices_eod WHERE time < '2021-01-01'")
            ).scalar()
        assert old > 0

        success, simulated, _error = maintenance.cleanup_old_data(days_to_keep, dry_run=True)
        assert success and simulated["deleted_records"] == old
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM prices_eod")).scalar() == before

        success, result, error = maintenance.cleanup_old_data(days_to_keep)
        assert success, error
        assert result["deleted_records"] == old
        assert result["cutoff_date"] == "2021-01-01"
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM prices_eod")).scalar() == (
                before - old
            )

    def test_zero_days_is_refused_and_deletes_nothing(self, engine):
        from database.maintenance import DatabaseMaintenance

        maintenance = DatabaseMaintenance(engine, sessionmaker(bind=engine))
        with engine.connect() as connection:
            before = connection.execute(text("SELECT count(*) FROM prices_eod")).scalar()

        success, _result, error = maintenance.cleanup_old_data(0)

        assert success is False and "days_to_keep" in error
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM prices_eod")).scalar() == before


class TestFactorReturnsOnPostgres:
    """Revision 020 and ``factors.store`` on the database of an installation."""

    @pytest.fixture
    async def library(self, database_url):
        from factors.french_library import parse_factor_csv, read_zip
        from factors.store import FactorLibrary

        fixtures = PROJECT_ROOT / "tests" / "fixtures" / "factors"

        def table(name):
            return parse_factor_csv(
                read_zip((fixtures / f"{name}_CSV.zip").read_bytes()), "monthly"
            )

        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        downloader = MagicMock()
        library = FactorLibrary(async_sessionmaker(async_engine), downloader=downloader)
        yield library, downloader, table
        await async_engine.dispose()

    @staticmethod
    def _stored(engine, dataset):
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT count(*) FROM factor_returns WHERE dataset = :dataset"),
                {"dataset": dataset},
            ).scalar()

    async def test_a_file_is_stored_whole_and_replaced_by_the_next_one(self, library, engine):
        library, downloader, table = library
        full = table("F-F_Research_Data_Factors")

        async def download(dataset, frequency):
            return full

        downloader.side_effect = download
        load = await library.refresh("us_3", "monthly")
        assert (load.status, load.periods) == ("fetched", 6)
        assert self._stored(engine, "us_3") == 6 * 4

        # The library revised its file: the next download replaces every row.
        revised = type(full)(
            factors=full.factors,
            rows={p: v for p, v in full.rows.items() if p.year == 2026},
            note=full.note,
        )

        async def download_revised(dataset, frequency):
            return revised

        downloader.side_effect = download_revised
        await library.refresh("us_3", "monthly", force=True)
        assert self._stored(engine, "us_3") == 3 * 4

        series = await library.series("us_3", "monthly", start=date(2026, 7, 1))
        assert list(series) == [date(2026, 7, 31), date(2026, 8, 31)]
        assert float(series[date(2026, 8, 31)]["MKT_RF"]) == 0.0256
        status = await library.status("us_3", "monthly")
        assert (status.status, status.periods, status.source_note) == ("fresh", 3, "CRSP 202608")

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        _alembic(database_url, "downgrade", "019")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT to_regclass('factor_returns')")).scalar() is None
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT to_regclass('factor_returns')")).scalar()
            assert connection.execute(text("SELECT to_regclass('factor_dataset_loads')")).scalar()


class TestExchangeRatesOnPostgres:
    """Revision 021 and ``macro.fx_rates`` on the database of an installation."""

    @pytest.fixture
    async def rates(self, database_url):
        from macro.fx_rates import EcbExchangeRates

        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        downloader = MagicMock()
        yield EcbExchangeRates(async_sessionmaker(async_engine), downloader=downloader), downloader
        await async_engine.dispose()

    async def test_history_then_only_the_days_after_the_last_one(self, rates):
        from decimal import Decimal

        rates, downloader = rates
        asked = []
        answers = [
            {date(2026, 10, 7): Decimal("1.0861"), date(2026, 10, 8): Decimal("1.0850")},
            # A correction of the 8th and a new day.
            {date(2026, 10, 8): Decimal("1.0851"), date(2026, 10, 9): Decimal("1.0790")},
        ]

        async def download(currency, start):
            asked.append((currency, start))
            return answers[len(asked) - 1]

        downloader.side_effect = download

        first = await rates.refresh("USD")
        assert (first.status, first.first_day, first.last_day) == (
            "fetched",
            date(2026, 10, 7),
            date(2026, 10, 8),
        )
        assert asked == [("USD", date(1999, 1, 4))]

        assert (await rates.refresh("USD")).status == "fresh"  # read a moment ago

        second = await rates.refresh("USD", force=True)
        assert asked[1] == ("USD", date(2026, 10, 1))  # a week before the last day stored
        assert (second.added, second.last_day) == (2, date(2026, 10, 9))
        assert await rates.per_euro("USD") == {
            date(2026, 10, 7): Decimal("1.08610000"),
            date(2026, 10, 8): Decimal("1.08510000"),
            date(2026, 10, 9): Decimal("1.07900000"),
        }
        euros = await rates.rates("USD", "EUR", start=date(2026, 10, 9))
        assert euros == {date(2026, 10, 9): Decimal("0.92678406")}

    async def test_a_failed_refresh_keeps_the_stored_days(self, rates):
        from decimal import Decimal

        rates, downloader = rates

        async def download(currency, start):
            return {date(2026, 10, 8): Decimal("0.8412")}

        downloader.side_effect = download
        await rates.refresh("GBP")
        downloader.side_effect = RuntimeError("ECB down\nmore")

        failed = await rates.refresh("GBP", force=True)

        assert (failed.status, failed.last_day, failed.reason) == (
            "failed",
            date(2026, 10, 8),
            "RuntimeError: ECB down",
        )
        assert await rates.per_euro("GBP") == {date(2026, 10, 8): Decimal("0.84120000")}

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        _alembic(database_url, "downgrade", "020")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT to_regclass('fx_rates')")).scalar() is None
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT to_regclass('fx_rates')")).scalar()


class TestMacroObservationsOnPostgres:
    """Revision 022: macro-economic series by period."""

    def test_a_revision_replaces_the_value_of_its_period(self, engine):
        upsert = text("""
            INSERT INTO macro_observations
                (source, indicator, geo, period, frequency, value, unit, status, fetched_at)
            VALUES ('eurostat', 'hicp', 'EA21', DATE '2026-09-01', 'monthly',
                    :value, 'ratio', :status, now())
            ON CONFLICT (source, indicator, geo, period)
            DO UPDATE SET value = EXCLUDED.value, status = EXCLUDED.status,
                          fetched_at = EXCLUDED.fetched_at
        """)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM macro_observations"))
            # The flash estimate, then the final figure a month later.
            connection.execute(upsert, {"value": "0.038", "status": "e"})
            connection.execute(upsert, {"value": "0.037", "status": None})
            rows = connection.execute(text("SELECT value, status FROM macro_observations")).all()
            connection.execute(text("DELETE FROM macro_observations"))
        assert [(str(value), status) for value, status in rows] == [("0.03700000", None)]

    @pytest.fixture
    async def eurostat(self, database_url, engine):
        from macro.eurostat_service import EurostatService

        with engine.begin() as connection:
            connection.execute(text("DELETE FROM macro_observations"))
            connection.execute(text("DELETE FROM macro_series_loads"))
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        downloader = MagicMock()
        yield EurostatService(async_sessionmaker(async_engine), downloader=downloader), downloader
        await async_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM macro_observations"))
            connection.execute(text("DELETE FROM macro_series_loads"))

    async def test_whole_series_then_the_last_periods_again(self, eurostat):
        from macro.eurostat_service import Observation, SeriesAnswer

        service, downloader = eurostat
        asked = []
        answers = [
            SeriesAnswer(
                [
                    Observation(date(2026, 8, 1), Decimal("0.032")),
                    Observation(date(2026, 9, 1), Decimal("0.038"), "e"),
                ],
                datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc),
            ),
            # A month later: the flash estimate of September revised, October new.
            SeriesAnswer(
                [
                    Observation(date(2026, 9, 1), Decimal("0.037")),
                    Observation(date(2026, 10, 1), Decimal("0.036"), "e"),
                ]
            ),
        ]

        async def download(item, geo, start):
            asked.append((item.name, geo, start))
            return answers[len(asked) - 1]

        downloader.side_effect = download

        first = await service.refresh("hicp", "EA")
        assert (first.status, first.geo, first.first_period, first.last_period) == (
            "fetched",
            "EA21",
            date(2026, 8, 1),
            date(2026, 9, 1),
        )
        assert asked == [("hicp", "EA21", None)]  # the whole series

        assert (await service.refresh("hicp", "EA21")).status == "fresh"  # read a moment ago

        second = await service.refresh("hicp", "EA21", force=True)
        assert asked[1] == ("hicp", "EA21", date(2024, 9, 1))  # 24 months before September
        assert (second.received, second.last_period) == (2, date(2026, 10, 1))
        assert [
            (o.period, o.value, o.status) for o in await service.observations("hicp", "EA")
        ] == [
            (date(2026, 8, 1), Decimal("0.03200000"), None),
            (date(2026, 9, 1), Decimal("0.03700000"), None),
            (date(2026, 10, 1), Decimal("0.03600000"), "e"),
        ]
        later = await service.observations(
            "hicp", "EA", start=date(2026, 9, 1), end=date(2026, 9, 1)
        )
        assert [o.period for o in later] == [date(2026, 9, 1)]
        latest = await service.latest("hicp", "EA21")
        assert [(o.period, o.value) for o in latest] == [
            (date(2026, 10, 1), Decimal("0.03600000")),
            (date(2026, 9, 1), Decimal("0.03700000")),
        ]

    async def test_a_quarterly_series_asks_again_its_last_eight_quarters(self, eurostat):
        from macro.eurostat_service import Observation, SeriesAnswer

        service, downloader = eurostat
        downloader.side_effect = AsyncMock(
            return_value=SeriesAnswer([Observation(date(2026, 4, 1), Decimal("0.006"))])
        )
        await service.refresh("gdp_qoq", "FR")
        await service.refresh("gdp_qoq", "FR", force=True)
        assert downloader.side_effect.await_args.args[2] == date(2024, 4, 1)

    async def test_a_failed_refresh_keeps_the_stored_periods(self, eurostat):
        from macro.eurostat_service import EurostatError, Observation, SeriesAnswer

        service, downloader = eurostat
        downloader.side_effect = AsyncMock(
            return_value=SeriesAnswer([Observation(date(2026, 8, 1), Decimal("0.082"))])
        )
        await service.refresh("unemployment", "FR")
        downloader.side_effect = EurostatError("GEO=FR is not allowed\nmore")

        failed = await service.refresh("unemployment", "FR", force=True)

        assert (failed.status, failed.last_period, failed.reason) == (
            "failed",
            date(2026, 8, 1),
            "EurostatError: GEO=FR is not allowed",
        )
        assert [o.value for o in await service.observations("unemployment", "FR")] == [
            Decimal("0.08200000")
        ]

    async def test_a_first_refresh_that_fails_leaves_nothing(self, eurostat):
        service, downloader = eurostat
        downloader.side_effect = RuntimeError()
        failed = await service.refresh("economic_sentiment", "DE")
        assert (failed.status, failed.fetched_at, failed.reason) == ("failed", None, "RuntimeError")
        assert await service.observations("economic_sentiment", "DE") == []

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        _alembic(database_url, "downgrade", "021")
        with engine.connect() as connection:
            for table in ("macro_observations", "macro_series_loads"):
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar()
                    is None
                )
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            for table in ("macro_observations", "macro_series_loads"):
                assert connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                ).scalar()


class TestFactorExposureReadsTheListing:
    """``FactorExposure`` reads the daily closes of one listing, by its session date."""

    async def test_closes_of_the_listing_asked_in_its_currency(self, database_url, engine):
        from factors.exposure import FactorExposure

        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin)
                    VALUES (77, 'FFX', 'Exposure test', 'EUR', true, 'FR0000000077');
                    INSERT INTO asset_listings
                        (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
                         created_at, updated_at)
                    VALUES (770, 77, 'FFX', 'XPAR', 'EUR', 'csv', true, true, now(), now());
                    INSERT INTO prices_eod
                        (time, asset_id, asset_listing_id, close, adj_close, resolution)
                    VALUES
                        ('2026-09-29 00:00+00', 77, 770, 10.0, 9.5, '1D'),
                        ('2026-09-30 00:00+00', 77, 770, 11.0, NULL, '1D'),
                        ('2026-09-30 00:00+00', 77, 770, 99.0, 99.0, '1W');
                """)
            )
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        exposure = FactorExposure(async_sessionmaker(async_engine), library=None, fx=None)
        try:
            _, listing, closes = await exposure._listing("FFX", None, None, None)
            missing = await exposure._listing("NOPE", None, None, None)
        finally:
            await async_engine.dispose()

        assert (listing["ticker"], listing["currency"], listing["isin"]) == (
            "FFX",
            "EUR",
            "FR0000000077",
        )
        # Daily bars only; the dividend-adjusted close, else the close.
        assert closes == {date(2026, 9, 29): 9.5, date(2026, 9, 30): 11.0}
        assert missing == (None, None, {})


class TestEstimatedYearsOnPostgres:
    """Revision 033, and what the estimated fiscal years of ``/ratios`` read."""

    @staticmethod
    def _columns(engine) -> list[tuple]:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT column_name::text, is_nullable::text, column_default
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'earnings_trend'
                      AND column_name IN ('eps_currency', 'revenue_currency')
                    ORDER BY column_name
                """)
            ).all()
        return [tuple(row) for row in rows]

    async def test_the_estimates_the_last_close_and_the_last_split(self, database_url, engine):
        from valuation.estimates_reader import StoredEstimates
        from valuation.fiscal_year_prices import FiscalYearPrices

        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin)
                    VALUES (9378, 'ESTX', 'Estimates test', 'GBP', true, 'GB0000009378');
                    INSERT INTO asset_listings
                        (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
                         created_at, updated_at)
                    VALUES (93780, 9378, 'ESTX', 'XLON', 'GBX', 'csv', true, true, now(), now());
                    INSERT INTO prices_eod
                        (time, asset_id, asset_listing_id, close, resolution, split_ratio)
                    VALUES
                        ('2026-05-04 00:00+00', 9378, 93780, 900.0, '1D', 4),
                        ('2026-09-29 00:00+00', 9378, 93780, 1000.0, '1D', 0),
                        ('2026-09-30 00:00+00', 9378, 93780, 1100.0, '1D', NULL),
                        ('2026-10-01 00:00+00', 9378, 93780, NULL, '1D', NULL),
                        ('2026-10-02 00:00+00', 9378, 93780, 9900.0, '1W', NULL);
                    INSERT INTO earnings_trend (asset_id, period, period_end, eps_avg)
                    VALUES (9378, '0y', DATE '2026-12-31', 2.5), (9378, '0q', DATE '2026-12-31', 1);
                """)
            )
        _alembic(database_url, "downgrade", "032")
        assert self._columns(engine) == []
        _alembic(database_url, "upgrade", "head")
        assert self._columns(engine) == [
            ("eps_currency", "YES", None),
            ("revenue_currency", "YES", None),
        ]

        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        factory = async_sessionmaker(async_engine)
        prices = FiscalYearPrices(factory, None)
        try:
            [before] = await StoredEstimates(factory).read(9378)
            with engine.begin() as connection:
                connection.execute(
                    text("UPDATE earnings_trend SET eps_currency = 'USD' WHERE asset_id = 9378")
                )
            [estimate] = await StoredEstimates(factory).read(9378)
            listing = await prices.listing("ESTX", None, None, None)
            close = await prices.last_close(listing)
            split = await prices.last_split(93780, date(2025, 12, 31))
            none_since = await prices.last_split(93780, date(2026, 5, 4))
        finally:
            await async_engine.dispose()

        assert before.eps_currency is None  # unknown, never the currency of the listing
        assert (estimate.period, estimate.period_end, estimate.eps, estimate.eps_currency) == (
            "0y",
            date(2026, 12, 31),
            Decimal("2.5"),
            "USD",
        )
        # The last daily bar with a close, in pounds.
        assert (close.price, close.day, close.currency) == (Decimal(11), date(2026, 9, 30), "GBP")
        assert (split, none_since) == (date(2026, 5, 4), None)


class TestSecCikOnPostgres:
    """``financials.sec_cik``: the CIK kept in the ``SEC`` mapping of the instrument."""

    async def test_found_then_reused_and_shared_by_every_listing(self, database_url, engine):
        import json

        from financials.sec_cik import NOT_FOUND, SecCikResolver, SqlCikStore

        table = json.loads(
            (
                PROJECT_ROOT / "tests" / "fixtures" / "sec" / "company_tickers_exchange.json"
            ).read_text()
        )
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (88, 'SAP', 'SAP SE', 'EUR', true, 'DE0007164600', 'EQUITY'),
                           (89, 'AIR', 'Airbus SE', 'EUR', true, 'NL0000235190', 'EQUITY');
                    INSERT INTO asset_listings
                        (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
                         created_at, updated_at)
                    VALUES (880, 88, 'SAP', 'XETR', 'EUR', 'csv', true, true, now(), now()),
                           (881, 88, 'SAP', 'NYSE', 'USD', 'csv', false, true, now(), now()),
                           (890, 89, 'AIR', 'XPAR', 'EUR', 'csv', true, true, now(), now());
                """)
            )
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        source = AsyncMock(return_value=table)
        resolver = SecCikResolver(SqlCikStore(async_sessionmaker(async_engine)), source)
        try:
            sap = await resolver.resolve(88)
            again = await resolver.resolve(88)
            airbus = await resolver.resolve(89)
            # A CIK no longer confirmed is switched off.
            source.return_value = {"fields": table["fields"], "data": []}
            lost = await resolver.resolve(88, refresh=True)
        finally:
            await async_engine.dispose()

        assert sap.cik == again.cik == "0001000184"
        assert airbus.cik is None and source.await_count == 2  # Airbus: the SEC is not asked
        assert lost.cik is None and lost.origin == NOT_FOUND
        with engine.begin() as connection:
            rows = connection.execute(
                text("""
                    SELECT asset_id, asset_listing_id, provider_ticker, source, is_active,
                           last_verified_at IS NULL, failure_count
                    FROM asset_mappings WHERE provider_name = 'SEC' ORDER BY asset_id
                """)
            ).all()
            connection.execute(text("DELETE FROM asset_mappings WHERE asset_id IN (88, 89)"))
            connection.execute(text("DELETE FROM asset_listings WHERE asset_id IN (88, 89)"))
            connection.execute(text("DELETE FROM assets WHERE id IN (88, 89)"))
        # One row for the instrument (no listing), kept with the last CIK, switched off.
        assert [tuple(row) for row in rows] == [(88, None, "0001000184", NOT_FOUND, False, True, 1)]


class TestEsefLeiOnPostgres:
    """``financials.esef_lei``: the LEI kept in the ``LEI`` mapping of the instrument."""

    async def test_found_then_reused_then_switched_off(self, database_url, engine):
        import json

        from financials.esef_lei import FOUND_BY_ISIN, NOT_FOUND, LeiResolver, SqlLeiStore
        from financials.providers.esef import parse_lei_records

        airbus = parse_lei_records(
            json.loads(
                (PROJECT_ROOT / "tests" / "fixtures" / "esef" / "airbus_gleif.json").read_text()
            )
        )
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (91, 'AIR', 'Airbus SE', 'EUR', true, 'NL0000235190', 'EQUITY'),
                           (92, 'CW8', 'Amundi MSCI World', 'EUR', true, 'LU1681043599', 'ETF');
                """)
            )
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        source = AsyncMock(return_value=airbus)
        resolver = LeiResolver(SqlLeiStore(async_sessionmaker(async_engine)), source)
        try:
            found = await resolver.resolve(91)
            again = await resolver.resolve(91)
            fund = await resolver.resolve(92)
            with engine.begin() as connection:
                stored = connection.execute(
                    text("""
                        SELECT provider_ticker, provider_url, source, is_active,
                               last_verified_at IS NOT NULL
                        FROM asset_mappings WHERE provider_name = 'LEI' AND asset_id = 91
                    """)
                ).one()
            # A LEI no longer confirmed by GLEIF is switched off.
            source.return_value = []
            lost = await resolver.resolve(91, refresh=True)
            missing = await resolver.resolve(999)
        finally:
            await async_engine.dispose()

        assert found.lei == again.lei == "MINO79WLOO247M1IL051"
        assert found.origin == FOUND_BY_ISIN
        assert (
            source.await_count == 2
        )  # the second reading is the stored LEI; the fund is not asked
        assert fund.lei is None and missing.lei is None
        assert tuple(stored) == (
            "MINO79WLOO247M1IL051",
            "https://search.gleif.org/#/record/MINO79WLOO247M1IL051",
            FOUND_BY_ISIN,
            True,
            True,
        )
        assert lost.lei is None and lost.origin == NOT_FOUND
        with engine.begin() as connection:
            rows = connection.execute(
                text("""
                    SELECT asset_id, asset_listing_id, provider_ticker, source, is_active,
                           last_verified_at IS NULL, failure_count
                    FROM asset_mappings WHERE provider_name = 'LEI' ORDER BY asset_id
                """)
            ).all()
            connection.execute(text("DELETE FROM asset_mappings WHERE asset_id IN (91, 92)"))
            connection.execute(text("DELETE FROM assets WHERE id IN (91, 92)"))
        # One row for the instrument (no listing), kept with the last LEI, switched off.
        assert [tuple(row) for row in rows] == [
            (91, None, "MINO79WLOO247M1IL051", NOT_FOUND, False, True, 1)
        ]


class TestXbrlFactsOnPostgres:
    """Revision 023: the facts of the XBRL filings of the SEC."""

    UPSERT = text("""
        INSERT INTO xbrl_facts
            (cik, taxonomy, concept, unit, period_end, duration_days, period_start, value,
             accession, form, fiscal_year, fiscal_period, filed, frame)
        VALUES ('0001000184', 'ifrs-full', 'Assets', 'EUR', DATE '2024-12-31', 0, NULL,
                :value, :accession, '20-F', :fy, 'FY', :filed, NULL)
        ON CONFLICT (cik, taxonomy, concept, unit, period_end, duration_days)
        DO UPDATE SET value = EXCLUDED.value, accession = EXCLUDED.accession,
                      fiscal_year = EXCLUDED.fiscal_year, filed = EXCLUDED.filed
        WHERE EXCLUDED.filed >= xbrl_facts.filed
    """)

    def test_a_restatement_replaces_the_first_figure_and_an_older_filing_does_not(self, engine):
        first = {
            "value": 74122000000,
            "accession": "0001104659-25-017815",
            "fy": 2024,
            "filed": date(2025, 2, 27),
        }
        restated = {
            "value": 74237000000,
            "accession": "0001104659-26-020058",
            "fy": 2025,
            "filed": date(2026, 2, 26),
        }
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM xbrl_facts"))
            connection.execute(self.UPSERT, first)
            connection.execute(self.UPSERT, restated)
            connection.execute(self.UPSERT, first)  # read again from the older filing
            rows = connection.execute(text("SELECT value, accession, filed FROM xbrl_facts")).all()
            connection.execute(text("DELETE FROM xbrl_facts"))
        assert [(int(value), accession, filed) for value, accession, filed in rows] == [
            (74237000000, "0001104659-26-020058", date(2026, 2, 26))
        ]

    def test_a_year_and_a_quarter_ending_the_same_day_are_two_facts(self, engine):
        insert = text("""
            INSERT INTO xbrl_facts (cik, taxonomy, concept, unit, period_end, duration_days,
                                    period_start, value, accession, form, filed)
            VALUES ('0000320193', 'us-gaap', 'Revenues', 'USD', DATE '2025-09-27', :days,
                    :start, :value, '0000320193-25-000079', '10-K', DATE '2025-10-31')
        """)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM xbrl_facts"))
            connection.execute(
                insert, {"days": 363, "start": date(2024, 9, 29), "value": 416161000000}
            )
            connection.execute(
                insert, {"days": 90, "start": date(2025, 6, 29), "value": 100000000000}
            )
            count = connection.execute(text("SELECT count(*) FROM xbrl_facts")).scalar()
            connection.execute(text("DELETE FROM xbrl_facts"))
        assert count == 2

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        _alembic(database_url, "downgrade", "022")
        with engine.connect() as connection:
            for table in ("xbrl_facts", "sec_company_loads"):
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar()
                    is None
                )
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            for table in ("xbrl_facts", "sec_company_loads"):
                assert connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                ).scalar()


class TestSecStatementsOnPostgres:
    """``financials.sec_statements``: facts of the SEC stored, then read as fiscal years."""

    @pytest.fixture
    async def statements(self, database_url, engine):
        from financials.sec_cik import CikResolution
        from financials.sec_statements import SecStatements

        with engine.begin() as connection:
            connection.execute(text("DELETE FROM xbrl_facts"))
            connection.execute(text("DELETE FROM sec_company_loads"))
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        provider, resolver = MagicMock(), MagicMock()
        resolver.resolve = AsyncMock(
            return_value=CikResolution("0001000184", origin="ticker_check", company_name="SAP SE")
        )
        provider.company_facts = AsyncMock()
        yield (
            SecStatements(async_sessionmaker(async_engine), provider, resolver),
            provider,
            resolver,
        )
        await async_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM xbrl_facts"))
            connection.execute(text("DELETE FROM sec_company_loads"))

    async def test_read_stored_then_reused_and_read_as_fiscal_years(self, statements):
        import json

        service, provider, _ = statements
        answer = json.loads(
            (PROJECT_ROOT / "tests" / "fixtures" / "sec" / "companyfacts_sap.json").read_text()
        )
        provider.company_facts.return_value = answer

        first = await service.refresh(1)
        assert (first.status, first.cik, first.entity_name, first.last_filed) == (
            "fetched",
            "0001000184",
            "SAP SE",
            date(2026, 2, 26),
        )
        # 47 concepts, two fiscal years, latest filing each; the short-term borrowings are
        # tagged at 2024-09-30 only.
        assert first.facts == 93
        assert (await service.refresh(1)).status == "fresh"
        provider.company_facts.assert_awaited_once_with("0001000184")

        load, years = await service.annual(1, refresh=False)
        assert load.status == "fresh"
        assert [year.period_end for year in years] == [date(2025, 12, 31), date(2024, 12, 31)]
        assert years[0].currency == "EUR"
        assert years[0].value("revenue") == Decimal("36800000000")
        assert years[1].value("total_assets") == Decimal("74237000000")  # restated
        # The parts the ratios derive a figure from are stored and read back too.
        assert (years[0].value("borrowings"), years[0].value("lease_liabilities")) == (
            Decimal("6150000000"),
            Decimal("1684000000"),
        )

    async def test_an_older_filing_read_later_does_not_replace_a_restatement(self, statements):
        service, provider, _ = statements
        restated = {
            "start": None,
            "end": "2024-12-31",
            "accn": "0001104659-26-020058",
            "form": "20-F",
            "filed": "2026-02-26",
            "fy": 2025,
            "fp": "FY",
        }
        first = {**restated, "accn": "0001104659-25-017815", "filed": "2025-02-27", "fy": 2024}

        def facts(*entries):
            return {
                "entityName": "SAP SE",
                "facts": {
                    "ifrs-full": {
                        "Assets": {
                            "units": {
                                "EUR": [
                                    {
                                        key: value
                                        for key, value in entry.items()
                                        if value is not None
                                    }
                                    for entry in entries
                                ]
                            }
                        }
                    }
                },
            }

        provider.company_facts.return_value = facts({**restated, "val": 74237000000})
        await service.refresh(1, force=True)
        provider.company_facts.return_value = facts({**first, "val": 74122000000})
        await service.refresh(1, force=True)

        (row,) = await service.stored_rows("0001000184")
        assert (row.value, row.accession) == (Decimal("74237000000.000000"), "0001104659-26-020058")

    async def test_a_failed_reading_keeps_what_was_stored(self, statements):
        service, provider, _ = statements
        provider.company_facts.return_value = {"entityName": "SAP SE", "facts": {}}
        await service.refresh(1, force=True)
        provider.company_facts.return_value = None

        failed = await service.refresh(1, force=True)

        assert (failed.status, failed.entity_name, failed.reason) == (
            "failed",
            "SAP SE",
            "XbrlError: no answer from the SEC",
        )

    async def test_without_cik_the_sec_is_not_asked(self, statements):
        from financials.sec_cik import CikResolution

        service, provider, resolver = statements
        resolver.resolve.return_value = CikResolution(None, "No US listing in the catalogue")

        load, years = await service.annual(1)

        assert (load.status, load.reason, years) == ("no_cik", "No US listing in the catalogue", [])
        provider.company_facts.assert_not_awaited()


class TestSecCheckOnPostgres:
    """``financials.sec_check``: the Yahoo statements read by fiscal year from the database."""

    async def test_the_three_rows_of_a_year_are_read_together(self, database_url, engine):
        import json
        from types import SimpleNamespace

        from financials.sec_check import MATCH, SecCheck
        from financials.xbrl_mapping import annual_statements, facts_to_rows

        answer = json.loads(
            (PROJECT_ROOT / "tests" / "fixtures" / "sec" / "companyfacts_aapl.json").read_text()
        )
        sec_years = annual_statements(facts_to_rows("0000320193", answer))
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (91, 'AAPL', 'Apple Inc.', 'USD', true, 'US0000000091', 'EQUITY');
                    INSERT INTO financial_statements
                        (asset_id, statement_type, period_type, period_end, currency,
                         revenue, net_income, total_assets, operating_cashflow, capex)
                    VALUES
                        (91, 'income', 'annual', DATE '2025-09-30', 'USD',
                         416161000000, 112010000000, NULL, NULL, NULL),
                        (91, 'balance', 'annual', DATE '2025-09-30', 'USD',
                         NULL, NULL, 359241000000, NULL, NULL),
                        (91, 'cashflow', 'annual', DATE '2025-09-30', 'USD',
                         NULL, NULL, NULL, 111482000000, -12715000000),
                        (91, 'income', 'quarterly', DATE '2025-09-30', 'USD',
                         1, NULL, NULL, NULL, NULL);
                """)
            )
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        statements = MagicMock()
        statements.annual = AsyncMock(return_value=(SimpleNamespace(status="fresh"), sec_years))
        try:
            result = await SecCheck(async_sessionmaker(async_engine), statements).check(91)
        finally:
            await async_engine.dispose()
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM financial_statements WHERE asset_id = 91"))
                connection.execute(text("DELETE FROM assets WHERE id = 91"))

        latest = result.years[0]
        figures = {figure.column: figure.status for figure in latest.figures}
        assert latest.yahoo_period_end == date(2025, 9, 30)
        # One row per statement, read together; the quarterly row is not an annual figure.
        for column in ("revenue", "net_income", "total_assets", "operating_cashflow", "capex"):
            assert figures[column] == MATCH, column


class TestYieldCurvesOnPostgres:
    """Revision 024: the daily yield curves of the US Treasury."""

    UPSERT = text("""
        INSERT INTO yield_curve_points
            (source, curve, rate_date, tenor, tenor_months, value, fetched_at)
        VALUES ('treasury', :curve, :day, :tenor, :months, :value, now())
        ON CONFLICT (source, curve, rate_date, tenor)
        DO UPDATE SET value = EXCLUDED.value, fetched_at = EXCLUDED.fetched_at
    """)

    def test_a_file_read_again_replaces_the_rate_of_its_day(self, engine):
        day = date(2026, 10, 16)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM yield_curve_points"))
            for value in (Decimal("0.0510"), Decimal("0.0509")):
                connection.execute(
                    self.UPSERT,
                    {"curve": "nominal", "day": day, "tenor": "10Y", "months": 120, "value": value},
                )
            rows = connection.execute(
                text("SELECT tenor, tenor_months, value FROM yield_curve_points")
            ).all()
            connection.execute(text("DELETE FROM yield_curve_points"))
        assert [tuple(row) for row in rows] == [("10Y", Decimal("120.00"), Decimal("0.050900"))]

    def test_both_curves_and_every_maturity_of_a_day_side_by_side(self, engine):
        day = date(2021, 1, 4)
        points = [
            ("nominal", "6W", Decimal("1.5"), Decimal("0.0009")),
            ("nominal", "10Y", 120, Decimal("0.0093")),
            ("real", "10Y", 120, Decimal("-0.0108")),
        ]
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM yield_curve_points"))
            for curve, tenor, months, value in points:
                connection.execute(
                    self.UPSERT,
                    {"curve": curve, "day": day, "tenor": tenor, "months": months, "value": value},
                )
            rows = connection.execute(
                text("""
                    SELECT curve, tenor, value FROM yield_curve_points
                    WHERE rate_date = :day ORDER BY curve, tenor_months
                """),
                {"day": day},
            ).all()
            connection.execute(text("DELETE FROM yield_curve_points"))
        assert [tuple(row) for row in rows] == [
            ("nominal", "6W", Decimal("0.000900")),
            ("nominal", "10Y", Decimal("0.009300")),
            ("real", "10Y", Decimal("-0.010800")),
        ]

    def test_the_history_of_one_maturity_reads_the_tenor_index(self, engine):
        with engine.connect() as connection:
            columns = (
                connection.execute(
                    text("""
                    SELECT a.attname FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    WHERE c.relname = 'ix_yield_curve_points_tenor'
                    ORDER BY array_position(i.indkey::int[], a.attnum::int)
                """)
                )
                .scalars()
                .all()
            )
        assert columns == ["source", "curve", "tenor", "rate_date"]

    def test_the_reading_of_a_year(self, engine):
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM yield_curve_loads"))
            connection.execute(
                text("""
                    INSERT INTO yield_curve_loads (source, curve, year, fetched_at)
                    VALUES ('treasury', 'nominal', 1989, now())
                """)
            )
            row = connection.execute(
                text("SELECT days, first_day, last_day FROM yield_curve_loads")
            ).one()
            connection.execute(text("DELETE FROM yield_curve_loads"))
        assert tuple(row) == (0, None, None)  # a year without data is read, and holds no day

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        _alembic(database_url, "downgrade", "023")
        with engine.connect() as connection:
            for table in ("yield_curve_points", "yield_curve_loads"):
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar()
                    is None
                )
            assert connection.execute(text("SELECT to_regclass('xbrl_facts')")).scalar()
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            for table in ("yield_curve_points", "yield_curve_loads"):
                assert connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                ).scalar()


class TestTreasuryCurvesOnPostgres:
    """The service of the yield curves on the tables of revision 024."""

    NOW = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)
    FIXTURES = Path(__file__).parent / "fixtures" / "treasury"

    @classmethod
    def file(cls, name: str, curve: str, year: int):
        from financials.providers.treasury import parse_curve_csv

        return parse_curve_csv((cls.FIXTURES / name).read_bytes().decode(), curve, year)

    @pytest.fixture
    async def treasury(self, database_url, engine):
        from financials.providers.treasury import CurveFile
        from macro.treasury_curves import TreasuryCurves

        def clean():
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM yield_curve_points"))
                connection.execute(text("DELETE FROM yield_curve_loads"))

        clean()
        files = {
            ("nominal", 2025): self.file("nominal_2025.csv", "nominal", 2025),
            ("nominal", 2026): self.file("nominal_2026.csv", "nominal", 2026),
            ("real", 2026): self.file("real_2026.csv", "real", 2026),
        }

        async def read_year(curve, year):
            return files.get((curve, year), CurveFile(curve, year, (), ()))

        reader = AsyncMock(side_effect=read_year)
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        service = TreasuryCurves(async_sessionmaker(async_engine), reader, now=lambda: self.NOW)
        yield service, reader, files
        await async_engine.dispose()
        clean()

    @staticmethod
    def years_asked(reader) -> list:
        return [call.args for call in reader.await_args_list]

    async def test_a_request_reads_the_years_it_needs(self, treasury, engine):
        service, reader, _ = treasury

        load = await service.refresh("nominal", 2025)

        assert (load.status, load.years_read, load.years_failed) == ("fetched", [2025, 2026], [])
        assert (load.first_day, load.last_day) == (date(2025, 1, 2), date(2026, 10, 16))
        assert load.fetched_at == self.NOW
        with engine.connect() as connection:
            points = connection.execute(text("SELECT count(*) FROM yield_curve_points")).scalar()
            loads = connection.execute(
                text("SELECT year, days, first_day, last_day FROM yield_curve_loads ORDER BY year")
            ).all()
        assert points == 4 * 14 - 2 + 4 * 14  # the 6-week bill starts on 2025-02-18
        assert [tuple(row) for row in loads] == [
            (2025, 4, date(2025, 1, 2), date(2025, 12, 31)),
            (2026, 4, date(2026, 1, 2), date(2026, 10, 16)),
        ]

    async def test_the_curve_of_a_day_shortest_maturity_first(self, treasury):
        service, _, _ = treasury
        await service.refresh("nominal", 2025)

        latest = await service.curve_on("nominal")
        sunday = await service.curve_on("nominal", date(2026, 10, 18))
        new_year = await service.curve_on("nominal", date(2026, 1, 1))

        assert latest.day == sunday.day == date(2026, 10, 16)
        assert list(latest.points)[:3] == ["1M", "6W", "2M"] and list(latest.points)[-1] == "30Y"
        assert latest.points["10Y"] == Decimal("0.0509")
        assert new_year.day == date(2025, 12, 31)  # the business day before
        assert await service.curve_on("nominal", date(1989, 12, 31)) is None
        assert await service.curve_on("real") is None  # never read

    async def test_the_history_of_some_maturities(self, treasury):
        service, _, _ = treasury
        await service.refresh("nominal", 2025)

        history = await service.history(
            "nominal", ["10Y", "6W"], start=date(2025, 1, 1), end=date(2025, 12, 31)
        )

        assert history["10Y"] == [
            (date(2025, 1, 2), Decimal("0.0457")),
            (date(2025, 2, 14), Decimal("0.0447")),
            (date(2025, 2, 18), Decimal("0.0455")),
            (date(2025, 12, 31), Decimal("0.0418")),
        ]
        assert [day for day, _ in history["6W"]] == [date(2025, 2, 18), date(2025, 12, 31)]

    async def test_what_is_read_again(self, treasury):
        service, reader, _ = treasury
        await service.refresh("nominal", 2025)

        again = await service.refresh("nominal", 2025)
        assert (again.status, again.years_read) == ("fresh", [])

        service.now = lambda: self.NOW + timedelta(hours=12)
        later = await service.refresh("nominal", 2025)
        assert later.years_read == [2026]  # 2025, read after its end, is complete

        await service.refresh("nominal", 2025, force=True)
        assert self.years_asked(reader) == [
            ("nominal", 2025),
            ("nominal", 2026),
            ("nominal", 2026),
            ("nominal", 2025),
            ("nominal", 2026),
        ]

    async def test_a_file_read_again_replaces_its_year(self, treasury):
        from financials.providers.treasury import CurveDay, CurveFile

        service, _, files = treasury
        await service.refresh("nominal", 2026)
        first = files[("nominal", 2026)]
        latest = first.days[-1]
        files[("nominal", 2026)] = CurveFile(
            "nominal",
            2026,
            first.tenors,
            (first.days[0], CurveDay(latest.day, {**latest.points, "10Y": Decimal("0.0510")})),
        )

        await service.refresh("nominal", 2026, force=True)

        history = await service.history("nominal", ["10Y"])
        assert history["10Y"] == [
            (date(2026, 1, 2), Decimal("0.0419")),
            (date(2026, 10, 16), Decimal("0.0510")),
        ]

    async def test_an_empty_file_keeps_the_days_stored(self, treasury):
        from financials.providers.treasury import CurveFile

        service, _, files = treasury
        await service.refresh("nominal", 2026)
        files[("nominal", 2026)] = CurveFile("nominal", 2026, (), ())
        service.now = lambda: self.NOW + timedelta(days=1)

        load = await service.refresh("nominal", 2026)

        assert (load.status, load.years_failed) == ("failed", [2026])
        assert load.reason == "the Treasury gave no day for 2026; the 56 rates stored are kept"
        assert load.fetched_at == self.NOW  # the last reading that stored something
        assert (await service.curve_on("nominal")).day == date(2026, 10, 16)

    async def test_the_treasury_down(self, treasury, engine):
        service, reader, _ = treasury
        await service.refresh("nominal", 2026)
        reader.side_effect = None
        reader.return_value = None
        service.now = lambda: self.NOW + timedelta(days=1)

        load = await service.refresh("nominal", 2024)

        assert (load.status, load.years_read) == ("failed", [])
        assert load.years_failed == [2024, 2025, 2026]
        assert load.reason == "the Treasury did not answer"
        assert load.last_day == date(2026, 10, 16)
        # Once the Treasury does not answer, the next years are not asked.
        assert self.years_asked(reader)[-1] == ("nominal", 2024)
        with engine.connect() as connection:
            years = connection.execute(text("SELECT year FROM yield_curve_loads")).scalars().all()
        assert years == [2026]  # a year never read stays unread

    async def test_a_file_that_cannot_be_read_fails_alone(self, treasury):
        from financials.providers.treasury import TreasuryError

        service, reader, files = treasury
        good = reader.side_effect

        async def read_year(curve, year):
            if year == 2025:
                raise TreasuryError("unknown maturity column '15 Yr'")
            return await good(curve, year)

        reader.side_effect = read_year
        load = await service.refresh("nominal", 2025)

        assert (load.status, load.years_read, load.years_failed) == ("failed", [2026], [2025])
        assert load.reason == "TreasuryError: unknown maturity column '15 Yr'"

    async def test_a_year_without_data_is_read_and_holds_no_day(self, treasury, engine):
        service, _, _ = treasury

        load = await service.refresh("real", 2024, 2025)

        assert (load.status, load.years_read, load.first_day) == ("fetched", [2024, 2025], None)
        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT year, days, first_day FROM yield_curve_loads ORDER BY year")
            ).all()
        assert [tuple(row) for row in rows] == [(2024, 0, None), (2025, 0, None)]


class TestTreasuryScriptOnPostgres:
    """``scripts/load_treasury_curve.py`` from the files of the Treasury to the tables."""

    async def test_the_years_of_both_curves_read_then_up_to_date(
        self, database_url, engine, fake_network, monkeypatch, capsys
    ):
        import httpx

        from scripts import load_treasury_curve

        fixtures = Path(__file__).parent / "fixtures" / "treasury"
        for curve, year, name in [
            ("daily_treasury_yield_curve", 2025, "nominal_2025.csv"),
            ("daily_treasury_yield_curve", 2026, "nominal_2026.csv"),
            ("daily_treasury_real_yield_curve", 2025, "empty_1989.csv"),
            ("daily_treasury_real_yield_curve", 2026, "real_2026.csv"),
        ]:
            fake_network.get(
                f"csv/{year}/all?type={curve}&",
                httpx.Response(200, text=(fixtures / name).read_bytes().decode()),
            )
        monkeypatch.delenv("ASYNC_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", database_url)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM yield_curve_points"))
            connection.execute(text("DELETE FROM yield_curve_loads"))
        argv = ["--start-year", "2025", "--end-year", "2026"]

        try:
            first = await load_treasury_curve.main(argv)
            first_output = capsys.readouterr().out
            second = await load_treasury_curve.main(argv)
            second_output = capsys.readouterr().out
            with engine.connect() as connection:
                counts = dict(
                    connection.execute(
                        text("SELECT curve, count(*) FROM yield_curve_points GROUP BY curve")
                    ).all()
                )
        finally:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM yield_curve_points"))
                connection.execute(text("DELETE FROM yield_curve_loads"))

        assert (first, second) == (0, 0)
        assert first_output.splitlines() == [
            "nominal  fetched  2025-01-02 → 2026-10-16  (2 years read: 2025, 2026)",
            "real     fetched  2026-01-02 → 2026-10-16  (2 years read: 2025, 2026)",
        ]
        assert counts == {"nominal": 4 * 14 - 2 + 4 * 14, "real": 4 * 5}
        # 2025 was read after its end: only 2026 could be read again, and it is up to date.
        assert fake_network.calls("daily-treasury-rates.csv") == 4
        assert "fresh" in second_output.splitlines()[0]


class TestShortRatesOnPostgres:
    """The 3-month and 10-year rates of the OECD in ``macro_observations`` and
    ``macro_series_loads``."""

    FIXTURE = Path(__file__).parent / "fixtures" / "oecd" / "ir3tib_monthly.csv"
    NOW = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)

    @classmethod
    def answer(cls):
        from financials.providers.oecd import parse_short_rates_csv

        return parse_short_rates_csv(cls.FIXTURE.read_bytes().decode())

    @staticmethod
    def clean(engine):
        with engine.begin() as connection:
            for table in ("macro_observations", "macro_series_loads"):
                connection.execute(
                    text(f"DELETE FROM {table} WHERE source IN ('oecd', 'boe', 'fred')")
                )

    @pytest.fixture
    async def rates(self, database_url, engine):
        from macro.short_rates import ShortRates

        self.clean(engine)
        clock = {"now": self.NOW}
        reader = AsyncMock(return_value=self.answer())
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        service = ShortRates(async_sessionmaker(async_engine), reader, now=lambda: clock["now"])
        yield service, reader, clock
        await async_engine.dispose()
        self.clean(engine)

    async def test_the_first_reading_takes_the_whole_history(self, rates, engine):
        service, reader, _ = rates

        load = await service.refresh()

        reader.assert_awaited_once_with(date(1990, 1, 1))
        assert (load.status, load.received, load.fetched_at) == ("fetched", 30, self.NOW)
        assert load.areas == ["CHE", "DNK", "EA20", "GBR", "JPN", "NOR", "POL", "SWE"]
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT frequency, value, unit, status FROM macro_observations "
                    "WHERE source = 'oecd' AND indicator = 'rate_3m' AND geo = 'EA20' "
                    "AND period = DATE '2026-10-01'"
                )
            ).one()
        assert (row.frequency, str(row.value), row.unit, row.status) == (
            "monthly",
            "0.02634682",
            "ratio",
            "A",
        )

    async def test_what_each_area_holds(self, rates):
        service, _, _ = rates
        await service.refresh()

        areas = {area.area: area for area in await service.stored_areas()}

        assert (areas["GBR"].first_period, areas["GBR"].last_period) == (
            date(2025, 12, 1),
            date(2026, 2, 1),
        )
        assert areas["JPN"].last_period == date(2026, 9, 1)
        assert areas["CHE"].fetched_at == self.NOW
        # A negative rate, kept with the 8 decimals of the column.
        assert await service.series("CHE", start=date(2026, 7, 1), end=date(2026, 8, 1)) == [
            (date(2026, 7, 1), Decimal("-0.00044891")),
            (date(2026, 8, 1), Decimal("-0.00044524")),
        ]
        assert await service.series("XYZ") == []

    async def test_up_to_date_then_the_last_months_again(self, rates, engine):
        from financials.providers.oecd import ShortRate

        service, reader, clock = rates
        await service.refresh()
        clock["now"] = self.NOW + timedelta(hours=23)
        assert (await service.refresh()).status == "fresh"
        assert reader.await_count == 1

        # A day later: October of the euro area revised, November new; the United
        # Kingdom is no longer published.
        clock["now"] = self.NOW + timedelta(hours=25)
        reader.return_value = [
            ShortRate("EA20", date(2026, 10, 1), Decimal("0.0264"), "A"),
            ShortRate("EA20", date(2026, 11, 1), Decimal("0.0261"), "A"),
        ]
        load = await service.refresh()

        assert reader.await_args.args == (date(2024, 11, 1),)
        assert (load.status, load.areas) == ("fetched", ["EA20"])
        assert (await service.series("EA20", start=date(2026, 10, 1)))[-2:] == [
            (date(2026, 10, 1), Decimal("0.02640000")),
            (date(2026, 11, 1), Decimal("0.02610000")),
        ]
        areas = {area.area: area for area in await service.stored_areas()}
        assert (areas["EA20"].last_period, areas["EA20"].fetched_at) == (
            date(2026, 11, 1),
            self.NOW + timedelta(hours=25),
        )
        # The United Kingdom keeps its months, and the reading that gave them.
        assert (areas["GBR"].last_period, areas["GBR"].fetched_at) == (date(2026, 2, 1), self.NOW)

    async def test_force_and_a_chosen_first_month(self, rates):
        service, reader, _ = rates
        await service.refresh()

        load = await service.refresh(force=True, start=date(2026, 7, 1))

        assert reader.await_args.args == (date(2026, 7, 1),)
        assert load.status == "fetched"

    @pytest.mark.parametrize(
        ("outcome", "reason"),
        [
            (None, "the OECD did not answer (refused, over its limit, or no rate)"),
            ([], "the OECD gave no rate from 2024-11"),
            ("unreadable", "OECDError: line 2: '2026-Q3' is not a month YYYY-MM"),
            (TimeoutError(), "TimeoutError"),
            (RuntimeError("connection reset"), "RuntimeError: connection reset"),
        ],
    )
    async def test_a_failure_keeps_the_rates_stored(self, rates, outcome, reason):
        from financials.providers.oecd import OECDError

        service, reader, clock = rates
        await service.refresh()
        clock["now"] = self.NOW + timedelta(days=2)
        if outcome == "unreadable":
            reader.side_effect = OECDError("line 2: '2026-Q3' is not a month YYYY-MM")
        elif isinstance(outcome, Exception):
            reader.side_effect = outcome
        else:
            reader.return_value = outcome

        load = await service.refresh()

        assert (load.status, load.reason, load.fetched_at) == ("failed", reason, self.NOW)
        assert len(await service.series("EA20")) == 4
        # A failed reading is not a reading, but the OECD is not asked again before
        # OECD_RETRY_MINUTES (15): the requests in between use the stored rates.
        reader.side_effect, reader.return_value = None, self.answer()
        clock["now"] += timedelta(minutes=14)
        assert (await service.refresh()).status == "failed"
        assert reader.await_count == 2
        clock["now"] += timedelta(minutes=1)
        assert (await service.refresh()).status == "fetched"
        assert reader.await_count == 3

    async def test_two_requests_at_once_ask_the_oecd_once(self, rates):
        service, reader, _ = rates

        first, second = await asyncio.gather(service.refresh(), service.refresh())

        assert sorted([first.status, second.status]) == ["fetched", "fresh"]
        assert reader.await_count == 1

    async def test_a_history_longer_than_one_statement(self, rates, engine):
        """asyncpg takes 32,767 parameters a statement, 3,640 rows of 9 columns: the
        whole history (about 45 areas × 430 months) failed on its first INSERT."""
        from financials.providers.oecd import ShortRate
        from macro.short_rates import months_before

        service, reader, _ = rates
        reader.return_value = [
            ShortRate(f"T{area:02d}", months_before(date(2026, 10, 1), month), Decimal("0.02"), "A")
            for area in range(45)
            for month in range(100)
        ]

        load = await service.refresh()

        assert (load.status, load.received, len(load.areas)) == ("fetched", 4500, 45)
        with engine.connect() as connection:
            stored = connection.execute(
                text("SELECT count(*) FROM macro_observations WHERE source = 'oecd'")
            ).scalar_one()
        assert stored == 4500
        areas = {area.area: area for area in await service.stored_areas()}
        assert (areas["T44"].first_period, areas["T44"].last_period) == (
            date(2018, 7, 1),
            date(2026, 10, 1),
        )

    async def test_the_10_year_rates_apart_from_the_3_month_rates(self, rates, engine):
        """Same source, same areas, another indicator: neither series sees the other."""
        from financials.providers.oecd import LONG_RATE, parse_rates_csv
        from macro.short_rates import OECD_LONG_SERIES, ShortRates

        short, _, _ = rates
        long_answer = parse_rates_csv(
            (self.FIXTURE.parent / "irlt_monthly.csv").read_bytes().decode(), LONG_RATE
        )
        long = ShortRates(
            short.session_factory,
            AsyncMock(return_value=long_answer),
            now=lambda: self.NOW,
            series=OECD_LONG_SERIES,
        )

        assert (await short.refresh()).status == "fetched"
        load = await long.refresh()

        assert (load.status, load.received) == ("fetched", 31)
        assert load.areas == ["CHE", "CHN", "DEU", "EA20", "GBR", "JPN", "SWE", "USA"]
        # GBR: the 3-month rate stops in 2026-02, the 10-year rate goes on.
        assert [period for period, _ in await short.series("GBR")] == [
            date(2025, 12, 1),
            date(2026, 1, 1),
            date(2026, 2, 1),
        ]
        assert await long.series("GBR", start=date(2026, 9, 1)) == [
            (date(2026, 9, 1), Decimal("0.05242100")),
            (date(2026, 10, 1), Decimal("0.05339300")),
        ]
        stored = {area.area: area for area in await long.stored_areas()}
        assert (stored["CHN"].first_period, stored["CHN"].last_period) == (
            date(2026, 7, 1),
            date(2026, 9, 1),
        )
        assert "DNK" not in stored and "DEU" not in {a.area for a in await short.stored_areas()}
        # A reading of one series does not make the other fresh.
        assert await long.last_reading() == self.NOW
        with engine.connect() as connection:
            counts = dict(
                connection.execute(
                    text(
                        "SELECT indicator, count(*) FROM macro_observations "
                        "WHERE source = 'oecd' GROUP BY indicator"
                    )
                ).all()
            )
        assert counts == {"rate_3m": 30, "rate_10y": 31}


class TestDiscountRateOfTheOecdOnPostgres:
    """The risk-free rate of a DCF in francs, from the 10-year rates of the OECD stored."""

    NOW = datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc)

    async def test_a_swiss_valuation_takes_the_stored_swiss_rate(self, database_url, engine):
        from financials.providers.oecd import LONG_RATE, parse_rates_csv
        from macro.long_rates import LongRateRepository
        from macro.short_rates import OECD_LONG_SERIES, ShortRates
        from valuation.dcf_service import DCFService

        class OnTheDayOfTheFixture(LongRateRepository):
            """The fixture ends in 2026-10: the day is fixed, not the day of the run."""

            async def latest(self, currency, *, today):
                day = TestDiscountRateOfTheOecdOnPostgres.NOW.date()
                return await super().latest(currency, today=day)

        answer = parse_rates_csv(
            (TestShortRatesOnPostgres.FIXTURE.parent / "irlt_monthly.csv").read_bytes().decode(),
            LONG_RATE,
        )
        reader = AsyncMock(return_value=answer)
        TestShortRatesOnPostgres.clean(engine)
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        long_rates = ShortRates(
            async_sessionmaker(async_engine),
            reader,
            now=lambda: self.NOW,
            series=OECD_LONG_SERIES,
        )
        service = DCFService(MagicMock(), long_rates=OnTheDayOfTheFixture(long_rates))
        try:
            first = await service._risk_free_rate("CHF")
            again = await service._risk_free_rate("CHF")
            pound = await service._risk_free_rate("GBX")
            dollar = await service._risk_free_rate("USD")
        finally:
            await async_engine.dispose()
            TestShortRatesOnPostgres.clean(engine)

        # One reading of the OECD, then the stored rates.
        assert reader.await_count == 1
        assert (first.value, first.source, first.observation_date) == (
            Decimal("0.00510000"),
            "oecd_live",
            date(2026, 10, 1),
        )
        assert (again.source, again.value) == ("oecd_cached", first.value)
        assert (pound.source, pound.value) == ("oecd_cached", Decimal("0.05339300"))
        # No FRED in this service: the dollar takes the US rate of the OECD.
        assert (dollar.source, dollar.value) == ("oecd_cached", Decimal("0.05130000"))


class TestShortRatesScriptOnPostgres:
    """``scripts/load_short_rates.py`` from the answers of the OECD and of the Bank of
    England to the tables."""

    async def test_every_area_read_then_up_to_date(
        self, database_url, engine, fake_network, monkeypatch, capsys
    ):
        import httpx

        from scripts import load_short_rates

        fixtures = Path(__file__).parent / "fixtures"
        answer = (fixtures / "oecd" / "ir3tib_monthly.csv").read_bytes()
        fake_network.get(
            "DSD_STES@DF_FINMARK,4.0/.M.IR3TIB.", httpx.Response(200, text=answer.decode())
        )
        long_answer = (fixtures / "oecd" / "irlt_monthly.csv").read_bytes()
        fake_network.get(
            "DSD_STES@DF_FINMARK,4.0/.M.IRLT.", httpx.Response(200, text=long_answer.decode())
        )
        sonia = (fixtures / "boe" / "sonia_monthly.csv").read_bytes()
        fake_network.get("_iadb-fromshowcolumns.asp", httpx.Response(200, text=sonia.decode()))
        deflator = (fixtures / "fred" / "gnp_deflator_reduced.csv").read_bytes()
        fake_network.get("fredgraph.csv", httpx.Response(200, text=deflator.decode()))
        monkeypatch.delenv("ASYNC_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", database_url)
        TestShortRatesOnPostgres.clean(engine)

        try:
            first = await load_short_rates.main([])
            first_output = capsys.readouterr().out
            with engine.connect() as connection:
                deflator_rows = connection.execute(
                    text(
                        "SELECT period, value, frequency, unit FROM macro_observations "
                        "WHERE source = 'fred' AND indicator = 'gnp_deflator' AND geo = 'USA' "
                        "ORDER BY period"
                    )
                ).all()
            second = await load_short_rates.main([])
            second_output = capsys.readouterr().out
        finally:
            TestShortRatesOnPostgres.clean(engine)

        assert (first, second) == (0, 0)
        lines = first_output.splitlines()
        assert lines[:4] == [
            "OECD, 3-month rates",
            "fetched  30 rates of 8 areas from 1990-01",
            "  CHE    2026-07 → 2026-10",
            "  DNK    2026-07 → 2026-10",
        ]
        assert "  GBR    2025-12 → 2026-02" in lines
        ten_years = lines.index("OECD, 10-year rates")
        assert lines[ten_years : ten_years + 4] == [
            "OECD, 10-year rates",
            "fetched  31 rates of 8 areas from 1990-01",
            "  CHE    2026-07 → 2026-10",
            "  CHN    2026-07 → 2026-09",
        ]
        assert "  GBR    2026-07 → 2026-10" in lines[ten_years:]
        # The SONIA is stored under the same area, apart from the OECD rates (source boe).
        sonia_at = lines.index("Bank of England, SONIA")
        assert lines[sonia_at : sonia_at + 3] == [
            "Bank of England, SONIA",
            "fetched  358 rates of 1 areas from 1990-01",
            "  GBR    1997-01 → 2026-10",
        ]
        # The GNP price-level index of FRED, one row a year (source fred).
        assert lines[-3:] == [
            "FRED, US GNP price-level index",
            "fetched  7 rates of 1 areas from 1929-01",
            "  USA    1929-01 → 2025-01",
        ]
        assert deflator_rows[0][:1] + deflator_rows[0][2:] == (date(1929, 1, 1), "annual", "index")
        assert (deflator_rows[3][0], deflator_rows[3][1]) == (date(1968, 1, 1), Decimal("18.246"))
        assert len(deflator_rows) == 7
        assert "startPeriod=1990-01" in fake_network.urls()[0]
        assert "startPeriod=1990-01" in fake_network.urls()[1]
        assert "Datefrom=01%2FJan%2F1990" in fake_network.urls()[2]
        assert fake_network.calls("IR3TIB") == 1
        assert fake_network.calls("IRLT") == 1
        assert fake_network.calls("_iadb-fromshowcolumns.asp") == 1
        assert fake_network.calls("fredgraph.csv") == 1
        assert "cosd=1929-01-01" in fake_network.urls()[3]
        second_lines = second_output.splitlines()
        assert (second_lines[1], second_lines[-2]) == ("fresh   ", "fresh   ")
        assert second_lines[second_lines.index("OECD, 10-year rates") + 1] == "fresh   "


class TestRiskFreeRatesOnPostgres:
    """The daily risk-free rates read from the Treasury curve, the OECD rates and the
    SONIA of the Bank of England stored."""

    NOW = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)

    @staticmethod
    def clean(engine):
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM yield_curve_points"))
            connection.execute(text("DELETE FROM yield_curve_loads"))
            for table in ("macro_observations", "macro_series_loads"):
                connection.execute(
                    text(f"DELETE FROM {table} WHERE source IN ('oecd', 'boe', 'fred')")
                )

    async def test_dollar_euro_and_pound_rates_of_the_same_days(self, database_url, engine):
        from financials.providers.boe import parse_sonia_csv
        from financials.providers.oecd import parse_short_rates_csv
        from financials.providers.treasury import CurveFile, parse_curve_csv
        from macro.risk_free_rates import SONIA_SOURCE, RiskFreeRateRepository
        from macro.short_rates import SONIA_SERIES, ShortRates
        from macro.treasury_curves import TreasuryCurves

        fixtures = Path(__file__).parent / "fixtures"
        nominal_2026 = parse_curve_csv(
            (fixtures / "treasury" / "nominal_2026.csv").read_bytes().decode(), "nominal", 2026
        )
        oecd = parse_short_rates_csv(
            (fixtures / "oecd" / "ir3tib_monthly.csv").read_bytes().decode()
        )
        sonia = parse_sonia_csv((fixtures / "boe" / "sonia_monthly.csv").read_bytes().decode())

        async def read_year(curve, year):
            if (curve, year) == ("nominal", 2026):
                return nominal_2026
            return CurveFile(curve, year, (), ())

        self.clean(engine)
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        sessions = async_sessionmaker(async_engine)
        treasury = TreasuryCurves(sessions, AsyncMock(side_effect=read_year), now=lambda: self.NOW)
        short_rates = ShortRates(sessions, AsyncMock(return_value=oecd), now=lambda: self.NOW)
        sonia_rates = ShortRates(
            sessions, AsyncMock(return_value=sonia), now=lambda: self.NOW, series=SONIA_SERIES
        )
        repository = RiskFreeRateRepository(treasury, short_rates, sonia_rates)
        last_day = nominal_2026.days[-1].day
        days = [last_day - timedelta(days=2), last_day]
        try:
            dollar = await repository.rates("USD", days)
            euro = await repository.rates("EUR", [date(2026, 10, 30), date(2026, 11, 20)])
            pound = await repository.rates("GBp", [date(2026, 10, 30), date(2026, 11, 20)])
            # The OECD rate of the United Kingdom is stored too, under the same area:
            # the source keeps the two series apart.
            oecd_gbr = await short_rates.series("GBR")
            without_sonia = await RiskFreeRateRepository(treasury, short_rates).rates(
                "GBP", [date(2026, 10, 30)]
            )
        finally:
            await async_engine.dispose()
            self.clean(engine)

        expected = float(nominal_2026.days[-1].points["3M"])
        assert dollar.reason is None
        assert dollar.rates[last_day] == pytest.approx(expected)
        assert set(dollar.rates) == set(days)
        assert euro.rates == {date(2026, 10, 30): 0.02634682, date(2026, 11, 20): 0.02634682}
        assert euro.last_observation == date(2026, 10, 1)
        assert (pound.currency, pound.source, pound.reason) == ("GBP", SONIA_SOURCE, None)
        assert pound.rates == {date(2026, 10, 30): 0.037333, date(2026, 11, 20): 0.037333}
        assert (pound.first_observation, pound.last_observation) == (
            date(2026, 10, 1),
            date(2026, 10, 1),
        )
        assert oecd_gbr[-1] == (date(2026, 2, 1), Decimal("0.03620000"))
        assert (without_sonia.source, without_sonia.rates, without_sonia.reason) == (
            None,
            None,
            "no short-term rate source for GBP",
        )


class TestRiskOnPostgres:
    """``RiskService`` reads the daily closes of a listing and the rates of its currency."""

    @staticmethod
    def clean(engine):
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM prices_eod WHERE asset_listing_id = 780"))
            connection.execute(text("DELETE FROM asset_listings WHERE id = 780"))
            connection.execute(text("DELETE FROM assets WHERE id = 78"))
            connection.execute(text("DELETE FROM macro_observations WHERE source = 'oecd'"))
            connection.execute(text("DELETE FROM macro_series_loads WHERE source = 'oecd'"))

    async def test_the_risk_of_a_euro_listing(self, database_url, engine):
        from macro.risk_free_rates import RiskFreeRateRepository
        from macro.short_rates import ShortRates
        from macro.treasury_curves import TreasuryCurves
        from risk.service import RiskService

        self.clean(engine)
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin)
                    VALUES (78, 'RSK', 'Risk test', 'EUR', true, 'FR0000000078');
                    INSERT INTO asset_listings
                        (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
                         created_at, updated_at)
                    VALUES (780, 78, 'RSK', 'XPAR', 'EUR', 'csv', true, true, now(), now());
                    -- 120 daily closes up to 2026-10-30, the last one without adj_close.
                    INSERT INTO prices_eod
                        (time, asset_id, asset_listing_id, close, adj_close, resolution)
                    SELECT DATE '2026-10-30' - n, 78, 780, 100 + sin(n) * 3,
                           CASE WHEN n = 0 THEN NULL ELSE 100 + sin(n) * 3 END, '1D'
                    FROM generate_series(0, 119) AS n;
                    INSERT INTO prices_eod
                        (time, asset_id, asset_listing_id, close, adj_close, resolution)
                    VALUES ('2026-10-30 00:00+00', 78, 780, 999, 999, '1W');
                    INSERT INTO macro_observations
                        (source, indicator, geo, period, frequency, value, unit, status, fetched_at)
                    SELECT 'oecd', 'rate_3m', 'EA20', make_date(2026, m, 1), 'monthly',
                           0.02, 'ratio', 'A', now()
                    FROM generate_series(6, 10) AS m;
                    INSERT INTO macro_series_loads
                        (source, indicator, geo, fetched_at, first_period, last_period)
                    VALUES ('oecd', 'rate_3m', 'EA20', now(), DATE '2026-06-01', DATE '2026-10-01');
                """)
            )
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        sessions = async_sessionmaker(async_engine)
        # Read less than a day ago: neither the OECD nor the Treasury is asked.
        oecd, treasury_reader = AsyncMock(), AsyncMock()
        rates = RiskFreeRateRepository(
            TreasuryCurves(sessions, treasury_reader), ShortRates(sessions, oecd)
        )
        try:
            result = await RiskService(sessions, rates).measure("RSK", years=1)
            missing = await RiskService(sessions, rates)._listing("NOPE", None, None, None)
        finally:
            await async_engine.dispose()
            self.clean(engine)

        assert result.listing == {
            "ticker": "RSK",
            "isin": "FR0000000078",
            "currency": "EUR",
            "exchange": "XPAR",
        }
        # Daily bars only: the weekly bar of 999 is not a close.
        assert (result.metrics.start, result.metrics.end) == (date(2026, 7, 3), date(2026, 10, 30))
        assert result.metrics.returns == 119
        assert result.metrics.historical_var > -0.2
        assert result.risk_free.source == "OECD, 3-month interbank rate (EA20)"
        assert result.metrics.mean_risk_free_rate == pytest.approx(0.02)
        # The last close has no adj_close: the window is measured on the traded closes.
        assert result.warnings == [
            "1 of 120 daily closes have no adjusted close: every return is measured on the "
            "traded closes, dividends not included"
        ]
        oecd.assert_not_awaited()
        assert missing == (None, {}, None)


class TestCotTablesOnPostgres:
    """Revision 025: the Commitments of Traders reports of the CFTC."""

    WEEK = text("""
        INSERT INTO cot_weeks
            (report, market_code, report_date, market_name, contract_units, open_interest, fetched_at)
        VALUES (:report, :code, :day, :name, :units, :oi, now())
    """)
    POSITION = text("""
        INSERT INTO cot_positions (report, market_code, report_date, category, long, short, spreading)
        VALUES (:report, :code, :day, :category, :long, :short, :spreading)
    """)

    @staticmethod
    def _clean(connection):
        connection.execute(text("DELETE FROM cot_positions"))
        connection.execute(text("DELETE FROM cot_weeks"))
        connection.execute(text("DELETE FROM cot_loads"))

    def _gold(self, connection, day=date(2026, 10, 13), report="legacy"):
        connection.execute(
            self.WEEK,
            {
                "report": report,
                "code": "088691",
                "day": day,
                "name": "GOLD - COMMODITY EXCHANGE INC.",
                "units": "(CONTRACTS OF 100 TROY OUNCES)",
                "oi": 396345,
            },
        )
        for category, long, short, spreading in (
            ("noncommercial", 245300, 37421, 45895),
            ("commercial", 54419, 296950, None),
            ("nonreportable", 50731, 16079, None),
        ):
            connection.execute(
                self.POSITION,
                {
                    "report": report,
                    "code": "088691",
                    "day": day,
                    "category": category,
                    "long": long,
                    "short": short,
                    "spreading": spreading,
                },
            )

    def test_a_line_and_the_positions_of_each_type_of_trader(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            self._gold(connection)
            rows = connection.execute(
                text("""
                    SELECT p.category, p.long - p.short AS net, p.spreading, w.open_interest
                    FROM cot_positions p
                    JOIN cot_weeks w USING (report, market_code, report_date)
                    ORDER BY p.category
                """)
            ).all()
            self._clean(connection)
        assert [tuple(row) for row in rows] == [
            ("commercial", -242531, None, 396345),
            ("noncommercial", 207879, 45895, 396345),
            ("nonreportable", 34652, None, 396345),
        ]

    def test_a_file_read_again_replaces_its_lines_and_their_positions(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            self._gold(connection)
            connection.execute(
                text(
                    "DELETE FROM cot_weeks WHERE report = 'legacy' AND report_date >= '2026-01-01'"
                )
            )
            left = connection.execute(text("SELECT count(*) FROM cot_positions")).scalar()
            self._gold(connection)
            again = connection.execute(text("SELECT count(*) FROM cot_positions")).scalar()
            self._clean(connection)
        assert (left, again) == (0, 3)

    def test_the_same_market_in_two_reports(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            self._gold(connection, report="legacy")
            self._gold(connection, report="disaggregated")
            lines = connection.execute(text("SELECT count(*) FROM cot_weeks")).scalar()
            self._clean(connection)
        assert lines == 2

    def test_a_position_without_its_line_is_refused(self, engine):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                self.POSITION,
                {
                    "report": "legacy",
                    "code": "13874A",
                    "day": date(2026, 10, 13),
                    "category": "noncommercial",
                    "long": 1,
                    "short": 1,
                    "spreading": 0,
                },
            )

    def test_negative_and_large_numbers_of_contracts(self, engine):
        day = date(1987, 6, 30)
        with engine.begin() as connection:
            self._clean(connection)
            connection.execute(
                self.WEEK,
                {
                    "report": "legacy",
                    "code": "043602",
                    "day": day,
                    "name": "6.5-10 YEAR U.S. TREASURY NOTE - CHICAGO BOARD OF TRADE",
                    "units": None,
                    "oi": 3_000_000_000,
                },
            )
            connection.execute(
                self.POSITION,
                {
                    "report": "legacy",
                    "code": "043602",
                    "day": day,
                    "category": "nonreportable",
                    "long": -984,
                    "short": 1758,
                    "spreading": None,
                },
            )
            row = connection.execute(
                text("""
                    SELECT w.open_interest, w.contract_units, p.long
                    FROM cot_weeks w JOIN cot_positions p USING (report, market_code, report_date)
                """)
            ).one()
            self._clean(connection)
        assert tuple(row) == (3_000_000_000, None, -984)

    def test_the_dates_of_a_report_read_the_report_date_index(self, engine):
        with engine.connect() as connection:
            columns = (
                connection.execute(
                    text("""
                    SELECT a.attname FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    WHERE c.relname = 'ix_cot_weeks_report_date'
                    ORDER BY array_position(i.indkey::int[], a.attnum::int)
                """)
                )
                .scalars()
                .all()
            )
        assert columns == ["report", "report_date"]

    def test_the_reading_of_a_year(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            connection.execute(
                text("""
                    INSERT INTO cot_loads (report, year, file, fetched_at)
                    VALUES ('legacy', 2027, 'deacot2027.zip', now())
                """)
            )
            row = connection.execute(
                text("SELECT file, weeks, first_day, last_day FROM cot_loads")
            ).one()
            self._clean(connection)
        assert tuple(row) == ("deacot2027.zip", 0, None, None)

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        tables = ("cot_weeks", "cot_positions", "cot_loads")
        _alembic(database_url, "downgrade", "024")
        with engine.connect() as connection:
            for table in tables:
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar()
                    is None
                )
            assert connection.execute(text("SELECT to_regclass('yield_curve_points')")).scalar()
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            for table in tables:
                assert connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                ).scalar()


class TestEsefTablesOnPostgres:
    """Revision 026: the ESEF filings of European listed companies."""

    LEI = "MINO79WLOO247M1IL051"
    FILING = text("""
        INSERT INTO esef_filings (fxo_id, lei, listed_period_end, country, listed_at, report_end)
        VALUES (:fxo_id, :lei, :listed, 'NL', now(), :report_end)
    """)
    # The rule the storage follows: the value of the latest filing is kept.
    FACT = text("""
        INSERT INTO esef_facts
            (lei, taxonomy, concept, unit, period_end, duration_days, period_start, value,
             decimals, fxo_id, report_end)
        VALUES (:lei, 'ifrs-full', 'Revenue', 'EUR', DATE '2024-12-31', 366, DATE '2024-01-01',
                :value, -6, :fxo_id, :report_end)
        ON CONFLICT (lei, taxonomy, concept, unit, period_end, duration_days)
        DO UPDATE SET value = EXCLUDED.value, decimals = EXCLUDED.decimals,
                      fxo_id = EXCLUDED.fxo_id, report_end = EXCLUDED.report_end
        WHERE EXCLUDED.report_end >= esef_facts.report_end
    """)

    @staticmethod
    def _clean(connection):
        connection.execute(text("DELETE FROM esef_facts"))
        connection.execute(text("DELETE FROM esef_filings"))
        connection.execute(text("DELETE FROM esef_entity_loads"))

    def _filing(self, connection, year: int) -> str:
        fxo_id = f"{self.LEI}-{year}-12-31-ESEF-NL-0"
        connection.execute(
            self.FILING,
            {
                "fxo_id": fxo_id,
                "lei": self.LEI,
                "listed": date(year, 12, 31),
                "report_end": date(year, 12, 31),
            },
        )
        return fxo_id

    def _revenue(self, connection, fxo_id: str, value: int, year: int) -> None:
        connection.execute(
            self.FACT,
            {"lei": self.LEI, "value": value, "fxo_id": fxo_id, "report_end": date(year, 12, 31)},
        )

    def _stored(self, connection):
        return tuple(connection.execute(text("SELECT value, fxo_id FROM esef_facts")).one())

    def test_a_restatement_replaces_the_value_and_an_older_filing_does_not(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            first, restated = self._filing(connection, 2024), self._filing(connection, 2025)
            self._revenue(connection, first, 69_230_000_000, 2024)
            self._revenue(connection, restated, 69_300_000_000, 2025)
            after_restatement = self._stored(connection)
            self._revenue(connection, first, 69_230_000_000, 2024)
            after_reading_the_older_again = self._stored(connection)
            self._clean(connection)
        assert after_restatement == (Decimal("69300000000.000000"), restated)
        assert after_reading_the_older_again == after_restatement

    def test_the_values_go_with_their_filing(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            filing = self._filing(connection, 2025)
            self._revenue(connection, filing, 73_420_000_000, 2025)
            connection.execute(text("DELETE FROM esef_filings WHERE fxo_id = :f"), {"f": filing})
            left = connection.execute(text("SELECT count(*) FROM esef_facts")).scalar()
            self._clean(connection)
        assert left == 0

    def test_a_value_needs_its_filing(self, engine):
        with pytest.raises(IntegrityError, match="fk_esef_facts_filing"):
            with engine.begin() as connection:
                self._clean(connection)
                self._revenue(connection, f"{self.LEI}-2025-12-31-ESEF-NL-0", 1, 2025)

    def test_a_reading_status_is_one_of_three(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            filing = self._filing(connection, 2025)
            for status in ("read", "refused", "missing", None):
                connection.execute(
                    text("UPDATE esef_filings SET read_status = :s WHERE fxo_id = :f"),
                    {"s": status, "f": filing},
                )
            row = connection.execute(
                text("SELECT facts, breakdowns, conflicts, read_at FROM esef_filings")
            ).one()
            self._clean(connection)
        assert tuple(row) == (0, 0, 0, None)
        with pytest.raises(IntegrityError, match="ck_esef_filings_read_status"):
            with engine.begin() as connection:
                filing = self._filing(connection, 2025)
                connection.execute(
                    text("UPDATE esef_filings SET read_status = 'done' WHERE fxo_id = :f"),
                    {"f": filing},
                )

    def test_the_reading_of_a_company(self, engine):
        with engine.begin() as connection:
            self._clean(connection)
            connection.execute(
                text("INSERT INTO esef_entity_loads (lei, fetched_at) VALUES (:lei, now())"),
                {"lei": self.LEI},
            )
            row = connection.execute(
                text("SELECT entity_name, filings, last_report_end, facts FROM esef_entity_loads")
            ).one()
            self._clean(connection)
        assert tuple(row) == (None, 0, None, 0)

    @pytest.mark.parametrize(
        ("index", "expected"),
        [("ix_esef_filings_lei", ["lei", "report_end"]), ("ix_esef_facts_fxo_id", ["fxo_id"])],
    )
    def test_the_indexes(self, engine, index, expected):
        with engine.connect() as connection:
            columns = (
                connection.execute(
                    text("""
                    SELECT a.attname FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    WHERE c.relname = :index
                    ORDER BY array_position(i.indkey::int[], a.attnum::int)
                """),
                    {"index": index},
                )
                .scalars()
                .all()
            )
        assert columns == expected

    def test_downgrade_drops_the_tables_and_upgrade_creates_them(self, database_url, engine):
        tables = ("esef_filings", "esef_facts", "esef_entity_loads")
        _alembic(database_url, "downgrade", "025")
        with engine.connect() as connection:
            for table in tables:
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar()
                    is None
                )
            assert connection.execute(text("SELECT to_regclass('cot_weeks')")).scalar()
        _alembic(database_url, "upgrade", "head")
        with engine.connect() as connection:
            for table in tables:
                assert connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                ).scalar()


class _FakeEsef:
    """filings.xbrl.org answering with the real index and filings of ``tests/fixtures/esef/``.

    A filing of the index without a file among the fixtures is not given (``None``),
    as when filings.xbrl.org does not answer; ``refuse`` makes a filing unreadable.
    """

    FIXTURES = Path(__file__).parent / "fixtures" / "esef"

    def __init__(self, key: str, lei: str):
        from financials.providers.esef import parse_filings

        self.lei = lei
        self.listed = list(
            parse_filings(
                json.loads((self.FIXTURES / f"{key}_filings.json").read_text()), lei
            ).filings
        )
        self.asked: list[str] = []
        self.refuse: set[str] = set()
        self.listing = AsyncMock(side_effect=lambda lei: self.listed)

    async def filings(self, lei):
        return await self.listing(lei)

    async def report(self, filing):
        from financials.providers.esef import EsefError, parse_xbrl_json

        self.asked.append(filing.fxo_id)
        if filing.fxo_id in self.refuse:
            raise EsefError(f"{filing.fxo_id}: not an xBRL-JSON document")
        path = self.FIXTURES / f"{filing.fxo_id}.json"
        if not path.exists():
            return None
        return parse_xbrl_json(path.read_bytes(), filing.lei, filing.fxo_id)


class TestEsefLongPrefixesOnPostgres:
    """Revision 027: the prefix of an extension longer than 40 characters."""

    PREFIX = "ecclesiasticalinsuranceofficepubliclimitedcompany"  # 50 characters

    @staticmethod
    def _lengths(engine):
        with engine.connect() as connection:
            return dict(
                connection.execute(
                    text("""
                        SELECT column_name, character_maximum_length
                        FROM information_schema.columns
                        WHERE table_name = 'esef_facts' AND column_name IN ('taxonomy', 'unit')
                    """)
                ).all()
            )

    def test_a_long_prefix_is_stored(self, engine):
        lei = "213800E5HL2O1FU4I690"
        fxo_id = f"{lei}-2024-12-31-ESEF-GB-0"
        with engine.begin() as connection:
            TestEsefTablesOnPostgres._clean(connection)
            connection.execute(
                text("""
                    INSERT INTO esef_filings (fxo_id, lei, listed_at) VALUES (:f, :lei, now());
                    INSERT INTO esef_facts
                        (lei, taxonomy, concept, unit, period_end, duration_days, value,
                         fxo_id, report_end)
                    VALUES (:lei, :prefix, 'InsuranceServiceResultBeforeReinsuranceContractsHeld',
                            :unit, DATE '2024-12-31', 366, 1, :f, DATE '2024-12-31');
                """),
                {"f": fxo_id, "lei": lei, "prefix": self.PREFIX, "unit": f"GBP/{self.PREFIX}:x"},
            )
            stored = connection.execute(text("SELECT taxonomy FROM esef_facts")).scalar_one()
            TestEsefTablesOnPostgres._clean(connection)
        assert stored == self.PREFIX

    def test_027_gives_255_characters_and_its_downgrade_40(self, database_url, engine):
        _alembic(database_url, "downgrade", "026")
        before = self._lengths(engine)
        _alembic(database_url, "upgrade", "027")
        after = self._lengths(engine)
        _alembic(database_url, "upgrade", "head")
        assert before == {"taxonomy": 40, "unit": 40}
        assert after == {"taxonomy": 255, "unit": 255}


class TestEsefTextKeysOnPostgres:
    """Revision 028: the names of the values of an ESEF filing have no length limit."""

    def test_a_concept_longer_than_255_characters_is_stored(self, engine):
        lei = "529900JEHFM47DYY3S57"
        fxo_id = f"{lei}-2021-12-31-ESEF-LU-0"
        concept = "DisclosureOf" + "VeryDetailedInformation" * 15  # 357 characters
        with engine.begin() as connection:
            TestEsefTablesOnPostgres._clean(connection)
            connection.execute(
                text("""
                    INSERT INTO esef_filings (fxo_id, lei, listed_at) VALUES (:f, :lei, now());
                    INSERT INTO esef_facts
                        (lei, taxonomy, concept, unit, period_end, duration_days, value,
                         fxo_id, report_end)
                    VALUES (:lei, 'erf', :concept, :unit, DATE '2021-12-31', 365, 1, :f,
                            DATE '2021-12-31');
                """),
                {"f": fxo_id, "lei": lei, "concept": concept, "unit": "EUR/" + "erf:x" * 60},
            )
            stored = connection.execute(text("SELECT length(concept) FROM esef_facts")).scalar()
            types = dict(
                connection.execute(
                    text("""
                        SELECT column_name, data_type FROM information_schema.columns
                        WHERE table_name = 'esef_facts'
                          AND column_name IN ('taxonomy', 'concept', 'unit')
                    """)
                ).all()
            )
            TestEsefTablesOnPostgres._clean(connection)
        assert stored == len(concept) == 357
        assert types == {"taxonomy": "text", "concept": "text", "unit": "text"}

    def test_downgrade_gives_back_255_characters(self, database_url, engine):
        _alembic(database_url, "downgrade", "027")
        with engine.connect() as connection:
            lengths = dict(
                connection.execute(
                    text("""
                        SELECT column_name, character_maximum_length
                        FROM information_schema.columns
                        WHERE table_name = 'esef_facts'
                          AND column_name IN ('taxonomy', 'concept', 'unit')
                    """)
                ).all()
            )
        _alembic(database_url, "upgrade", "head")
        assert lengths == {"taxonomy": 255, "concept": 255, "unit": 255}


class TestSinglePrimaryListingOnPostgres:
    """Revision 029: an instrument keeps one primary listing, the oldest active one."""

    LISTINGS = """
        INSERT INTO assets (id, ticker, name, currency, is_active, isin) VALUES
         (9001, 'SPLIT', 'Split ETF', 'USD', true, 'IE00TEST0291'),
         (9002, 'ALONE', 'Single listing', 'USD', true, 'IE00TEST0292'),
         (9003, 'DELIST', 'Delisted first listing', 'USD', true, 'IE00TEST0293');
        INSERT INTO asset_listings
         (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
          created_at, updated_at)
        VALUES
         (9011, 9001, 'SPLIT', '', 'USD', 'csv_import', true, true, now(), now()),
         (9012, 9001, 'SPLIT', '', 'EUR', 'csv_import', true, true, now(), now()),
         (9013, 9001, 'SPLIT', '', 'GBP', 'csv_import', false, true, now(), now()),
         (9014, 9001, 'SPLIT', '', 'CHF', 'csv_import', true, true, now(), now()),
         (9021, 9002, 'ALONE', '', 'USD', 'csv_import', true, true, now(), now()),
         (9031, 9003, 'DELIST', '', 'USD', 'csv_import', true, false, now(), now()),
         (9032, 9003, 'DELIST', '', 'EUR', 'csv_import', true, true, now(), now()),
         (9033, 9003, 'DELIST', '', 'GBP', 'csv_import', true, true, now(), now());
    """

    @staticmethod
    def _primaries(engine) -> list[int]:
        with engine.connect() as connection:
            return (
                connection.execute(
                    text("""
                        SELECT id FROM asset_listings
                        WHERE asset_id IN (9001, 9002, 9003) AND is_primary ORDER BY id
                    """)
                )
                .scalars()
                .all()
            )

    @staticmethod
    def _clean(connection) -> None:
        connection.execute(text("DELETE FROM assets WHERE id IN (9001, 9002, 9003)"))

    @staticmethod
    def _index(engine) -> str | None:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT to_regclass('uq_asset_listings_one_primary')")
            ).scalar()

    def test_the_oldest_active_primary_is_kept_and_a_second_one_is_refused(self, database_url, engine):
        _alembic(database_url, "downgrade", "028")
        try:
            assert self._index(engine) is None
            with engine.begin() as connection:
                connection.execute(text(self.LISTINGS))
            _alembic(database_url, "upgrade", "head")

            assert self._primaries(engine) == [9011, 9021, 9032]
            assert self._index(engine)
            with pytest.raises(IntegrityError, match="uq_asset_listings_one_primary"):
                with engine.begin() as connection:
                    connection.execute(
                        text("UPDATE asset_listings SET is_primary = true WHERE id = 9013")
                    )

            _alembic(database_url, "downgrade", "028")
            assert self._index(engine) is None
            assert self._primaries(engine) == [9011, 9021, 9032]
            _alembic(database_url, "upgrade", "head")
            assert self._primaries(engine) == [9011, 9021, 9032]
        finally:
            _alembic(database_url, "upgrade", "head")
            with engine.begin() as connection:
                self._clean(connection)


class TestEsefStatementsOnPostgres:
    """``financials/esef_statements.py`` on the real filings of ``tests/fixtures/esef/``."""

    NOW = datetime(2026, 10, 19, 9, 0, tzinfo=timezone.utc)
    AIRBUS = "MINO79WLOO247M1IL051"
    PERNOD = "52990097YFPX9J0H5D87"
    NOVO = "549300DAQ1CVT6CXN342"

    @pytest.fixture
    async def statements(self, database_url, engine):
        from financials.esef_lei import FOUND_BY_ISIN, LeiResolution
        from financials.esef_statements import EsefStatements

        with engine.begin() as connection:
            TestEsefTablesOnPostgres._clean(connection)
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        clock = {"now": self.NOW}

        def build(key: str, lei: str, name: str):
            provider = _FakeEsef(key, lei)
            resolver = MagicMock()
            resolver.resolve = AsyncMock(
                return_value=LeiResolution(lei, origin=FOUND_BY_ISIN, legal_name=name)
            )
            service = EsefStatements(
                async_sessionmaker(async_engine), provider, resolver, now=lambda: clock["now"]
            )
            return service, provider

        yield build, clock
        await async_engine.dispose()
        with engine.begin() as connection:
            TestEsefTablesOnPostgres._clean(connection)

    def _filings(self, engine):
        with engine.connect() as connection:
            return {
                row.fxo_id[21:]: row
                for row in connection.execute(
                    text("""
                        SELECT fxo_id, read_status, read_reason, report_end, facts,
                               breakdowns, conflicts, listed_period_end, read_at
                        FROM esef_filings ORDER BY fxo_id
                    """)
                )
            }

    async def test_airbus_read_stored_and_made_into_annual_statements(self, statements, engine):
        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")

        load = await service.refresh(1)
        _, years = await service.annual(1, refresh=False)

        # 2022 to 2024 are listed but their files are not among the fixtures: not given.
        assert load.status == "failed"
        assert "2022-12-31-ESEF-NL-0" in load.reason
        assert [fxo_id[21:] for fxo_id in load.read] == [
            "2021-12-31-ESEF-NL-0",
            "2025-12-31-ESEF-NL-0",
        ]
        assert (load.entity_name, load.filings, load.last_report_end) == (
            "AIRBUS SE",
            5,
            date(2025, 12, 31),
        )
        assert load.facts > 400
        assert [(y.period_end, y.currency) for y in years] == [
            (date(2025, 12, 31), "EUR"),
            (date(2024, 12, 31), "EUR"),
            (date(2021, 12, 31), "EUR"),
            (date(2020, 12, 31), "EUR"),
        ]
        latest, previous = years[0], years[1]
        assert latest.value("revenue") == Decimal("73420000000")
        assert latest.value("net_income") == Decimal("5221000000")
        assert latest.value("total_assets") == Decimal("134939000000")
        assert latest.value("eps_diluted") == Decimal("6.6")
        # The comparative year of the 2025 filing, named after it.
        assert previous.figures["revenue"].accession == f"{self.AIRBUS}-2025-12-31-ESEF-NL-0"
        assert previous.figures["revenue"].form == "ESEF"

        rows = self._filings(engine)
        read = rows["2025-12-31-ESEF-NL-0"]
        assert (read.read_status, read.report_end, read.facts, read.breakdowns) == (
            "read",
            date(2025, 12, 31),
            269,
            171,
        )
        assert rows["2023-12-31-ESEF-NL-0"].read_status is None

    async def test_a_recent_reading_is_not_asked_again_and_a_later_one_reads_what_was_not_given(
        self, statements
    ):
        build, clock = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        await service.refresh(1)
        first = list(provider.asked)

        fresh = await service.refresh(1)
        clock["now"] = self.NOW + timedelta(days=2)
        provider.asked.clear()
        later = await service.refresh(1)

        assert fresh.status == "fresh" and provider.listing.await_count == 2
        assert len(first) == 5
        # Read once: only the filings never given are asked again.
        assert [fxo_id[21:] for fxo_id in provider.asked] == [
            "2022-12-31-ESEF-NL-0",
            "2023-12-31-ESEF-NL-0",
            "2024-12-31-ESEF-NL-0",
        ]
        assert later.read == ()

    async def test_a_recent_reading_still_reads_a_filing_set_to_be_read_again(
        self, statements, engine
    ):
        build, clock = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        await service.refresh(1)
        listed_at = self._filings(engine)
        # The filing of 2021 set to be read again by hand, as after a correction.
        with engine.begin() as connection:
            connection.execute(
                text("""
                    UPDATE esef_filings
                    SET read_status = NULL, read_reason = 'a fact of None'
                    WHERE fxo_id LIKE '%2021-12-31-ESEF-NL-0'
                """)
            )
        clock["now"] = self.NOW + timedelta(hours=1)
        provider.asked.clear()

        load = await service.refresh(1)
        again = await service.refresh(1)

        # Read without listing the index again; the filings not given wait for it.
        assert provider.listing.await_count == 1
        assert [fxo_id[21:] for fxo_id in provider.asked] == ["2021-12-31-ESEF-NL-0"]
        assert (load.status, [fxo_id[21:] for fxo_id in load.read]) == (
            "fetched",
            ["2021-12-31-ESEF-NL-0"],
        )
        assert load.fetched_at == self.NOW and load.filings == 5
        assert again.status == "fresh"
        rows = self._filings(engine)
        assert (
            rows["2021-12-31-ESEF-NL-0"].read_status,
            rows["2021-12-31-ESEF-NL-0"].read_reason,
        ) == (
            "read",
            None,
        )
        assert rows["2023-12-31-ESEF-NL-0"].read_status is None
        assert rows["2023-12-31-ESEF-NL-0"].read_reason == "not given by filings.xbrl.org"
        assert listed_at["2023-12-31-ESEF-NL-0"].read_reason == "not given by filings.xbrl.org"

    async def test_force_reads_every_filing_again(self, statements):
        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        await service.refresh(1)
        provider.asked.clear()
        load = await service.refresh(1, force=True)
        assert len(provider.asked) == 5
        assert len(load.read) == 2

    async def test_the_period_comes_from_the_facts_and_a_june_fiscal_year(self, statements, engine):
        build, _ = statements
        service, _ = build("pernod", self.PERNOD, "PERNOD RICARD")
        await service.refresh(1)
        _, years = await service.annual(1, refresh=False)

        listed_december = self._filings(engine)["2021-12-31-ESEF-FR-0"]
        assert listed_december.listed_period_end == date(2021, 12, 31)
        assert listed_december.report_end == date(2021, 6, 30)
        assert years[0].period_end == date(2025, 6, 30)
        assert years[0].value("revenue") == Decimal("10959000000")
        assert years[0].figures["revenue"].concept == "RevenueFromContractsWithCustomers"
        assert date(2021, 6, 30) in [y.period_end for y in years]

    async def test_half_years_are_stored_but_make_no_fiscal_year(self, statements, engine):
        build, _ = statements
        service, _ = build("novo", self.NOVO, "NOVO NORDISK A/S")
        load = await service.refresh(1)
        _, years = await service.annual(1, refresh=False)

        assert load.last_report_end == date(2026, 6, 30)
        assert [y.period_end for y in years] == [
            date(2020, 12, 31),
            date(2019, 12, 31),
            date(2018, 12, 31),
        ]
        assert years[0].currency == "DKK"
        # No minority interests: the profit of the group.
        assert years[0].value("net_income") == Decimal("42138000000")
        assert years[0].figures["net_income"].concept == "ProfitLoss"
        assert years[0].value("total_equity") == Decimal("63325000000")
        with engine.connect() as connection:
            half_year = connection.execute(
                text("""
                    SELECT value FROM esef_facts
                    WHERE concept = 'Revenue' AND period_end = DATE '2026-06-30'
                      AND duration_days = 181
                """)
            ).scalar_one()
        assert half_year == Decimal("175311000000")

    async def test_a_refused_filing_and_one_without_file_are_not_asked_again(
        self, statements, engine
    ):
        build, clock = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        refused, missing = (f"{self.AIRBUS}-{year}-12-31-ESEF-NL-0" for year in (2025, 2024))
        provider.refuse.add(refused)
        provider.listed = [
            replace(f, json_url=None) if f.fxo_id == missing else f for f in provider.listed
        ]

        load = await service.refresh(1)
        clock["now"] = self.NOW + timedelta(days=2)
        provider.asked.clear()
        await service.refresh(1)

        assert load.refused == {refused: f"EsefError: {refused}: not an xBRL-JSON document"}
        rows = self._filings(engine)
        assert (
            rows["2025-12-31-ESEF-NL-0"].read_status,
            rows["2024-12-31-ESEF-NL-0"].read_status,
        ) == (
            "refused",
            "missing",
        )
        assert rows["2025-12-31-ESEF-NL-0"].read_reason.startswith("EsefError:")
        assert refused not in provider.asked and missing not in provider.asked

        # A new file for the refused filing is read again.
        provider.refuse.clear()
        provider.listed = [
            replace(f, sha256="a new file") if f.fxo_id == refused else f for f in provider.listed
        ]
        clock["now"] = self.NOW + timedelta(days=4)
        load = await service.refresh(1)
        assert refused in load.read

    async def test_an_index_not_read_keeps_what_was_stored(self, statements):
        from financials.providers.esef import EsefError

        build, clock = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        await service.refresh(1)
        clock["now"] = self.NOW + timedelta(days=2)
        provider.listing.side_effect = None
        provider.listing.return_value = None
        not_answered = await service.refresh(1)
        provider.listing.side_effect = EsefError("filings.xbrl.org: not a JSON:API answer")
        not_read = await service.refresh(1)
        _, years = await service.annual(1, refresh=False)

        assert not_answered.status == not_read.status == "failed"
        assert not_answered.reason == "EsefError: filings.xbrl.org did not answer"
        assert not_read.reason == "EsefError: filings.xbrl.org: not a JSON:API answer"
        assert not_read.last_report_end == date(2025, 12, 31)
        assert len(years) == 4

    async def test_every_filing_given_is_a_complete_reading(self, statements):
        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        provider.listed = [f for f in provider.listed if f.listed_period_end.year in (2021, 2025)]
        load = await service.refresh(1)
        assert (load.status, load.reason, len(load.read)) == ("fetched", None, 2)

    async def test_a_filing_without_any_number_is_refused(self, statements, engine):
        from financials.providers.esef import EsefReport

        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        provider.listed = provider.listed[:1]
        empty = EsefReport(provider.listed[0].fxo_id, self.AIRBUS, (), 12, (), ())
        provider.report = AsyncMock(return_value=empty)
        load = await service.refresh(1)
        row = next(iter(self._filings(engine).values()))
        assert load.refused == {empty.fxo_id: "no number in the filing"}
        assert (row.read_status, row.read_reason) == ("refused", "no number in the filing")

    async def test_an_index_never_read(self, statements):
        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        provider.listing.side_effect = None
        provider.listing.return_value = None
        load = await service.refresh(1)
        assert (load.status, load.lei, load.facts) == ("failed", self.AIRBUS, 0)

    async def test_a_company_never_read(self, statements):
        build, _ = statements
        service, provider = build("airbus", self.AIRBUS, "AIRBUS SE")
        load, years = await service.annual(1, refresh=False)
        assert (load.status, load.lei, load.reason, years) == (
            "failed",
            self.AIRBUS,
            "never read from filings.xbrl.org",
            [],
        )
        provider.listing.assert_not_awaited()

    async def test_the_filings_of_a_company(self, statements):
        build, _ = statements
        service, _ = build("airbus", self.AIRBUS, "AIRBUS SE")
        await service.refresh(1)
        assert [row.listed_period_end.year for row in await service.filings(self.AIRBUS)] == [
            2025,
            2024,
            2023,
            2022,
            2021,
        ]


class TestEsefScriptOnPostgres:
    """``scripts/load_esef.py`` from GLEIF and filings.xbrl.org to the tables."""

    LEI = "MINO79WLOO247M1IL051"

    async def test_the_shares_of_the_catalogue_read_then_up_to_date(
        self, database_url, engine, fake_network, monkeypatch, capsys
    ):
        import httpx

        from scripts import load_esef

        fixtures = Path(__file__).parent / "fixtures" / "esef"

        def answer(name: str) -> httpx.Response:
            return httpx.Response(200, content=(fixtures / name).read_bytes())

        fake_network.get("filter%5Bisin%5D=NL0000235190", answer("airbus_gleif.json"))
        # The ISIN of TotalEnergies under another name in the catalogue: not confirmed.
        fake_network.get("filter%5Bisin%5D=FR0000120271", answer("total_gleif.json"))
        fake_network.get(f"/api/entities/{self.LEI}/filings", answer("airbus_filings.json"))
        fake_network.get(
            "airbus-2021-12-31-en.json", answer(f"{self.LEI}-2021-12-31-ESEF-NL-0.json")
        )
        fake_network.get(
            f"{self.LEI}-2025-12-31-1-en.json", answer(f"{self.LEI}-2025-12-31-ESEF-NL-0.json")
        )
        fake_network.get(f"/{self.LEI}/", httpx.Response(404, text="Not Found"))
        # The other shares the database holds: unknown to GLEIF.
        fake_network.get("api.gleif.org", httpx.Response(200, json={"data": []}))
        monkeypatch.delenv("ASYNC_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", database_url)
        with engine.begin() as connection:
            TestEsefTablesOnPostgres._clean(connection)
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (95, 'AIR', 'Airbus SE', 'EUR', true, 'NL0000235190', 'EQUITY'),
                           (96, 'TOT', 'Total', 'EUR', true, 'FR0000120271', 'EQUITY'),
                           (97, 'CW8', 'Amundi MSCI World', 'EUR', true, 'LU1681043599', 'ETF'),
                           (98, 'NOISIN', 'No ISIN SA', 'EUR', true, NULL, 'EQUITY');
                """)
            )

        try:
            first = await load_esef.main([])
            first_output = capsys.readouterr().out
            second = await load_esef.main([])
            second_output = capsys.readouterr().out
            unknown = await load_esef.main(["--ticker", "NOPE"])
            unknown_output = capsys.readouterr().out
            with engine.connect() as connection:
                stored = connection.execute(
                    text("""
                        SELECT (SELECT count(*) FROM esef_filings),
                               (SELECT count(*) FROM esef_filings WHERE read_status = 'read'),
                               (SELECT count(*) > 400 FROM esef_facts),
                               (SELECT provider_ticker FROM asset_mappings
                                WHERE provider_name = 'LEI' AND asset_id = 95)
                    """)
                ).one()
        finally:
            with engine.begin() as connection:
                TestEsefTablesOnPostgres._clean(connection)
                connection.execute(text("DELETE FROM asset_mappings WHERE provider_name = 'LEI'"))
                connection.execute(text("DELETE FROM assets WHERE id BETWEEN 95 AND 98"))

        # Airbus: 2022 to 2024 not given (404), so the reading is not complete.
        assert (first, second, unknown) == (1, 0, 1)
        lines = {line.split()[0]: line for line in first_output.splitlines()}
        assert lines["AIR"].startswith(f"AIR            failed    {self.LEI}  5 filings, ")
        assert "last period 2025-12-31  (2 read)  (not given by filings.xbrl.org:" in lines["AIR"]
        assert lines["TOT"].startswith(
            "TOT            no LEI    No GLEIF entity named like 'Total'"
        )
        # The ETF and the share without ISIN are not even listed.
        assert "CW8" not in lines and "NOISIN" not in lines
        assert first_output.splitlines()[-1].endswith(", 1 failed")
        assert tuple(stored) == (5, 2, True, self.LEI)
        # Read less than ESEF_REFRESH_HOURS ago: nothing asked again.
        second_lines = {line.split()[0]: line for line in second_output.splitlines()}
        assert second_lines["AIR"].startswith(f"AIR            fresh     {self.LEI}")
        assert fake_network.calls("filter%5Bisin%5D=NL0000235190") == 1
        assert fake_network.calls("/api/entities/") == 1
        assert unknown_output.splitlines() == [
            "NOPE           unknown   not in the catalogue",
            "1 shares: 0 read, 0 without LEI, 0 failed, 1 unknown",
        ]

    async def test_an_error_on_one_share_does_not_stop_the_others(
        self, database_url, engine, monkeypatch, capsys
    ):
        from financials.esef_statements import EsefLoad
        from scripts import load_esef

        async def refresh(self, asset_id, force=False, *, recheck_lei=False):
            if asset_id == 95:
                raise RuntimeError("value too long for type character varying(40)\n[SQL: ...]")
            return EsefLoad("no_lei", reason="An issuer of JP files no ESEF report")

        monkeypatch.setattr(load_esef.EsefStatements, "refresh", refresh)
        monkeypatch.delenv("ASYNC_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", database_url)
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO assets (id, ticker, name, currency, is_active, isin, quote_type)
                    VALUES (95, 'AIR', 'Airbus SE', 'EUR', true, 'NL0000235190', 'EQUITY'),
                           (96, 'TOYOTA', 'Toyota', 'JPY', true, 'JP3633400001', 'EQUITY');
                """)
            )
        try:
            code = await load_esef.main([])
            output = capsys.readouterr().out
        finally:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM assets WHERE id IN (95, 96)"))

        lines = {line.split()[0]: line for line in output.splitlines()}
        assert code == 1
        assert lines["AIR"] == (
            "AIR            error     RuntimeError: value too long for type character varying(40)"
        )
        assert lines["TOYOTA"].startswith("TOYOTA         no LEI    An issuer of JP")
        assert ", 1 failed" in output.splitlines()[-1]


class TestCotReportsOnPostgres:
    """``macro/cot_reports.py`` on the real CFTC files of ``tests/fixtures/cftc/``."""

    NOW = datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc)
    FIXTURES = Path(__file__).parent / "fixtures" / "cftc"
    FILES = {
        "legacy": {
            "history": "deacot1986_2016.zip",
            2025: "deacot2025.zip",
            2026: "deacot2026.zip",
        },
        "tff": {"history": "fin_fut_txt_2006_2016.zip", 2026: "fut_fin_txt_2026.zip"},
        "disaggregated": {
            "history": "fut_disagg_txt_hist_2006_2016.zip",
            2026: "fut_disagg_txt_2026.zip",
        },
    }

    @pytest.fixture
    async def cot(self, database_url, engine):
        from financials.providers.cftc import REPORTS, CotFile, parse_cot_zip
        from macro.cot_reports import CotReports

        def clean():
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM cot_weeks"))
                connection.execute(text("DELETE FROM cot_loads"))

        clean()
        files: dict = {}

        async def read_file(report, year):
            if (report, year) in files:
                return files[(report, year)]
            key = "history" if year <= 2016 else year
            name = self.FILES[report].get(key)
            if name is None:
                return None  # not published (404)
            return parse_cot_zip((self.FIXTURES / name).read_bytes(), report, year)

        reader = AsyncMock(side_effect=read_file)
        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
        )
        service = CotReports(async_sessionmaker(async_engine), reader, now=lambda: self.NOW)
        yield service, reader, files, (REPORTS, CotFile)
        await async_engine.dispose()
        clean()

    @staticmethod
    def asked(reader) -> list:
        return [call.args for call in reader.await_args_list]

    async def test_a_request_reads_the_years_it_needs(self, cot, engine):
        service, reader, _, _ = cot

        load = await service.refresh("legacy", 2025)

        assert (load.status, load.years_read, load.years_failed) == ("fetched", [2025, 2026], [])
        assert (load.first_day, load.last_day) == (date(2025, 1, 7), date(2026, 10, 13))
        assert load.fetched_at == self.NOW
        with engine.connect() as connection:
            counts = connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM cot_weeks), (SELECT count(*) FROM cot_positions)"
                )
            ).one()
            loads = connection.execute(
                text("SELECT year, file, weeks, first_day, last_day FROM cot_loads ORDER BY year")
            ).all()
        assert tuple(counts) == (104 + 50, (104 + 50) * 3)
        assert [tuple(row) for row in loads] == [
            (2025, "deacot2025.zip", 104, date(2025, 1, 7), date(2025, 12, 30)),
            (2026, "deacot2026.zip", 50, date(2026, 8, 25), date(2026, 10, 13)),
        ]

    async def test_the_history_file_holds_every_year_up_to_2016(self, cot, engine):
        service, reader, _, _ = cot

        load = await service.refresh("legacy", 1990, 1992)
        again = await service.refresh("legacy", 1986, 2016)

        assert load.years_read == [1990, 1991, 1992]
        assert again.status == "fresh"  # 1986 to 2016 came with the file: never asked again
        assert self.asked(reader) == [("legacy", 1990)]
        with engine.connect() as connection:
            loads = connection.execute(
                text("SELECT count(*), min(year), max(year), sum(weeks) FROM cot_loads")
            ).one()
            years = (
                connection.execute(
                    text("SELECT weeks FROM cot_loads WHERE year IN (1986, 1988) ORDER BY year")
                )
                .scalars()
                .all()
            )
        assert tuple(loads) == (31, 1986, 2016, 21)
        assert years == [4, 0]  # a year of the file without a line of the fixture

    async def test_what_is_read_again(self, cot):
        service, reader, _, _ = cot
        await service.refresh("tff", 2026)

        assert (await service.refresh("tff", 2026)).status == "fresh"
        service.now = lambda: self.NOW + timedelta(hours=24)
        assert (await service.refresh("tff", 2026)).years_read == [2026]
        await service.refresh("tff", 2026, force=True)
        assert self.asked(reader) == [("tff", 2026)] * 3

    async def test_a_year_not_published_yet(self, cot):
        service, _, _, _ = cot
        service.now = lambda: datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
        load = await service.refresh("disaggregated", 2026)
        assert (load.years_read, load.years_failed) == ([2026], [2027])
        assert load.reason == "the CFTC did not answer"

    async def test_the_markets_with_their_latest_name(self, cot):
        service, _, _, _ = cot
        await service.refresh("legacy", 2016)
        await service.refresh("legacy", 2025)

        markets = {market.code: market for market in await service.markets("legacy")}

        ten_year = markets["043602"]
        assert ten_year.name == "UST 10Y NOTE - CHICAGO BOARD OF TRADE"
        assert (ten_year.first_date, ten_year.last_date) == (date(1986, 1, 15), date(2026, 10, 13))
        assert ten_year.weeks == 10 + 8
        assert markets["004603"].weeks == 2
        assert {m.report for m in await service.markets()} == {"legacy"}

    async def test_the_history_of_a_market(self, cot):
        from macro.cot_reports import signals

        service, _, _, _ = cot
        await service.refresh("disaggregated", 2026)

        weeks = await service.history("disaggregated", "067651", start=date(2026, 10, 1))

        assert [w.report_date for w in weeks] == [date(2026, 10, 6), date(2026, 10, 13)]
        latest = weeks[-1]
        assert latest.name == "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE"
        assert list(latest.positions) == [
            "producer_merchant",
            "swap_dealer",
            "managed_money",
            "other_reportable",
            "nonreportable",
        ]
        managed = latest.positions["managed_money"]
        assert (managed.long, managed.short, managed.spreading) == (171973, 131399, 286687)
        assert latest.positions["producer_merchant"].spreading is None
        signal = signals(weeks, "managed_money", 1)[-1]
        assert (signal.net, signal.published_on) == (171973 - 131399, date(2026, 10, 16))
        assert await service.history("disaggregated", "999999") == []

    async def test_a_file_read_again_replaces_its_years(self, cot, engine):
        service, _, files, (_, cot_file_class) = cot
        await service.refresh("legacy", 2026)
        first = await service.read_file("legacy", 2026)
        kept = tuple(w for w in first.weeks if w.code == "088691")
        files[("legacy", 2026)] = cot_file_class("legacy", first.file, 2026, 2026, kept)

        await service.refresh("legacy", 2026, force=True)

        with engine.connect() as connection:
            codes = (
                connection.execute(text("SELECT DISTINCT market_code FROM cot_weeks"))
                .scalars()
                .all()
            )
            positions = connection.execute(text("SELECT count(*) FROM cot_positions")).scalar()
        assert (codes, positions) == (["088691"], 8 * 3)

    async def test_an_empty_file_keeps_the_lines_stored(self, cot, engine):
        service, _, files, (_, cot_file_class) = cot
        await service.refresh("legacy", 2026)
        files[("legacy", 2026)] = cot_file_class("legacy", "deacot2026.zip", 2026, 2026, ())

        load = await service.refresh("legacy", 2026, force=True)

        assert load.status == "failed"
        assert (
            load.reason == "the CFTC gave no line in deacot2026.zip; the 50 lines stored are kept"
        )
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM cot_weeks")).scalar() == 50

    async def test_the_full_history_of_a_report_fits_the_inserts(self, cot, engine):
        """More lines than one insert takes (4000 rows a statement)."""
        service, _, files, (_, cot_file_class) = cot
        from financials.providers.cftc import MarketWeek, Position

        weeks = tuple(
            MarketWeek(
                f"{index:06d}",
                date(2026, 1, 6) + timedelta(days=7 * (index % 40)),
                f"MARKET {index}",
                None,
                10,
                (
                    Position("noncommercial", 4, 3, 1),
                    Position("commercial", 5, 6, None),
                    Position("nonreportable", 0, 0, None),
                ),
            )
            for index in range(4500)
        )
        files[("legacy", 2026)] = cot_file_class("legacy", "deacot2026.zip", 2026, 2026, weeks)

        await service.refresh("legacy", 2026)

        with engine.connect() as connection:
            counts = connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM cot_weeks), (SELECT count(*) FROM cot_positions)"
                )
            ).one()
        assert tuple(counts) == (4500, 13500)


class TestCotScriptOnPostgres:
    """``scripts/load_cot.py`` from the files of the CFTC to the tables."""

    async def test_the_years_read_then_up_to_date_and_a_file_not_published(
        self, database_url, engine, fake_network, monkeypatch, capsys
    ):
        import httpx

        from scripts import load_cot

        fixtures = Path(__file__).parent / "fixtures" / "cftc"
        for name in ("deacot2025.zip", "deacot2026.zip"):
            fake_network.get(
                f"/history/{name}", httpx.Response(200, content=(fixtures / name).read_bytes())
            )
        fake_network.get("/history/fut_fin_txt_2025.zip", httpx.Response(404, text="<html></html>"))
        monkeypatch.delenv("ASYNC_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", database_url)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM cot_weeks"))
            connection.execute(text("DELETE FROM cot_loads"))
        argv = ["--report", "legacy", "tff", "--start-year", "2025", "--end-year", "2026"]

        try:
            first = await load_cot.main(argv)
            first_output = capsys.readouterr().out
            second = await load_cot.main(
                ["--report", "legacy", "--start-year", "2025", "--end-year", "2026"]
            )
            second_output = capsys.readouterr().out
            with engine.connect() as connection:
                counts = connection.execute(
                    text(
                        "SELECT (SELECT count(*) FROM cot_weeks), (SELECT count(*) FROM cot_positions)"
                    )
                ).one()
        finally:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM cot_weeks"))
                connection.execute(text("DELETE FROM cot_loads"))

        assert (first, second) == (1, 0)
        assert first_output.splitlines() == [
            "legacy        fetched  2025-01-07 → 2026-10-13  (2 years read: 2025, 2026)",
            "tff           failed   nothing stored  (not read: 2025, 2026, the CFTC did not answer)",
        ]
        assert tuple(counts) == (154, 154 * 3)
        # The CFTC did not give the TFF file of 2025: the file of 2026 was not asked.
        assert fake_network.calls("fut_fin_txt") == 1
        assert second_output.splitlines()[0].startswith("legacy        fresh")
        assert fake_network.calls("deacot") == 2


class TestSingleAssetMappingOnPostgres:
    """Revision 031: one mapping of no listing per instrument and provider."""

    MAPPINGS = """
        INSERT INTO assets (id, ticker, name, currency, is_active, isin) VALUES
         (9101, 'TWICE', 'Doubled mappings', 'EUR', true, 'FR00TEST0311');
        INSERT INTO asset_listings
         (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
          created_at, updated_at)
        VALUES (9111, 9101, 'TWICE', 'PAR', 'EUR', 'csv_import', true, true, now(), now());
        INSERT INTO asset_mappings
         (id, asset_id, asset_listing_id, provider_name, provider_url, source, is_active,
          failure_count, created_at, updated_at)
        VALUES
         (9121, 9101, NULL, 'ZoneBourse', 'zb-old', 'isin_search', true, 0, now(), now()),
         (9122, 9101, NULL, 'ZoneBourse', 'zb-new', 'isin_search', true, 0, now(), now()),
         (9123, 9101, NULL, 'Boursorama', 'bo-old', 'isin_search', false, 0, now(), now()),
         (9124, 9101, NULL, 'Boursorama', 'bo-active', 'isin_search', true, 0, now(), now()),
         (9125, 9101, NULL, 'Investing', 'in-found', 'isin_search', true, 0, now(), now()),
         (9126, 9101, NULL, 'Investing', 'in-manual', 'manual', true, 0, now(), now()),
         (9127, 9101, 9111, 'ZoneBourse', 'zb-listing', 'isin_search', true, 0, now(), now());
    """

    @staticmethod
    def _kept(engine) -> list[int]:
        with engine.connect() as connection:
            return (
                connection.execute(
                    text("SELECT id FROM asset_mappings WHERE asset_id = 9101 ORDER BY id")
                )
                .scalars()
                .all()
            )

    @staticmethod
    def _index(engine) -> str | None:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT to_regclass('uq_asset_mappings_asset_provider')")
            ).scalar()

    def test_one_mapping_of_no_listing_is_kept_and_a_second_one_is_refused(
        self, database_url, engine
    ):
        _alembic(database_url, "downgrade", "030")
        try:
            assert self._index(engine) is None
            with engine.begin() as connection:
                connection.execute(text(self.MAPPINGS))
            _alembic(database_url, "upgrade", "head")

            # The oldest, then the active one, then the one written by hand; the
            # mapping of a listing is left alone.
            assert self._kept(engine) == [9121, 9124, 9126, 9127]
            assert self._index(engine)
            with pytest.raises(IntegrityError, match="uq_asset_mappings_asset_provider"):
                with engine.begin() as connection:
                    connection.execute(
                        text("""
                            INSERT INTO asset_mappings
                             (asset_id, provider_name, provider_url, source, is_active,
                              failure_count, created_at, updated_at)
                            VALUES (9101, 'ZoneBourse', 'zb-again', 'isin_search', true, 0,
                                    now(), now())
                        """)
                    )

            _alembic(database_url, "downgrade", "030")
            assert self._index(engine) is None
            assert self._kept(engine) == [9121, 9124, 9126, 9127]
            _alembic(database_url, "upgrade", "head")
        finally:
            _alembic(database_url, "upgrade", "head")
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM asset_mappings WHERE asset_id = 9101"))
                connection.execute(text("DELETE FROM assets WHERE id = 9101"))


class TestSuffixedTickerHomonymsOnPostgres:
    """Issue #101: suffixed ticker place filter and homonym ordering on PostgreSQL."""

    IDS = (9201, 9202, 9203, 9204)

    CATALOGUE = """
        INSERT INTO assets (id, ticker, name, quote_type, is_active, isin) VALUES
         (9201, 'MC', 'Moelis & Co', 'STOCK', true, 'US60786M1053'),
         (9202, 'MOH', 'LVMH', 'STOCK', true, 'FR0000121014'),
         (9203, 'SAN', 'Banco Santander', 'STOCK', true, 'ES0113900J37'),
         (9204, 'SAN', 'Sanofi', 'STOCK', true, 'FR0000120578');
        INSERT INTO asset_listings
         (id, asset_id, ticker, exchange, currency, source, is_primary, is_active,
          created_at, updated_at)
        VALUES
         (9211, 9201, 'MC', '', 'USD', 'csv_import', true, true, now(), now()),
         (9212, 9201, '17M', '', 'EUR', 'csv_import', false, true, now(), now()),
         (9213, 9202, 'MC', '', 'EUR', 'csv_import', false, true, now(), now()),
         (9214, 9203, 'SAN', '', 'EUR', 'csv_import', true, true, now(), now()),
         (9215, 9204, 'SAN', '', 'EUR', 'csv_import', true, true, now(), now());
        INSERT INTO asset_mappings
         (id, asset_id, asset_listing_id, provider_name, provider_ticker, source,
          is_active, failure_count, created_at, updated_at)
        VALUES
         (9221, 9203, 9214, 'YahooFinance', 'SAN.PA', 'csv_import', true, 0, now(), now());
    """

    @classmethod
    def _clean(cls, engine) -> None:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM asset_mappings WHERE asset_id IN (9201, 9202, 9203, 9204)")
            )
            connection.execute(
                text("DELETE FROM asset_listings WHERE asset_id IN (9201, 9202, 9203, 9204)")
            )
            connection.execute(text("DELETE FROM assets WHERE id IN (9201, 9202, 9203, 9204)"))

    def test_suffixed_tickers_and_homonyms_resolve_consistently_on_postgres(self, engine):
        from unittest.mock import MagicMock

        from sqlalchemy.orm import sessionmaker

        from database.assets import AssetRepository
        from database.price_series import resolve_price_series
        from valuation.dcf_service import DCFService

        Session = sessionmaker(bind=engine)
        self._clean(engine)
        try:
            with engine.begin() as connection:
                connection.execute(text(self.CATALOGUE))

            repository = AssetRepository(engine, Session)
            dcf = DCFService(MagicMock())

            for ticker, expected_id in (("MC.PA", 9202), ("SAN.PA", 9204), ("SAN.MC", 9203)):
                context = repository.get_asset_context(ticker=ticker)
                assert context is not None and context["details"]["asset_id"] == expected_id
                with Session() as session:
                    series = resolve_price_series(session, ticker)
                    assert series is not None and series.asset_id == expected_id
                    asset = dcf._find_asset_by_ticker(session, ticker)
                    assert asset is not None and asset.id == expected_id

            # Once verified, the stored Yahoo symbol overrides the ISIN country tie-break.
            with engine.begin() as connection:
                connection.execute(
                    text("""
                        UPDATE asset_mappings
                           SET source = 'isin_search', last_verified_at = now()
                         WHERE id = 9221
                    """)
                )
            context = repository.get_asset_context(ticker="SAN.PA")
            assert context is not None and context["details"]["asset_id"] == 9203
            with Session() as session:
                series = resolve_price_series(session, "SAN.PA")
                assert series is not None and series.asset_id == 9203
                asset = dcf._find_asset_by_ticker(session, "SAN.PA")
                assert asset is not None and asset.id == 9203
        finally:
            self._clean(engine)


class TestListedSince:
    """Migration 034 and the bars since the exchange listing, on PostgreSQL."""

    def test_the_date_is_unknown_for_the_stored_listings_and_goes_with_its_source(self, engine):
        with engine.connect() as connection:
            known = connection.execute(
                text("SELECT count(*) FROM asset_listings WHERE listed_since IS NOT NULL")
            ).scalar()
        assert known == 0
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text("UPDATE asset_listings SET listed_since = '2024-01-09' WHERE id = 20")
            )

    async def test_a_date_is_stored_and_read_back(self, engine, database_url):
        from database.listed_since import ListedSinceRepository

        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://"), poolclass=NullPool
        )
        factory = async_sessionmaker(async_engine, expire_on_commit=False)
        dates, query = ListedSinceRepository(factory), QueryService(session_factory=factory)
        try:
            stored = await dates.store("AAPL", date(2024, 1, 9), exchange="NASDAQ")
            assert (stored.listed_since, stored.source) == (date(2024, 1, 9), "manual")
            refused = await dates.store("AAPL", date(2020, 1, 1), exchange="NASDAQ", source="sec")
            assert refused.listed_since == date(2024, 1, 9)

            since = await query.get_listed_since("AAPL", exchange="NASDAQ")
            assert since == date(2024, 1, 9)
            bars = await query.get_history("AAPL", start_date=since, exchange="NASDAQ")
            every = await query.get_history("AAPL", exchange="NASDAQ")
            assert bars and min(session_date(bar["time"]) for bar in bars) >= since
            assert len(every) > len(bars)  # no bar was deleted
        finally:
            await dates.store("AAPL", None, exchange="NASDAQ")
            await async_engine.dispose()


class TestEventCalendarOnPostgres:
    """Migration 035 and the reader of ``/calendar``, on PostgreSQL."""

    COLUMNS = (
        "next_earnings_start",
        "next_earnings_end",
        "next_earnings_estimated",
        "event_dates_read_at",
    )

    def _columns(self, engine):
        with engine.connect() as connection:
            return set(
                connection.execute(
                    text("""
                        SELECT column_name FROM information_schema.columns
                        WHERE table_name = 'fundamentals_highlights'
                    """)
                ).scalars()
            )

    async def test_the_events_are_read_by_date(self, engine, database_url):
        from database.event_calendar import EventCalendarRepository, EventType

        async_engine = create_async_engine(
            database_url.replace("postgresql://", "postgresql+asyncpg://"), poolclass=NullPool
        )
        calendar = EventCalendarRepository(async_sessionmaker(async_engine, expire_on_commit=False))
        window = {"start": date(2030, 1, 1), "end": date(2030, 1, 31), "today": date(2030, 1, 1)}
        try:
            with engine.begin() as connection:
                connection.execute(
                    text("""
                        INSERT INTO fundamentals_highlights
                            (id, asset_id, fetched_at, source, dividend_ex_date,
                             next_earnings_start, next_earnings_end, next_earnings_estimated,
                             event_dates_read_at)
                        VALUES
                            (9351, 1, '2039-12-01', 'yfinance', '2030-01-09', NULL, NULL, NULL,
                             '2029-12-01'),
                            (9352, 2, '2038-12-01', 'yfinance', '2030-01-02', NULL, NULL, NULL,
                             '2029-12-01'),
                            (9353, 2, '2039-12-01', 'yfinance', '2029-11-12', '2029-12-30',
                             '2030-01-03', true, '2029-12-01')
                    """)
                )
            every = await calendar.read(**window)
            assert [(event.type, event.date) for event in every.events] == [
                (EventType.EARNINGS, date(2029, 12, 30)),
                (EventType.EX_DIVIDEND, date(2030, 1, 9)),
            ]
            assert every.events[0].estimated is True
            assert every.events[1].ticker == "VWRA"  # its primary listing

            asked = await calendar.read(**window, tickers=["AAPL", "NOPE"])
            assert [event.ticker for event in asked.events] == ["AAPL"]
            assert [(item.ticker, item.reason.value) for item in asked.missing] == [
                ("NOPE", "unknown_ticker"),
                ("AAPL", "past"),
            ]
        finally:
            with engine.begin() as connection:
                connection.execute(
                    text("DELETE FROM fundamentals_highlights WHERE id IN (9351, 9352, 9353)")
                )
            await async_engine.dispose()

    def test_the_downgrade_drops_the_columns_and_the_upgrade_adds_them(self, engine, database_url):
        assert set(self.COLUMNS) <= self._columns(engine)
        _alembic(database_url, "downgrade", "034")
        try:
            assert not set(self.COLUMNS) & self._columns(engine)
        finally:
            _alembic(database_url, "upgrade", "head")
        assert set(self.COLUMNS) <= self._columns(engine)
