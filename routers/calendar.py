"""HTTP route of the upcoming ex-dividend and earnings dates (``/calendar``)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from database.event_calendar import EventCalendarRepository, EventType
from routers.dependencies import get_event_calendar_repository
from schemas.calendar import CalendarEventInfo, CalendarResponse, MissingDateInfo

router = APIRouter(tags=["Calendar"])

DEFAULT_DAYS = 30
MAX_DAYS = 366
MAX_TICKERS = 50


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _tickers(value: str | None) -> list[str] | None:
    """The tickers asked, once each; ``None`` for the whole catalogue."""
    if value is None:
        return None
    tickers = list(dict.fromkeys(t for item in value.split(",") if (t := item.strip().upper())))
    if not tickers:
        # Never the whole catalogue in the place of an empty list.
        raise HTTPException(status_code=422, detail="tickers holds no ticker")
    if len(tickers) > MAX_TICKERS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_TICKERS} tickers per request")
    return tickers


@router.get("/calendar", response_model=CalendarResponse)
async def get_calendar(
    start: Optional[date] = Query(None, alias="from", description="First day; today by default"),
    end: Optional[date] = Query(
        None, alias="to", description=f"Last day; {DEFAULT_DAYS} days after `from` by default"
    ),
    event_type: Optional[EventType] = Query(
        None, alias="type", description="One type of event; both by default"
    ),
    tickers: Optional[str] = Query(
        None,
        max_length=2000,
        description=f"Tickers separated by commas ({MAX_TICKERS} at most); all by default",
    ),
    limit: int = Query(500, ge=1, le=5000, description="Events returned, the earliest first"),
    calendar: EventCalendarRepository = Depends(get_event_calendar_repository),
) -> CalendarResponse:
    """Upcoming ex-dividend and earnings dates of the catalogue, or of some tickers.

    The dates are those the last enrichment read from Yahoo: `read_at` says when, and
    `estimated` whether the date of a report is an estimate. Nothing is fetched here: a date
    not known is listed in `missing` for the tickers asked by name, never guessed. Not
    cached: an enrichment would leave a cached answer behind.
    """
    today = _today()
    start = start or today
    try:
        end = end or start + timedelta(days=DEFAULT_DAYS)
    except OverflowError as error:
        raise HTTPException(status_code=422, detail="from is out of range") from error
    if end < start:
        raise HTTPException(status_code=422, detail="to is before from")
    if (end - start).days > MAX_DAYS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_DAYS} days per request")

    result = await calendar.read(
        start,
        end,
        types=(event_type,) if event_type else tuple(EventType),
        tickers=_tickers(tickers),
        today=today,
    )
    return CalendarResponse(
        start=start,
        end=end,
        total=len(result.events),
        events=[CalendarEventInfo.model_validate(event) for event in result.events[:limit]],
        missing=[MissingDateInfo.model_validate(item) for item in result.missing],
    )
