"""The price answers give the dividend of a session, and keep "none" and "unknown" apart."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import assets as assets_router
from routers import historical as historical_router
from routers.dependencies import (
    get_cache_service,
    get_ingestion_service,
    get_query_service,
    get_redis_client,
)

# Ex-date, session without dividend, bar of a source that gives none, weekly aggregate
# (no such column).
DIVIDENDS = {5: {"dividend": 0.24}, 6: {"dividend": 0.0}, 7: {"dividend": None}, 8: {}}


@pytest.fixture
def client():
    query = MagicMock()
    query.get_history = AsyncMock(
        return_value=[
            {
                "time": datetime(2024, 2, day, tzinfo=timezone.utc),
                **{name: 100.0 for name in ("open", "high", "low", "close", "adj_close")},
                "volume": 10,
                **dividend,
            }
            for day, dividend in DIVIDENDS.items()
        ]
    )
    query.get_listing = AsyncMock(return_value=None)
    app = FastAPI()
    app.include_router(assets_router.router)
    app.include_router(historical_router.router)
    app.dependency_overrides[get_query_service] = lambda: query
    for dependency in (get_ingestion_service, get_cache_service, get_redis_client):
        app.dependency_overrides[dependency] = lambda: None
    return TestClient(app)


def test_eod_gives_the_dividends_in_json(client):
    bars = client.get("/eod/AAPL?period=1y").json()["data"]
    assert [bar["Dividends"] for bar in bars] == [0.24, 0.0, None, None]


def test_eod_leaves_an_unknown_dividend_empty_in_csv(client):
    header, *lines = client.get("/eod/AAPL?period=1y&fmt=csv").text.splitlines()
    assert header.split(",")[-1] == "Dividends"
    assert [line.split(",")[-1] for line in lines] == ["0.24", "0.0", "", ""]


def test_history_gives_the_dividends(client):
    bars = client.get("/ticker/AAPL/history").json()["data"]
    assert [bar["dividend"] for bar in bars] == [0.24, 0.0, None, None]
