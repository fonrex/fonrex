"""A stored price series stays on one adjustment basis.

Yahoo adjusts a whole history again after each split and each dividend. The
ingestion used to store Yahoo's dividend-adjusted prices in ``close`` and
``adj_close``, then add new bars to them: after a dividend or a split the new
bars and the stored ones were adjusted on two bases, and a false return appeared
where they met (about minus the dividend yield, -75 % after a 4-for-1 split).

These tests guard the fix: the traded close and the adjusted close are stored
separately, and a series whose stored bars no longer match the source is fetched
again in one piece.
"""

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
import yfinance as yf
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.price_series import session_date, session_timestamp
from historical.adjustment import (
    ADJUSTMENT_SCHEME,
    OVERLAP_SESSIONS,
    UNADJUSTED_OVERLAP_SESSIONS,
    adjustment_changed,
    record_series_scheme,
)
from historical.ingestion_service import HistoricalIngestionService
from historical.normalization import normalize_bars
from historical.providers import HistoricalMarketDataFetcher
from historical.yahoo_symbols import SymbolResolution
from models import Asset, AssetListing, Base, PriceEOD, PriceSeriesAdjustment

LISTING, ASSET = 20, 2
SESSIONS = list(pd.bdate_range("2024-01-02", "2024-07-31").date)  # 152 sessions


# ── the source ────────────────────────────────────────────────────────────────
class TestYahooBars:
    def _fetch(self, history):
        with patch("historical.providers.yf.Ticker") as ticker:
            ticker.return_value.history.return_value = history
            result = HistoricalMarketDataFetcher()._fetch_yfinance_sync(
                "AIR.PA", "1D", date(2024, 1, 1), date(2024, 1, 31)
            )
        return ticker.return_value.history, result["bars"]

    def test_traded_close_and_adjusted_close_are_kept_apart(self):
        history = pd.DataFrame(
            {
                "Open": [100.0],
                "High": [101.0],
                "Low": [99.0],
                "Close": [100.5],
                "Adj Close": [98.25],
                "Volume": [10],
            },
            index=pd.DatetimeIndex(["2024-01-08"]).tz_localize("Europe/Paris"),
        )
        call, bars = self._fetch(history)

        assert call.call_args.kwargs["auto_adjust"] is False
        assert (bars[0]["close"], bars[0]["adj_close"]) == (100.5, 98.25)

    def test_close_stands_in_for_a_missing_adjusted_close(self):
        history = pd.DataFrame(
            {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.5], "Volume": [1]},
            index=pd.DatetimeIndex(["2024-01-08"]),
        )
        _, bars = self._fetch(history)
        assert bars[0]["adj_close"] == 1.5

    def _actions(self, **columns):
        days = pd.DatetimeIndex(["2024-01-08", "2024-01-09", "2024-01-10"])
        prices = {name: [100.0] * 3 for name in ("Open", "High", "Low", "Close", "Adj Close")}
        history = pd.DataFrame({**prices, "Volume": [1] * 3, **columns}, index=days)
        call, bars = self._fetch(history)
        assert call.call_count == 1  # the dividends come with the prices
        return [(bar["dividend"], bar["split_ratio"]) for bar in bars]

    def test_dividends_and_splits_are_kept_on_their_session(self):
        nan = float("nan")
        assert self._actions(
            **{"Dividends": [0.0, 0.24, nan], "Stock Splits": [4.0, 0.0, nan]}
        ) == [(0.0, 4.0), (0.24, 0.0), (0.0, 0.0)]

    def test_dividends_yahoo_does_not_give_are_unknown_never_zero(self):
        assert self._actions() == [(None, None)] * 3

    def test_a_dividend_in_another_currency_than_the_prices_is_unknown(self, caplog):
        """The real yfinance on a Yahoo answer: it drops the currency of the dividends."""
        days = [1704700800 + 86400 * day for day in range(3)]  # 2024-01-08 08:00 UTC
        prices = {name: [100.0] * 3 for name in ("open", "high", "low", "close")}
        chart = {
            "meta": {
                "currency": "EUR",
                "exchangeTimezoneName": "Europe/Paris",
                "instrumentType": "EQUITY",
                "priceHint": 2,
                "validRanges": ["1d", "max"],
                "regularMarketTime": days[-1],
            },
            "timestamp": days,
            "events": {
                "dividends": {
                    str(days[0]): {"amount": 0.5, "date": days[0], "currency": "USD"},
                    str(days[2]): {"amount": 0.4, "date": days[2], "currency": "EUR"},
                }
            },
            "indicators": {
                "quote": [{**prices, "volume": [1] * 3}],
                "adjclose": [{"adjclose": [100.0] * 3}],
            },
        }
        answer = MagicMock(status_code=200, text="")
        answer.json.return_value = {"chart": {"result": [chart], "error": None}}
        source = yf.Ticker("AIR.PA")
        source._tz = "Europe/Paris"
        source._data = MagicMock()
        source._data.get.return_value = source._data.cache_get.return_value = answer
        with patch("historical.providers.yf.Ticker", return_value=source):
            result = HistoricalMarketDataFetcher()._fetch_yfinance_sync(
                "AIR.PA", "1D", date(2024, 1, 1), date(2024, 1, 31)
            )

        assert [bar["dividend"] for bar in result["bars"]] == [None, 0.0, 0.4]
        assert "AIR.PA, 2024-01-08: dividend of 0.5 USD left unknown" in caplog.text
        requests = source._data.get.call_count + source._data.cache_get.call_count
        assert requests == 1  # no request for the currency

    def test_tradingview_bar_has_no_adjusted_close(self):
        opening = 1704724200  # 2024-01-08 14:30 UTC
        message = (
            '~m~1~m~{"m":"timescale_update","p":["cs",{"sds_1":{"s":'
            f'[{{"i":0,"v":[{opening},1.0,2.0,0.5,1.5,10]}}]}}}}]}}'
        )
        bars: list[dict] = []
        HistoricalMarketDataFetcher._append_tradingview_bars(
            message, date(2024, 1, 1), date(2024, 1, 31), bars
        )
        assert bars[0]["close"] == 1.5
        assert bars[0]["adj_close"] is None
        assert bars[0]["dividend"] is None
        assert bars[0]["split_ratio"] is None

    def test_normalization_keeps_the_adjusted_close_or_none(self):
        bars = [
            {**_raw(SESSIONS[0], 10.0), "adj_close": 9.5},
            {**_raw(SESSIONS[1], 10.0), "adj_close": float("nan")},
            {key: value for key, value in _raw(SESSIONS[2], 10.0).items() if key != "adj_close"},
        ]
        normalized = normalize_bars(bars, ASSET, LISTING, "1D")
        assert [bar["adj_close"] for bar in normalized] == [9.5, None, None]


