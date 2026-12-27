"""The day a listing started on its exchange, and its one writer.

A company may trade over the counter before it joins an exchange, and a price source may
give both periods as one series. ``asset_listings.listed_since`` is the first session on
the exchange; ``None`` means unknown. It is never guessed from a gap or a jump in the
prices, and no bar is deleted: a reader leaves out the bars before it when asked to.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.price_series import resolve_price_series_async
from models import Asset, AssetListing

# Source of a date set by hand: no other source replaces it.
MANUAL_SOURCE = "manual"


@dataclass(frozen=True)
class ListingDate:
    """The listing a ticker designated and the date it holds after the call."""

    ticker: str
    isin: str | None
    currency: str | None
    exchange: str | None
    listed_since: date | None
    source: str | None


def unknown_listing_date(ticker: str) -> str:
    """What to answer when the bars since the listing are asked and the date is unknown."""
    return (
        f"The day {ticker} started on its exchange is unknown, so its earlier bars cannot be "
        f"left out: set it with PUT /listings/{ticker}/listed-since, or ask without since_listing"
    )


class ListedSinceRepository:
    """Writes the date a listing started on its exchange."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self.session_factory = session_factory

    async def store(
        self,
        ticker: str,
        listed_since: date | None,
        *,
        source: str = MANUAL_SOURCE,
        currency: str | None = None,
        exchange: str | None = None,
        isin: str | None = None,
    ) -> ListingDate | None:
        """Store the date of the listing ``ticker`` designates; ``None`` forgets it.

        A date set by hand is replaced by hand only: another source leaves it, and the
        answer gives the date kept. Returns ``None`` when no listing is found.
        """
        async with self.session_factory() as session:
            series = await resolve_price_series_async(
                session, ticker, currency=currency, exchange=exchange, isin=isin
            )
            if series is None:
                return None
            # Locked, so that a date set by hand meanwhile is seen.
            listing = await session.get(AssetListing, series.listing_id, with_for_update=True)
            if listing is None:
                return None
            if source == MANUAL_SOURCE or listing.listed_since_source != MANUAL_SOURCE:
                listing.listed_since = listed_since
                listing.listed_since_source = source if listed_since else None
            isin = await session.execute(select(Asset.isin).where(Asset.id == listing.asset_id))
            stored = ListingDate(
                ticker=listing.ticker,
                isin=isin.scalar_one(),
                currency=listing.currency or None,
                exchange=listing.exchange or None,
                listed_since=listing.listed_since,
                source=listing.listed_since_source,
            )
            await session.commit()
            return stored
