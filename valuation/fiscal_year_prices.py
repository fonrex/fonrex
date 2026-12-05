"""The share price of each fiscal year end of a listing, in the currency of its statements.

The traded closes of the listing are read by ``asset_listing_id`` (rule 12), the
exchange rates from the stored ECB reference rates (``macro/fx_rates.py``: nothing is
asked to the ECB during a request). The figures of each year are built by
``ratios/market.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.price_series import listing_identity, resolve_price_series_async, session_date
from financials.statement_years import StatementYear
from models import PriceEOD
from ratios.inputs import ONE, MarketInputs
from ratios.market import FX_DAYS, PRICE_DAYS, market_inputs, split_suspected_years
from valuation.currency import MINOR_UNITS, currency_code


class FxRatesPort(Protocol):
    """``EcbExchangeRates``: stored rates only."""

    async def rates(
        self, base: str, quote: str, start: date | None = None, end: date | None = None
    ) -> dict[date, Decimal]: ...


@dataclass(frozen=True)
class Listing:
    """The listing a request designates, and its instrument."""

    listing_id: int
    asset_id: int
    ticker: str
    isin: str | None
    currency: str | None
    exchange: str | None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "ticker": self.ticker,
            "isin": self.isin,
            "currency": self.currency,
            "exchange": self.exchange,
        }


class FiscalYearPrices:
    """Reads a listing, its closes and the exchange rates of its fiscal year ends."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], fx_rates: FxRatesPort | None
    ) -> None:
        self.session_factory = session_factory
        self.fx_rates = fx_rates

    async def listing(
        self, ticker: str, currency: str | None, exchange: str | None, isin: str | None
    ) -> Listing | None:
        async with self.session_factory() as session:
            series = await resolve_price_series_async(
                session, ticker, currency=currency, exchange=exchange, isin=isin
            )
            if series is None:
                return None
            identity = (await session.execute(listing_identity(series.listing_id))).one()
        return Listing(
            series.listing_id,
            series.asset_id,
            identity.ticker or ticker,
            identity.isin,
            identity.currency,
            identity.exchange,
        )

    async def closes(self, listing_id: int, start: date, end: date) -> dict[date, Decimal]:
        """The traded daily closes of the listing between two days."""
        async with self.session_factory() as session:
            rows = await session.execute(
                select(PriceEOD.timestamp, PriceEOD.close).where(
                    PriceEOD.asset_listing_id == listing_id,
                    PriceEOD.resolution == "1D",
                    PriceEOD.timestamp >= start,
                    PriceEOD.timestamp <= end + timedelta(days=1),
                )
            )
            return {
                session_date(moment): Decimal(str(close))
                for moment, close in rows
                if close is not None
            }

    async def market(
        self, listing: Listing, years: Sequence[StatementYear]
    ) -> dict[date, MarketInputs]:
        """The market figures of each fiscal year end of ``years``."""
        if not years:
            return {}
        ends = [year.period_end for year in years]
        first, last = min(ends) - timedelta(days=PRICE_DAYS + FX_DAYS), max(ends)
        closes = await self.closes(listing.listing_id, first, last)

        code = currency_code(listing.currency)
        major, units = MINOR_UNITS.get(code or "", (code, Decimal(1)))
        rates: dict[str, dict[date, Decimal]] = {}
        for currency in {year.currency for year in years}:
            if currency == major:
                continue
            if major is None or self.fx_rates is None:  # a listing of unknown currency
                rates[currency] = {}
                continue
            rates[currency] = await self.fx_rates.rates(major, currency, first, last)

        shares = {
            year.period_end: line.value
            for year in years
            if (line := year.lines.get("shares_diluted") or year.lines.get("shares_basic"))
        }
        suspected = split_suspected_years(shares)

        figures = {}
        for year in years:
            diluted, basic = year.lines.get("shares_diluted"), year.lines.get("shares_basic")
            figures[year.period_end] = market_inputs(
                closes,
                year.period_end,
                unit_factor=ONE / units,
                fx=None if year.currency == major else rates[year.currency],
                shares_diluted=diluted.value if diluted else None,
                shares_basic=basic.value if basic else None,
                split_suspected=year.period_end in suspected,
            )
        return figures