# ── the comparison ────────────────────────────────────────────────────────────
class TestCorporateActionsAreNormalized:
    def _normalize(self, resolution="1D", **actions):
        bar = {
            "timestamp": session_timestamp(date(2024, 1, 8)),
            **{name: 100.0 for name in ("open", "high", "low", "close")},
            "volume": 1,
            **actions,
        }
        kept = normalize_bars([bar], ASSET, LISTING, resolution)[0]
        return kept["dividend"], kept["split_ratio"]

    def test_values_zero_and_unknown_stay_apart(self):
        assert self._normalize(dividend=0.24, split_ratio=0.1) == (0.24, 0.1)
        assert self._normalize(dividend=0.0, split_ratio=0.0) == (0.0, 0.0)
        assert self._normalize(dividend=None, split_ratio=float("nan")) == (None, None)
        assert self._normalize() == (None, None)

    @pytest.mark.parametrize("dividend", [-0.5, 100.01])
    def test_an_impossible_dividend_is_unknown_and_logged(self, dividend, caplog):
        assert self._normalize(dividend=dividend, split_ratio=0.0) == (None, 0.0)
        assert f"Listing {LISTING}, 2024-01-08: dividend of {dividend} refused" in caplog.text

    def test_a_negative_split_is_unknown_and_logged(self, caplog):
        assert self._normalize(dividend=0.0, split_ratio=-2.0) == (0.0, None)
        assert f"Listing {LISTING}, 2024-01-08: split ratio of -2.0 refused" in caplog.text

    @pytest.mark.parametrize("resolution", ["1W", "1M"])
    def test_a_weekly_or_monthly_bar_carries_none(self, resolution):
        assert self._normalize(resolution, dividend=0.24, split_ratio=4.0) == (None, None)


class TestSessionsWithoutAPrice:
    def _normalize(self, *sessions, resolution="1D"):
        bars = [
            {
                **_raw(SESSIONS[index], close),
                "dividend": dividend,
                "split_ratio": ratio,
            }
            for index, (close, dividend, ratio) in enumerate(sessions)
        ]
        kept = normalize_bars(bars, ASSET, LISTING, resolution)
        return [(session_date(bar["time"]), bar["dividend"], bar["split_ratio"]) for bar in kept]

    def test_their_dividend_and_split_go_to_the_next_bar(self):
        nan = float("nan")
        assert self._normalize(
            (100.0, 0.0, 0.0), (nan, 0.35, 0.0), (nan, 0.0, 2.0), (50.0, 0.1, 0.0), (50.0, 0.0, 0.0)
        ) == [
            (SESSIONS[0], 0.0, 0.0),
            (SESSIONS[3], pytest.approx(0.45), 2.0),
            (SESSIONS[4], 0.0, 0.0),
        ]

    def test_without_a_later_bar_it_is_said(self, caplog):
        assert self._normalize((100.0, 0.0, 0.0), (float("nan"), 0.35, 0.0)) == [
            (SESSIONS[0], 0.0, 0.0)
        ]
        assert f"dividend 0.35 and split 0.0 of {SESSIONS[1]} not stored yet" in caplog.text

    def test_a_weekly_bar_receives_nothing(self):
        sessions = (float("nan"), 0.35, 0.0), (100.0, 0.0, 0.0)
        assert self._normalize(*sessions, resolution="1W") == [(SESSIONS[1], None, None)]


