"""Schemas of the event calendar route (``/calendar``)."""

from __future__ import annotations

import datetime as dt
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from database.event_calendar import EventType, MissingReason


class CalendarEventInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    type: EventType
    date: dt.date = Field(..., description="Ex-dividend date, or first day of the earnings report")
    date_end: dt.date = Field(
        ..., description="Last day the report is expected; equal to `date` when one day is given"
    )
    estimated: Optional[bool] = Field(
        None, description="Whether the source estimates the date; null when it does not say"
    )
    pay_date: Optional[dt.date] = Field(None, description="Payment of the dividend, when known")
    ticker: str
    name: Optional[str] = None
    isin: Optional[str] = None
    exchange: Optional[str] = None
    currency: Optional[str] = None
    source: Optional[str] = None
    read_at: Optional[dt.datetime] = Field(
        None, description="When the date was read from the source; null when not recorded"
    )
    asked_as: List[str] = Field(
        ..., description="Tickers of the request naming this listing; empty without `tickers`"
    )


class MissingDateInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ticker: str = Field(
        ..., description="Ticker of the listing, as in `events`; as asked when it is unknown"
    )
    type: Optional[EventType] = Field(None, description="Null when the ticker itself is unknown")
    reason: MissingReason = Field(
        ...,
        description=(
            "`unknown_ticker`: not in the catalogue; `not_read`: no enrichment has read the date; "
            "`not_published`: the source gives none; `past`: the last date known is over"
        ),
    )
    last_known: Optional[dt.date] = None
    asked_as: List[str] = Field(..., description="Tickers of the request naming this listing")


class CalendarResponse(BaseModel):
    """Upcoming ex-dividend and earnings dates, by date."""

    model_config = ConfigDict(populate_by_name=True)

    start: dt.date = Field(..., alias="from")
    end: dt.date = Field(..., alias="to")
    total: int = Field(..., description="Events in the window, before `limit`")
    events: List[CalendarEventInfo]
    missing: List[MissingDateInfo] = Field(
        ..., description="Dates not known, for the tickers asked by name only"
    )
