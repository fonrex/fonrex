"""HTTP routes for asset identity, listings and EOD prices."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from cache.service import CacheService
from concurrency import run_sync
from database.listed_since import ListedSinceRepository, unknown_listing_date
from database.price_series import session_date
from database.query import QueryService
from database.service import DatabaseService
from historical.ingestion_service import HistoricalIngestionService
from routers.dependencies import (
    get_cache_service,
    get_database_service,
    get_ingestion_service,
    get_listed_since_repository,
    get_query_service,
)
from routers.historical import ISIN_QUERY_PATTERN

router = APIRouter(tags=["Assets"])
ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{10}$")
VALID_PERIODS = {
    "1d",
    "5d",
    "1mo",
    "3mo",
    "6mo",
    "1y",
    "2y",
    "5y",
    "10y",
    "ytd",
    "max",
    "daily",
    "weekly",
    "monthly",
}


@router.get("/assets/by-isin/{isin}")
async def get_asset_by_isin(
    isin: str,
    db: DatabaseService = Depends(get_database_service),
):
    context = await run_sync(db.get_asset_context, isin=isin)
    if not context:
        raise HTTPException(status_code=404, detail=f"ISIN {isin} not found")
    return context["details"]


@router.get("/listings")
async def search_listings(
    ticker: Optional[str] = None,
    isin: Optional[str] = None,
    exchange: Optional[str] = None,
    currency: Optional[str] = None,
    db: DatabaseService = Depends(get_database_service),
):
    if not any((ticker, isin, exchange, currency)):
        raise HTTPException(
            status_code=400,
            detail="At least one filter is required: ticker, isin, exchange or currency",
        )

    listings = await run_sync(
        db.find_listings,
        ticker=ticker,
        isin=isin,
        exchange=exchange,
        currency=currency,
        active_only=True,
    )
    return {
        "count": len(listings),
        "listings": [db._listing_to_dict(listing) for listing in listings],
    }


class ListingDateRequest(BaseModel):
    """The first session of the listing on its exchange; ``null`` forgets it."""

    listed_since: Optional[date]


class ListingDateResponse(BaseModel):
    ticker: str
    isin: Optional[str]
    currency: Optional[str]
    exchange: Optional[str]
    listed_since: Optional[date]
    source: Optional[str]


@router.put("/listings/{ticker}/listed-since", response_model=ListingDateResponse)
async def put_listed_since(
    ticker: str,
    payload: ListingDateRequest,
    currency: Optional[str] = Query(None, max_length=10, description="Currency of the listing"),
    exchange: Optional[str] = Query(None, max_length=50, description="Exchange of the listing"),
    isin: Optional[str] = Query(
        None, pattern=ISIN_QUERY_PATTERN, description="ISIN of the instrument"
    ),
    dates: ListedSinceRepository = Depends(get_listed_since_repository),
    ingestion_service: HistoricalIngestionService = Depends(get_ingestion_service),
):
    """Set by hand the day a listing started on its exchange (its source is ``manual``)."""
    # A day of margin: the session may have opened where the date is already tomorrow's.
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    if payload.listed_since and payload.listed_since > tomorrow:
        raise HTTPException(status_code=422, detail="listed_since is in the future")
    ticker = ticker.strip().upper()
    stored = await dates.store(
        ticker, payload.listed_since, currency=currency, exchange=exchange, isin=isin
    )
    if stored is None:
        raise HTTPException(status_code=404, detail=f"No listing found for {ticker}")
    # The warnings of /risk depend on this day, and AIR may have been asked as AIR.PA.
    for name in sorted({ticker, stored.ticker.upper(), f"{stored.ticker.upper()}.*"}):
        await ingestion_service.invalidate_cache(name)
    return ListingDateResponse(
        ticker=stored.ticker,
        isin=stored.isin,
        currency=stored.currency,
        exchange=stored.exchange,
        listed_since=stored.listed_since,
        source=stored.source,
    )


def _invalid(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"error": "Invalid request", "message": message},
    )


def _validate_eod_request(ticker, period, fmt, order, from_date, to_date, isin=None):
    if not ticker or len(ticker.strip()) == 0 or len(ticker) > 10:
        return _invalid(f"The symbol '{ticker}' is not valid")
    if not ticker.replace("-", "").replace(".", "").isalnum():
        return _invalid(f"The symbol '{ticker}' is not valid")
    if not period and not (from_date and to_date):
        return _invalid("The 'period' parameter is required")
    if period and period not in VALID_PERIODS:
        return _invalid(f"The period '{period}' is not valid")
    if fmt and fmt not in {"json", "csv"}:
        return _invalid(f"The format '{fmt}' is not valid")
    if order not in {"a", "d"}:
        return _invalid("The 'order' parameter must be 'a' or 'd'")
    if bool(from_date) != bool(to_date):
        return _invalid("The 'from' and 'to' parameters must be given together")
    if isin is not None and not ISIN_PATTERN.match(isin.strip().upper()):
        return _invalid(f"The ISIN '{isin}' is not valid (12 characters, e.g. US6516391066)")
    try:
        start = datetime.strptime(from_date, "%Y-%m-%d") if from_date else None
        end = datetime.strptime(to_date, "%Y-%m-%d") if to_date else None
    except ValueError:
        return _invalid("Dates must use the YYYY-MM-DD format")
    if start and end and start > end:
        return _invalid("The 'from' date must be on or before the 'to' date")
    return None


def _period_bounds(period: Optional[str], from_date: Optional[str], to_date: Optional[str]):
    if from_date and to_date:
        return (
            datetime.strptime(from_date, "%Y-%m-%d").date(),
            datetime.strptime(to_date, "%Y-%m-%d").date(),
        )
    today = date.today()
    if period == "ytd":
        return date(today.year, 1, 1), today
    days = {
        "1d": 1,
        "5d": 5,
        "1mo": 30,
        "3mo": 90,
        "6mo": 180,
        "1y": 365,
        "2y": 730,
        "5y": 1825,
        "10y": 3650,
        "max": 7300,
        "daily": 365,
        "weekly": 365,
        "monthly": 730,
    }.get(period, 365)
    return today - timedelta(days=days), today


def _resolution(period: Optional[str]) -> str:
    normalized = (period or "").lower()
    if normalized in {"weekly", "1wk", "1w"}:
        return "1W"
    if normalized == "monthly":
        return "1M"
    return "1D"


def _format_records(rows, descending: bool):
    records = []
    for row in sorted(rows, key=lambda item: item.get("time"), reverse=descending):
        timestamp = row.get("time")
        displayed_date = (
            session_date(timestamp).isoformat()
            if isinstance(timestamp, (date, datetime))
            else str(timestamp)
        )
        close = float(row.get("close") or 0)
        adjusted = row.get("adj_close")
        dividend = row.get("dividend")
        records.append(
            {
                "Date": displayed_date,
                "Open": float(row.get("open") or 0),
                "High": float(row.get("high") or 0),
                "Low": float(row.get("low") or 0),
                "Close": close,
                "Adj Close": float(adjusted) if adjusted is not None else close,
                "Volume": int(row.get("volume") or 0),
                # An unknown dividend stays empty: 0 says there was none.
                "Dividends": float(dividend) if dividend is not None else None,
            }
        )
    return records


def _records_to_csv(records):
    import pandas as pd

    return pd.DataFrame(records).to_csv(index=False)


@router.get("/eod/{ticker}")
async def get_eod(
    ticker: str,
    request: Request,
    period: Optional[str] = Query(None),
    fmt: Optional[str] = Query(None),
    order: str = Query("a"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    currency: Optional[str] = Query(
        None,
        max_length=10,
        description="Currency of the listing, when several listings share the ticker",
    ),
    exchange: Optional[str] = Query(
        None,
        max_length=50,
        description="Exchange of the listing, when several listings share the ticker",
    ),
    isin: Optional[str] = Query(
        None,
        description="ISIN of the instrument, when several instruments share the ticker",
    ),
    since_listing: bool = Query(
        False,
        description="Leave out the bars before the listing started on its exchange "
        "(422 when that day is unknown)",
    ),
    query_service: QueryService = Depends(get_query_service),
    ingestion_service: HistoricalIngestionService = Depends(get_ingestion_service),
    cache: Optional[CacheService] = Depends(get_cache_service),
):
    validation_error = _validate_eod_request(ticker, period, fmt, order, from_date, to_date, isin)
    if validation_error:
        return validation_error

    ticker = ticker.strip().upper()
    isin = isin.strip().upper() if isin else None
    listed_since = None
    if since_listing:
        listed_since = await query_service.get_listed_since(ticker, currency, exchange, isin)
        # Without a listing there is no bar: the usual 404 says it.
        if listed_since is None and await query_service.get_series(
            ticker, currency, exchange, isin
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "error": "Listing date unknown",
                    "message": unknown_listing_date(ticker),
                },
            )
    cache_key = None
    if cache and cache.enabled:
        cache_key = cache.generate_key(
            ticker,
            period,
            cache_type="eod",
            fmt=fmt or "json",
            order=order,
            from_date=from_date,
            to_date=to_date,
            currency=(currency or "").upper(),
            exchange=(exchange or "").upper(),
            isin=isin,
            # The day itself: an answer of before a correction is not served.
            since_listing=listed_since.isoformat() if listed_since else None,
        )
        cached = await run_sync(cache.get, cache_key)
        if cached:
            request.state.cache_hit = True
            request.state.provider_used = "cache"
            if cached.get("media_type") == "text/csv":
                return Response(content=cached["body"], media_type="text/csv")
            return JSONResponse(
                content=cached["body"],
                status_code=cached.get("status_code", 200),
            )

    start_date, end_date = _period_bounds(period, from_date, to_date)
    resolution = _resolution(period)
    if listed_since and end_date < listed_since:
        # Nothing to read, and nothing an ingestion could bring.
        return JSONResponse(
            status_code=404,
            content={
                "error": "No data found",
                "message": f"No data found for {ticker}",
                "reason": f"{ticker} started on its exchange on {listed_since}, after the "
                "requested period",
            },
        )
    first_day = max(start_date, listed_since) if listed_since else start_date
    rows = await query_service.get_history(
        ticker,
        start_date=first_day,
        end_date=end_date,
        interval=resolution,
        currency=currency,
        exchange=exchange,
        isin=isin,
    )
    source = "database"
    ingest_error = None
    if not rows:
        result = await ingestion_service.ingest(
            ticker=ticker,
            resolution=resolution,
            source="auto",
            # Not first_day: the whole period is stored, only the reading leaves bars out.
            from_date=start_date,
            to_date=end_date,
            currency=currency,
            exchange=exchange,
            isin=isin,
        )
        ingest_error = result.error
        if result.status in {"success", "up_to_date"}:
            rows = await query_service.get_history(
                ticker,
                start_date=first_day,
                end_date=end_date,
                interval=resolution,
                currency=currency,
                exchange=exchange,
                isin=isin,
            )
            source = result.source_used or "yfinance"

    if not rows:
        content = {"error": "No data found", "message": f"No data found for {ticker}"}
        if ingest_error:
            # Why nothing could be fetched (e.g. no verified symbol for the listing).
            content["reason"] = ingest_error
        return JSONResponse(status_code=404, content=content)

    records = await run_sync(_format_records, rows, descending=order == "d")
    request.state.cache_hit = False
    request.state.provider_used = source

    if fmt == "csv":
        content = await run_sync(_records_to_csv, records)
        if cache_key and cache and cache.enabled:
            await run_sync(
                cache.set,
                cache_key,
                {"status_code": 200, "media_type": "text/csv", "body": content},
                "eod",
            )
        return Response(content=content, media_type="text/csv")

    # Which instrument and listing the ticker designated, so that the client can check it.
    listing = await query_service.get_listing(ticker, currency, exchange, isin)
    payload = {
        "ticker": ticker,
        "listing": listing,
        "period": period,
        "format": "json",
        "count": len(records),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "data_source": source,
        "data": records,
    }
    if cache_key and cache and cache.enabled:
        await run_sync(
            cache.set,
            cache_key,
            {"status_code": 200, "media_type": "application/json", "body": payload},
            "eod",
        )
    return JSONResponse(content=payload)