class TestAdjustmentChanged:
    STORED = [{"time": session_timestamp(SESSIONS[0]), "close": 100.0, "adj_close": 95.0}]

    def _fresh(self, close, adj_close):
        return [{"time": session_timestamp(SESSIONS[0]), "close": close, "adj_close": adj_close}]

    def test_same_prices_are_no_change(self):
        assert not adjustment_changed(self.STORED, self._fresh(100.0, 95.0))
        assert not adjustment_changed(self.STORED, self._fresh(100.000001, 95.000001))

    def test_a_split_changes_the_close(self):
        assert adjustment_changed(self.STORED, self._fresh(25.0, 23.75))

    def test_a_dividend_changes_the_adjusted_close_only(self):
        assert adjustment_changed(self.STORED, self._fresh(100.0, 94.5))

    def test_sessions_on_one_side_only_are_not_compared(self):
        other_day = [{"time": session_timestamp(SESSIONS[1]), "close": 1.0, "adj_close": 1.0}]
        assert not adjustment_changed(self.STORED, other_day)

    def test_a_source_without_adjusted_close_is_compared_on_the_close(self):
        assert not adjustment_changed(self.STORED, self._fresh(100.0, None))

    def test_a_stored_bar_without_adjusted_close_is_fetched_again_once_one_is_known(self):
        tradingview = [{"time": session_timestamp(SESSIONS[0]), "close": 100.0, "adj_close": None}]
        assert adjustment_changed(tradingview, self._fresh(100.0, 95.0))

    @pytest.mark.parametrize("action", ["dividend", "split_ratio"])
    @pytest.mark.parametrize(
        ("stored", "fetched", "changed"),
        [
            (0.0, 0.5, True),  # published late
            (0.5, 0.0, True),  # withdrawn
            (0.5, 0.6, True),  # corrected
            (0.5, 0.500001, False),
            (0.0, 0.0, False),
            (None, 0.5, False),  # unknown is never a change
            (0.5, None, False),
        ],
    )
    def test_a_dividend_or_split_is_compared_when_both_sides_know_it(
        self, action, stored, fetched, changed
    ):
        before = [{**self.STORED[0], action: stored}]
        after = [{**self.STORED[0], action: fetched}]
        assert adjustment_changed(before, after) is changed


# ── the ingestion ─────────────────────────────────────────────────────────────
def _raw(day: date, close: float, adj_close: float | None = None) -> dict:
    return {
        "timestamp": session_timestamp(day),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "adj_close": close if adj_close is None else adj_close,
        "volume": 100,
        "source": "yfinance",
    }


class Market:
    """What the source answers: one price per session, adjusted as of today."""

    def __init__(self):
        self.close = {day: 100.0 + index for index, day in enumerate(SESSIONS)}
        self.factor = dict.fromkeys(SESSIONS, 1.0)  # dividend adjustment of adj_close
        self.dividends = dict.fromkeys(SESSIONS, 0.0)  # per share, on the ex-date
        self.splits = dict.fromkeys(SESSIONS, 0.0)
        self.calls: list[tuple[date, date]] = []
        self.down = False

    def dividend(self, ex_date: date, ratio: float):
        self.dividends[ex_date] = round(self.close[ex_date] * (1 - ratio), 6)
        for day in SESSIONS:
            if day < ex_date:
                self.factor[day] *= ratio

    def split(self, day_of_split: date, ratio: int):
        for day in SESSIONS:
            if day < day_of_split:
                self.close[day] /= ratio
                self.dividends[day] /= ratio
        self.splits[day_of_split] = float(ratio)

    async def fetch(self, ticker, resolution, source, start, end, **kwargs):
        self.calls.append((start, end))
        if self.down:
            return {"bars": [], "source_used": "yfinance", "error": "Yahoo is down"}
        bars = [
            {
                **_raw(
                    day, round(self.close[day], 6), round(self.close[day] * self.factor[day], 6)
                ),
                "dividend": self.dividends[day],
                "split_ratio": self.splits[day],
            }
            for day in SESSIONS
            if start <= day <= end
        ]
        return {"bars": bars, "source_used": "yfinance", "symbol": "AIR.PA"}


@pytest.fixture
def factory():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    session.add(Asset(id=ASSET, ticker="AIR", name="Airbus", isin="NL0000235190"))
    session.add(
        AssetListing(id=LISTING, asset_id=ASSET, ticker="AIR.PA", exchange="XPAR", currency="EUR")
    )
    session.commit()
    session.close()
    yield session_factory
    engine.dispose()


@pytest.fixture
def market():
    return Market()


