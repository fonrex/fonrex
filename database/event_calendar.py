"""The upcoming ex-dividend and earnings dates of the instruments, read from the database.

The dates are those the last enrichment read from Yahoo (``fundamentals_highlights``).
Nothing is fetched here and no date is guessed: a ticker asked by name whose date is not
known is reported with the reason, never left out silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.price_series import resolve_price_series_async
from models import Asset, AssetListing, FundamentalsHighlights


class EventType(str, Enum):
    EX_DIVIDEND = "ex_dividend"
    EARNINGS = "earnings"


class MissingReason(str, Enum):
    UNKNOWN_TICKER = "unknown_ticker"  # no listing of the catalogue
    NOT_READ = "not_read"  # not enriched since the date is stored
    NOT_PUBLISHED = "not_published"  # read, and Yahoo gave no date
    PAST = "past"  # the last date known is over, the next one is not known


@dataclass(frozen=True)
class CalendarEvent:
    type: EventType
    date: date
    date_end: date
    estimated: bool | None
    pay_date: date | None
    ticker: str
    name: str | None
    isin: str | None
    exchange: str | None
    currency: str | None
    source: str | None
    read_at: datetime | None


@dataclass(frozen=True)
class MissingDate:
    ticker: str
    type: EventType | None
    reason: MissingReason
    last_known: date | None = None


@dataclass(frozen=True)
class EventCalendar:
    events: list[CalendarEvent] = field(default_factory=list)
    missing: list[MissingDate] = field(default_factory=list)


def _latest_highlights():
    """The last row of each instrument: the table does not forbid a second one."""
    rank = (
        func.row_number()
        .over(
            partition_by=FundamentalsHighlights.asset_id,
            order_by=(FundamentalsHighlights.fetched_at.desc(), FundamentalsHighlights.id.desc()),
        )
        .label("rank")
    )
    return select(FundamentalsHighlights.id, rank).subquery()


def _dates_of_listings() -> Select:
    """One row per listing, with the event dates of its instrument (``None``: no row)."""
    latest = _latest_highlights()
    return (
        select(
            AssetListing.id.label("listing_id"),
            AssetListing.ticker,
            AssetListing.exchange,
            AssetListing.currency,
            Asset.name,
            Asset.isin,
            FundamentalsHighlights.dividend_ex_date,
            FundamentalsHighlights.dividend_pay_date,
            FundamentalsHighlights.next_earnings_start,
            FundamentalsHighlights.next_earnings_end,
            FundamentalsHighlights.next_earnings_estimated,
            FundamentalsHighlights.event_dates_read_at,
            FundamentalsHighlights.source,
        )
        .join(Asset, Asset.id == AssetListing.asset_id)
        .outerjoin(
            FundamentalsHighlights,
            and_(
                FundamentalsHighlights.asset_id == Asset.id,
                FundamentalsHighlights.id.in_(select(latest.c.id).where(latest.c.rank == 1)),
            ),
        )
    )


def _preferred_listings():
    """The listing standing for each instrument (``preferred_listing_of_asset``), for all."""
    rank = (
        func.row_number()
        .over(
            partition_by=AssetListing.asset_id,
            order_by=(
                AssetListing.is_primary.desc(),
                AssetListing.is_active.desc(),
                AssetListing.id.asc(),
            ),
        )
        .label("rank")
    )
    ranked = select(AssetListing.id, rank).subquery()
    return select(ranked.c.id).where(ranked.c.rank == 1)


def _in_window(types: tuple[EventType, ...], start: date, end: date):
    conditions = []
    if EventType.EX_DIVIDEND in types:
        conditions.append(FundamentalsHighlights.dividend_ex_date.between(start, end))
    if EventType.EARNINGS in types:
        conditions.append(
            and_(
                FundamentalsHighlights.next_earnings_start <= end,
                FundamentalsHighlights.next_earnings_end >= start,
            )
        )
    return or_(*conditions)


def _event(row: Any, kind: EventType) -> CalendarEvent | None:
    """The event of one kind of a row, or ``None`` when its date is not known."""
    if kind is EventType.EX_DIVIDEND:
        first = last = row.dividend_ex_date
        estimated = None  # Yahoo does not say it for a dividend
        # Yahoo may keep the payment of an earlier dividend beside a newer ex-date.
        paid = row.dividend_pay_date
        pay_date = paid if first and paid and paid >= first else None
    else:
        first, last = row.next_earnings_start, row.next_earnings_end
        estimated, pay_date = row.next_earnings_estimated, None
    if first is None:
        return None
    return CalendarEvent(
        type=kind,
        date=first,
        date_end=last or first,
        estimated=estimated,
        pay_date=pay_date,
        ticker=row.ticker,
        name=row.name,
        isin=row.isin,
        exchange=row.exchange or None,
        currency=row.currency or None,
        source=row.source,
        read_at=row.event_dates_read_at,
    )


class EventCalendarRepository:
    """Reads the calendar of the events of the catalogue, or of the tickers asked."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self.session_factory = session_factory

    async def read(
        self,
        start: date,
        end: date,
        *,
        types: tuple[EventType, ...] = tuple(EventType),
        tickers: list[str] | None = None,
        today: date,
    ) -> EventCalendar:
        """The events between ``start`` and ``end`` (both included), by date.

        An earnings report expected between two days is given as soon as one of them is in
        the window. ``missing`` is filled for the tickers asked by name only: the whole
        catalogue holds many instruments without any event (funds, indices).
        """
        async with self.session_factory() as session:
            if tickers is None:
                statement = _dates_of_listings().where(
                    AssetListing.id.in_(_preferred_listings()),
                    Asset.is_active.is_not(False),
                    _in_window(types, start, end),
                )
                rows = (await session.execute(statement)).all()
                asked: dict[str, int | None] = {}
            else:
                asked = {}
                for ticker in tickers:
                    series = await resolve_price_series_async(session, ticker)
                    asked[ticker] = series.listing_id if series else None
                listing_ids = {listing for listing in asked.values() if listing is not None}
                statement = _dates_of_listings().where(AssetListing.id.in_(listing_ids))
                rows = (await session.execute(statement)).all() if listing_ids else []

        events = [
            event
            for row in rows
            for kind in types
            if (event := _event(row, kind)) and event.date <= end and event.date_end >= start
        ]
        events.sort(key=lambda event: (event.date, event.ticker, event.type.value))
        by_listing = {row.listing_id: row for row in rows}
        missing = [
            item
            for ticker, listing_id in asked.items()
            for item in _missing(ticker, by_listing.get(listing_id), types, start, today)
        ]
        return EventCalendar(events=events, missing=missing)


def _missing(
    ticker: str, row: Any | None, types: tuple[EventType, ...], start: date, today: date
) -> list[MissingDate]:
    """Why a ticker asked by name has no upcoming date, by type of event."""
    if row is None:
        return [MissingDate(ticker, None, MissingReason.UNKNOWN_TICKER)]
    missing = []
    for kind in types:
        event = _event(row, kind)
        if event is None:
            never_read = row.event_dates_read_at is None
            reason = MissingReason.NOT_READ if never_read else MissingReason.NOT_PUBLISHED
            missing.append(MissingDate(ticker, kind, reason))
        elif event.date_end < min(today, start):
            missing.append(MissingDate(ticker, kind, MissingReason.PAST, event.date))
    return missing