@pytest.fixture
def ingestion(factory, market):
    database = MagicMock()
    database.get_session.side_effect = factory

    async def history_range(ticker, resolution, currency=None, exchange=None, isin=None):
        session = factory()
        days = [session_date(row[0]) for row in session.execute(select(PriceEOD.timestamp))]
        session.close()
        if not days:
            return {"min_date": None, "max_date": None, "count": 0}
        return {"min_date": min(days), "max_date": max(days), "count": len(days)}

    query = MagicMock()
    query.get_history_range = AsyncMock(side_effect=history_range)
    symbols = MagicMock()
    symbols.resolve = AsyncMock(return_value=SymbolResolution("AIR.PA", origin="manual"))
    service = HistoricalIngestionService(
        db_service=database, query_service=query, symbol_resolver=symbols
    )
    service._fetch_with_fallback = market.fetch
    service._log_ingest = AsyncMock()
    return service


def _ingest(service, last: date, **kwargs):
    return asyncio.run(
        service.ingest("AIR.PA", from_date=kwargs.pop("first", SESSIONS[0]), to_date=last, **kwargs)
    )


def _stored(factory) -> dict[date, tuple[float, float]]:
    session = factory()
    rows = session.execute(
        select(PriceEOD.timestamp, PriceEOD.close, PriceEOD.adj_close).order_by(PriceEOD.timestamp)
    ).all()
    session.close()
    return {session_date(time): (close, adj) for time, close, adj in rows}


def _actions(factory) -> dict[date, tuple[float | None, float | None]]:
    session = factory()
    rows = session.execute(
        select(PriceEOD.timestamp, PriceEOD.dividend, PriceEOD.split_ratio)
    ).all()
    session.close()
    return {session_date(time): (dividend, ratio) for time, dividend, ratio in rows}


def _scheme(factory):
    session = factory()
    row = session.get(PriceSeriesAdjustment, (LISTING, "1D"))
    session.close()
    return row.scheme if row else None


class TestIngestionKeepsOneBasis:
    def test_first_ingestion_records_the_scheme_of_the_series(self, ingestion, factory, market):
        result = _ingest(ingestion, SESSIONS[29])

        assert result.status == "success"
        assert len(_stored(factory)) == 30
        assert _scheme(factory) == ADJUSTMENT_SCHEME
        assert market.calls == [(SESSIONS[0], SESSIONS[29])]

    def test_completing_an_unchanged_series_writes_only_the_new_sessions(
        self, ingestion, factory, market
    ):
        market.dividend(SESSIONS[60], 0.98)
        _ingest(ingestion, SESSIONS[99])
        ingestion._upsert_prices_eod = AsyncMock(wraps=ingestion._upsert_prices_eod)

        result = _ingest(ingestion, SESSIONS[109])

        # The last stored bars were fetched again to be compared (and the one before
        # them, for what its next session may carry), not rewritten.
        assert market.calls[1:] == [(SESSIONS[99 - OVERLAP_SESSIONS], SESSIONS[109])]
        assert result.records_added == 10
        assert result.note is None
        assert ingestion._upsert_prices_eod.await_args.kwargs == {"replace": False}
        assert len(_stored(factory)) == 110

    def test_a_dividend_since_the_last_ingestion_fetches_the_whole_series_again(
        self, ingestion, factory, market
    ):
        _ingest(ingestion, SESSIONS[29])
        market.dividend(SESSIONS[35], 0.98)  # a 2 % dividend paid after the ingestion

        result = _ingest(ingestion, SESSIONS[39])

        assert result.status == "success"
        assert "Whole history fetched again" in result.note
        assert market.calls[-1] == (SESSIONS[0], SESSIONS[39])
        stored = _stored(factory)
        # Every stored bar is adjusted as the source adjusts it today...
        for day in SESSIONS[:40]:
            assert stored[day][1] == pytest.approx(market.close[day] * market.factor[day])
        # ... so no false return where the old and the new bars meet (30th to 31st).
        junction = stored[SESSIONS[30]][1] / stored[SESSIONS[29]][1] - 1
        assert junction == pytest.approx(130 / 129 - 1)  # the market move, nothing else

    @pytest.mark.parametrize("after", range(9))
    def test_a_dividend_published_late_is_stored(self, ingestion, factory, market, after):
        ex_date = SESSIONS[29 - after]
        _ingest(ingestion, SESSIONS[29])  # Yahoo does not know the dividend yet
        market.dividend(ex_date, 0.98)  # it publishes it `after` sessions later

        result = _ingest(ingestion, SESSIONS[31])

        assert "split or dividend" in result.note
        assert _actions(factory)[ex_date][0] == market.dividends[ex_date]
        stored = _stored(factory)
        for day in SESSIONS[:32]:
            assert stored[day][1] == pytest.approx(market.close[day] * market.factor[day])

    @pytest.mark.parametrize("after", range(9))
    def test_a_split_published_late_is_stored(self, ingestion, factory, market, after):
        split_day = SESSIONS[29 - after]
        _ingest(ingestion, SESSIONS[29])
        market.split(split_day, 4)

        result = _ingest(ingestion, SESSIONS[31])

        assert "split or dividend" in result.note
        assert _actions(factory)[split_day][1] == 4.0
        stored = _stored(factory)
        for day in SESSIONS[:32]:
            assert stored[day][0] == pytest.approx(market.close[day])

    @pytest.mark.parametrize("action", ["dividend", "split"])
    def test_an_action_on_the_oldest_compared_bar_is_found(
        self, ingestion, factory, market, action
    ):
        """Every compared price is the same on both sides: only the action tells."""
        oldest = SESSIONS[100 - OVERLAP_SESSIONS]
        _ingest(ingestion, SESSIONS[99])
        if action == "dividend":
            market.dividend(oldest, 0.98)
        else:
            market.split(oldest, 4)

        result = _ingest(ingestion, SESSIONS[101])

        assert "split or dividend" in result.note
        assert _actions(factory)[oldest] == (market.dividends[oldest], market.splits[oldest])
        assert _stored(factory)[SESSIONS[0]] == (
            pytest.approx(market.close[SESSIONS[0]]),
            pytest.approx(market.close[SESSIONS[0]] * market.factor[SESSIONS[0]]),
        )

    def test_a_dividend_carried_to_the_oldest_compared_bar_is_no_change(
        self, ingestion, factory, market
    ):
        """Its session has no price: it is stored on the next bar, the oldest compared."""
        oldest = 100 - OVERLAP_SESSIONS
        market.dividend(SESSIONS[oldest - 1], 0.98)
        paid = market.dividends[SESSIONS[oldest - 1]]
        market.close[SESSIONS[oldest - 1]] = float("nan")
        _ingest(ingestion, SESSIONS[99])
        assert _actions(factory)[SESSIONS[oldest]][0] == paid

        result = _ingest(ingestion, SESSIONS[101])

        assert (result.note, result.records_added) == (None, 2)
        assert _actions(factory)[SESSIONS[oldest]][0] == paid

    def test_a_split_since_the_last_ingestion_leaves_no_false_drop(
        self, ingestion, factory, market
    ):
        _ingest(ingestion, SESSIONS[29])
        market.split(SESSIONS[35], 4)

        result = _ingest(ingestion, SESSIONS[39])

        assert "split or dividend" in result.note
        stored = _stored(factory)
        assert stored[SESSIONS[0]][0] == pytest.approx(market.close[SESSIONS[0]])
        # Before the fix the series fell by 75 % between the 30th and the 31st session.
        moves = [
            stored[after][0] / stored[before][0] - 1
            for before, after in zip(SESSIONS[:39], SESSIONS[1:40], strict=False)
            if after != SESSIONS[35]
        ]
        assert max(abs(move) for move in moves) < 0.05

    def test_a_series_stored_before_the_scheme_is_fetched_again_in_full(
        self, ingestion, factory, market
    ):
        # As stored before the fix: the dividend-adjusted price as close, no scheme.
        session = factory()
        legacy = normalize_bars(
            [_raw(day, 90.0 + i, 90.0 + i) for i, day in enumerate(SESSIONS[:30])],
            ASSET,
            LISTING,
            "1D",
        )
        ingestion._upsert_prices_eod_sync(legacy)
        session.close()

        result = _ingest(ingestion, SESSIONS[39])

        assert "stored before the adjustment scheme was recorded" in result.note
        assert market.calls == [(SESSIONS[0], SESSIONS[39])]
        assert _stored(factory)[SESSIONS[0]][0] == market.close[SESSIONS[0]]
        assert _scheme(factory) == ADJUSTMENT_SCHEME

    def test_a_split_rewrites_the_past_dividends_with_the_past_closes(
        self, ingestion, factory, market
    ):
        market.dividend(SESSIONS[10], 0.98)
        _ingest(ingestion, SESSIONS[29])
        assert _actions(factory)[SESSIONS[10]] == (pytest.approx(2.2), 0.0)
        assert _actions(factory)[SESSIONS[11]] == (0.0, 0.0)

        market.split(SESSIONS[35], 4)
        _ingest(ingestion, SESSIONS[39])

        actions = _actions(factory)
        assert actions[SESSIONS[10]] == (pytest.approx(0.55), 0.0)
        assert _stored(factory)[SESSIONS[10]][0] == pytest.approx(110 / 4)
        assert actions[SESSIONS[35]] == (0.0, 4.0)

    def test_a_series_of_the_former_scheme_gets_its_dividends_at_its_next_ingestion(
        self, ingestion, factory, market
    ):
        # Stored before migration 032: right prices, dividends unknown.
        market.dividend(SESSIONS[10], 0.98)
        session = factory()
        ingestion._upsert_prices_eod_sync(
            normalize_bars(
                [_raw(day, market.close[day]) for day in SESSIONS[:30]], ASSET, LISTING, "1D"
            )
        )
        session.add(
            PriceSeriesAdjustment(
                asset_listing_id=LISTING,
                resolution="1D",
                scheme="close:splits;adj_close:splits+dividends",
                fetched_at=session_timestamp(SESSIONS[29]),
            )
        )
        session.commit()
        session.close()
        assert set(_actions(factory).values()) == {(None, None)}

        result = _ingest(ingestion, SESSIONS[39])

        assert "stored with an earlier adjustment scheme" in result.note
        assert market.calls == [(SESSIONS[0], SESSIONS[39])]  # one request, the whole history
        actions = _actions(factory)
        assert actions.pop(SESSIONS[10]) == (pytest.approx(2.2), 0.0)
        assert set(actions.values()) == {(0.0, 0.0)}
        assert _scheme(factory) == ADJUSTMENT_SCHEME

    @pytest.fixture
    def former_series(self, ingestion, factory, market):
        """Thirty sessions stored before migration 032, dividends unknown."""
        market.dividend(SESSIONS[10], 0.98)
        ingestion._upsert_prices_eod_sync(
            normalize_bars(
                [
                    _raw(day, market.close[day], market.close[day] * market.factor[day])
                    for day in SESSIONS[:30]
                ],
                ASSET,
                LISTING,
                "1D",
            )
        )
        session = factory()
        session.add(
            PriceSeriesAdjustment(
                asset_listing_id=LISTING,
                resolution="1D",
                scheme=self.FORMER,
                fetched_at=session_timestamp(SESSIONS[29]),
            )
        )
        session.commit()
        session.close()
        return _stored(factory)

    FORMER = "close:splits;adj_close:splits+dividends"

    @staticmethod
    def _tradingview(market, shift=0.0):
        """Yahoo refuses: the bars come from TradingView, without adjusted close."""

        async def fetch(*args, **kwargs):
            answer = await market.fetch(*args, **kwargs)
            unknown = {"adj_close": None, "dividend": None, "split_ratio": None}
            bars = [{**bar, **unknown, "source": "tradingview"} for bar in answer["bars"]]
            for bar in bars:
                for name in ("open", "high", "low", "close"):
                    bar[name] += shift
            return {**answer, "bars": bars, "source_used": "tradingview"}

        return fetch

    def test_tradingview_never_replaces_the_stored_yahoo_bars_of_a_former_scheme(
        self, ingestion, factory, market, former_series
    ):
        ingestion._fetch_with_fallback = self._tradingview(market)

        result = _ingest(ingestion, SESSIONS[39])

        assert (result.status, result.records_added) == ("success", 10)
        stored = _stored(factory)
        assert {day: stored[day] for day in SESSIONS[:30]} == former_series
        assert stored[SESSIONS[39]] == (market.close[SESSIONS[39]], None)
        assert _scheme(factory) == self.FORMER

        # Yahoo answers again: the whole series gets its dividends.
        ingestion._fetch_with_fallback = market.fetch
        _ingest(ingestion, SESSIONS[49])
        assert _actions(factory)[SESSIONS[10]] == (pytest.approx(2.2), 0.0)
        assert all(adjusted is not None for _, adjusted in _stored(factory).values())
        assert _scheme(factory) == ADJUSTMENT_SCHEME

    @pytest.mark.parametrize("moved", [None, 60, 99 - UNADJUSTED_OVERLAP_SESSIONS])
    def test_tradingview_completes_a_yahoo_series_without_a_full_fetch(
        self, ingestion, factory, market, moved
    ):
        """It has no adjusted close nor dividend to give: a close it quotes otherwise
        weeks ago must not make its bars replace the whole Yahoo history."""
        market.dividend(SESSIONS[70], 0.98)
        _ingest(ingestion, SESSIONS[99])
        before = _stored(factory)
        if moved is not None:
            market.close[SESSIONS[moved]] *= 1.001
        ingestion._fetch_with_fallback = self._tradingview(market)

        result = _ingest(ingestion, SESSIONS[109])

        assert (result.note, result.records_added) == (None, 10)
        assert len(market.calls) == 2
        stored = _stored(factory)
        assert {day: stored[day] for day in SESSIONS[:100]} == before
        assert _actions(factory)[SESSIONS[70]][0] == market.dividends[SESSIONS[70]]

    def test_tradingview_adds_older_sessions_without_a_full_fetch(self, ingestion, factory, market):
        """The bars nearest to the older sessions are the first stored ones."""
        _ingest(ingestion, SESSIONS[129], first=SESSIONS[30])
        before = _stored(factory)
        market.close[SESSIONS[30 + UNADJUSTED_OVERLAP_SESSIONS]] *= 1.001
        ingestion._fetch_with_fallback = self._tradingview(market)

        with patch("historical.ingestion_service.date") as clock:
            clock.today.return_value = SESSIONS[129] + timedelta(days=1)
            result = _ingest(ingestion, SESSIONS[129], first=SESSIONS[10])

        assert (result.note, result.records_added) == (None, 20)
        assert len(market.calls) == 2
        stored = _stored(factory)
        assert {day: stored[day] for day in SESSIONS[30:130]} == before

    def test_tradingview_with_other_closes_writes_nothing_on_a_former_scheme(
        self, ingestion, factory, market, former_series
    ):
        ingestion._fetch_with_fallback = self._tradingview(market, shift=1.0)

        result = _ingest(ingestion, SESSIONS[39])

        assert result.status == "failed"
        assert "does not match tradingview" in result.error
        assert _stored(factory) == former_series

    @pytest.mark.parametrize("cause", ["quote", "split"])
    def test_tradingview_with_other_closes_never_replaces_a_yahoo_series(
        self, ingestion, factory, market, cause
    ):
        market.dividend(SESSIONS[10], 0.98)
        _ingest(ingestion, SESSIONS[29])
        before, actions = _stored(factory), _actions(factory)
        if cause == "split":
            market.split(SESSIONS[35], 4)
        shift = 0.05 if cause == "quote" else 0.0
        ingestion._fetch_with_fallback = self._tradingview(market, shift=shift)

        result = _ingest(ingestion, SESSIONS[39])

        assert result.status == "failed"
        assert "does not match tradingview" in result.error
        assert "nothing was written" in result.error
        assert (_stored(factory), _actions(factory)) == (before, actions)

        # Yahoo answers again: the series is completed, on one basis.
        ingestion._fetch_with_fallback = market.fetch
        assert _ingest(ingestion, SESSIONS[39]).status == "success"
        stored = _stored(factory)
        for day in SESSIONS[:40]:
            assert stored[day] == (
                pytest.approx(market.close[day]),
                pytest.approx(market.close[day] * market.factor[day]),
            )

    @pytest.mark.parametrize("first_source", ["yfinance", "tradingview"])
    def test_the_source_of_the_full_fetch_decides_whether_it_replaces(
        self, ingestion, factory, market, first_source
    ):
        """Each request may fall back on its own: Yahoo then TradingView, or the reverse."""
        _ingest(ingestion, SESSIONS[29])
        before = _stored(factory)
        market.split(SESSIONS[35], 4)
        sources = [market.fetch, self._tradingview(market)]
        if first_source == "tradingview":
            sources.reverse()

        async def fetch(*args, **kwargs):
            return await sources.pop(0)(*args, **kwargs)

        ingestion._fetch_with_fallback = fetch

        result = _ingest(ingestion, SESSIONS[39])

        assert not sources  # both requests were made
        if first_source == "yfinance":
            assert result.status == "failed"
            assert "does not match tradingview" in result.error
            assert _stored(factory) == before
        else:
            assert "split or dividend" in result.note
            assert _stored(factory)[SESSIONS[0]] == (25.0, 25.0)

    def test_yahoo_bars_completed_by_tradingview_are_not_replaced_either(
        self, ingestion, factory, market
    ):
        """No compared bar has an adjusted close, but older ones do."""
        _ingest(ingestion, SESSIONS[29])
        ingestion._fetch_with_fallback = self._tradingview(market)
        assert _ingest(ingestion, SESSIONS[39]).records_added == 10
        before = _stored(factory)
        market.split(SESSIONS[45], 4)

        result = _ingest(ingestion, SESSIONS[49])

        assert result.status == "failed"
        assert _stored(factory) == before

    def test_a_tradingview_series_is_fetched_again_in_full_after_a_split(
        self, ingestion, factory, market
    ):
        ingestion._fetch_with_fallback = self._tradingview(market)
        _ingest(ingestion, SESSIONS[29])
        market.split(SESSIONS[35], 4)

        result = _ingest(ingestion, SESSIONS[39])

        assert "split or dividend" in result.note
        assert _stored(factory) == {
            day: (pytest.approx(market.close[day]), None) for day in SESSIONS[:40]
        }

    def test_tradingview_does_not_replace_adjusted_bars_without_a_scheme(
        self, ingestion, factory, market
    ):
        """Their close is adjusted for dividends: they are not completed either."""
        ingestion._upsert_prices_eod_sync(
            normalize_bars(
                [_raw(day, market.close[day]) for day in SESSIONS[:30]], ASSET, LISTING, "1D"
            )
        )
        before = _stored(factory)
        ingestion._fetch_with_fallback = self._tradingview(market)

        result = _ingest(ingestion, SESSIONS[39])

        assert result.status == "failed"
        assert "nothing was written" in result.error
        assert _stored(factory) == before
        assert _scheme(factory) is None

    def test_a_forced_refresh_falling_back_on_tradingview_writes_nothing(
        self, ingestion, factory, market
    ):
        """The closes are the same: the adjusted prices and dividends would be lost."""
        market.dividend(SESSIONS[10], 0.98)
        _ingest(ingestion, SESSIONS[29])
        before, actions = _stored(factory), _actions(factory)
        tradingview = self._tradingview(market)

        async def fallback(*args, **kwargs):
            return {**await tradingview(*args, **kwargs), "note": "Yahoo has no bar for AIR.PA"}

        ingestion._fetch_with_fallback = fallback

        result = _ingest(ingestion, SESSIONS[39], force_refresh=True)

        assert result.status == "failed"
        assert "tradingview gives none to replace them: nothing was written" in result.error
        assert "Yahoo has no bar for AIR.PA" in result.error
        assert (_stored(factory), _actions(factory)) == (before, actions)

    def test_a_forced_refresh_from_tradingview_by_name_replaces_the_series(
        self, ingestion, factory, market
    ):
        _ingest(ingestion, SESSIONS[29])
        ingestion._fetch_with_fallback = self._tradingview(market)

        result = _ingest(ingestion, SESSIONS[29], source="tradingview", force_refresh=True)

        assert "forced refresh" in result.note
        assert {adjusted for _, adjusted in _stored(factory).values()} == {None}

    def test_a_forced_refresh_still_renews_a_tradingview_series(self, ingestion, factory, market):
        ingestion._fetch_with_fallback = self._tradingview(market)
        _ingest(ingestion, SESSIONS[29])

        result = _ingest(ingestion, SESSIONS[39], force_refresh=True)

        assert (result.status, len(_stored(factory))) == ("success", 40)

    def test_an_up_to_date_series_of_a_former_scheme_still_gets_its_dividends(
        self, ingestion, factory, market, former_series
    ):
        with patch("historical.ingestion_service.date") as clock:
            clock.today.return_value = SESSIONS[29]
            only_tradingview = _ingest(ingestion, SESSIONS[29], source="tradingview")
            first = _ingest(ingestion, SESSIONS[29])
            second = _ingest(ingestion, SESSIONS[29])

        assert only_tradingview.status == "up_to_date"  # it has no dividend to give
        assert "stored with an earlier adjustment scheme" in first.note
        assert _actions(factory)[SESSIONS[10]] == (pytest.approx(2.2), 0.0)
        assert second.status == "up_to_date"
        assert len(market.calls) == 1

    @pytest.mark.parametrize("moved", [None, 0])
    def test_tradingview_adds_the_session_of_the_day_to_a_former_scheme(
        self, ingestion, factory, market, former_series, moved
    ):
        """Last stored yesterday: the newest bars are compared, not the oldest ones."""
        if moved is not None:
            market.close[SESSIONS[moved]] *= 1.001
        ingestion._fetch_with_fallback = self._tradingview(market)

        with patch("historical.ingestion_service.date") as clock:
            clock.today.return_value = SESSIONS[30]
            assert SESSIONS[30] - SESSIONS[29] == timedelta(days=1)
            result = _ingest(ingestion, SESSIONS[30])

        assert (result.status, result.records_added) == ("success", 1)
        stored = _stored(factory)
        assert stored.pop(SESSIONS[30]) == (market.close[SESSIONS[30]], None)
        assert stored == former_series

    @pytest.mark.parametrize("forced", [True, False])
    def test_a_full_fetch_without_a_usable_price_says_so(self, ingestion, factory, market, forced):
        _ingest(ingestion, SESSIONS[29])
        before = _stored(factory)
        market.split(SESSIONS[35], 4)

        async def fetch(*args, **kwargs):
            answer = await market.fetch(*args, **kwargs)
            if forced or len(market.calls) == 3:  # the full fetch
                for bar in answer["bars"]:
                    bar["close"] = float("nan")
            return answer

        ingestion._fetch_with_fallback = fetch

        result = _ingest(ingestion, SESSIONS[39], force_refresh=forced)

        assert result.status == "failed"
        assert "No usable price in the answer of yfinance: nothing was written" in result.error
        assert _stored(factory) == before

    def test_nothing_is_written_when_the_series_cannot_be_fetched_again(
        self, ingestion, factory, market
    ):
        _ingest(ingestion, SESSIONS[29])
        before = _stored(factory)
        market.dividend(SESSIONS[35], 0.98)
        fetch = market.fetch

        async def down_after_first_call(*args, **kwargs):
            answer = await fetch(*args, **kwargs)
            market.down = True
            return answer

        ingestion._fetch_with_fallback = down_after_first_call

        result = _ingest(ingestion, SESSIONS[39])

        assert result.status == "failed"
        assert "could not be fetched again: nothing was written" in result.error
        assert "Yahoo is down" in result.error
        assert _stored(factory) == before

    def test_older_sessions_are_checked_against_the_first_stored_bars(
        self, ingestion, factory, market
    ):
        _ingest(ingestion, SESSIONS[129], first=SESSIONS[30])
        today = SESSIONS[129] + timedelta(days=1)

        with patch("historical.ingestion_service.date") as clock:
            clock.today.return_value = today
            result = _ingest(ingestion, SESSIONS[129], first=SESSIONS[10])

        assert market.calls[-1] == (SESSIONS[10], SESSIONS[30 + OVERLAP_SESSIONS - 1])
        assert result.records_added == 20
        assert len(_stored(factory)) == 120

    def test_forced_refresh_fetches_the_stored_range_too(self, ingestion, factory, market):
        _ingest(ingestion, SESSIONS[59])

        result = _ingest(ingestion, SESSIONS[59], first=SESSIONS[40], force_refresh=True)

        assert market.calls[-1] == (SESSIONS[0], SESSIONS[59])
        assert "forced refresh" in result.note
        assert len(_stored(factory)) == 60


def test_recording_the_scheme_twice_keeps_one_row(factory):
    session = factory()
    record_series_scheme(session, LISTING, "1D")
    record_series_scheme(session, LISTING, "1D")
    session.commit()
    assert session.query(PriceSeriesAdjustment).count() == 1
    session.close()
