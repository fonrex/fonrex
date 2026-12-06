"""The interest rates of the OECD and of the Bank of England, kept month by month.

The OECD publishes the 3-month interbank rate of its members and of a few other
countries (``financials/providers/oecd.py``): one request returns every country.
The rates are kept in ``macro_observations`` (source ``oecd``, indicator
``rate_3m``, ``geo`` the reference area of the OECD: ``EA20`` for the euro area,
``CHE``, ``GBR``, ``SWE``...), one row per month dated by its first day, as
ratios; ``macro_series_loads`` keeps, for each area, the last reading and the
months it holds.

A reading asks for every country at once:

* the first reading takes the whole history from ``FIRST_PERIOD``;
* the next ones ask again for the last ``REVISED_MONTHS`` months, so that a
  revision replaces the value of its month;
* a reading less than ``OECD_REFRESH_HOURS`` hours old (24 by default) is not
  done again: the OECD allows about 60 downloads an hour.

When the OECD does not answer (refused, over its limit), the stored rates stay
and the reading says ``failed`` with the reason. An answer that cannot be read is
not stored at all. After a failure the OECD is not asked again for
``OECD_RETRY_MINUTES`` minutes (15 by default), except with ``force``: every
request needing a rate would otherwise download again, one after the other
behind the lock, and spend the quota. A country the OECD no longer publishes
keeps its last months: the caller decides how long a rate may be carried over.

The same storage keeps the monthly mean of SONIA, the overnight rate of the pound
(``financials/providers/boe.py``), since the OECD stopped its rate of the United
Kingdom in early 2026: ``SONIA_SERIES`` (source ``boe``, indicator ``rate_on``,
``geo`` ``GBR``), read on the same rules with ``BOE_REFRESH_HOURS`` and
``BOE_RETRY_MINUTES``.

It also keeps the US GNP implicit price deflator of FRED (``financials/providers/fred.py``):
``GNP_DEFLATOR_SERIES`` (source ``fred``, indicator ``gnp_deflator``, ``geo`` ``USA``), one
row a year dated by its first day, unit ``index``, from 1929, the last 3 years read again,
with ``FRED_REFRESH_HOURS`` and ``FRED_RETRY_MINUTES``: the price-level index of the size
term of Ohlson's O-score.

It also keeps the 10-year government bond yield of every area of the OECD, for the
discount rate of a valuation: ``OECD_LONG_SERIES`` (source ``oecd``, indicator
``rate_10y``, the same ``geo`` as ``rate_3m``), read in a request of its own with
the settings of the OECD (the same publisher and the same quota). The 10-year
rate of the United Kingdom goes on: the pound needs no other source for it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from financials.providers.oecd import ShortRate
from models import MacroObservation, MacroSeriesLoad
from schemas.macro import RATE_UNIT
from settings import env_int

logger = logging.getLogger(__name__)

SOURCE = "oecd"
INDICATOR = "rate_3m"


@dataclass(frozen=True)
class RateSeries:
    """Where a series is kept, and how often its source is read.

    The rates are monthly ratios by default; ``frequency``, ``unit``, ``first_period`` and
    ``revised_months`` describe another series kept the same way (an annual index).
    """

    source: str  # macro_observations.source
    indicator: str  # macro_observations.indicator
    publisher: str  # in the reasons: "the OECD did not answer"
    refresh_setting: str  # hours before a new reading
    retry_setting: str  # minutes before asking again after a failure
    frequency: str = "monthly"  # macro_observations.frequency
    unit: str = RATE_UNIT  # macro_observations.unit
    first_period: date = date(1990, 1, 1)  # read from it the first time
    revised_months: int = 24  # read again before the day, for the revisions


# The 3-month interbank rate of every area of the OECD.
OECD_SERIES = RateSeries(SOURCE, INDICATOR, "the OECD", "OECD_REFRESH_HOURS", "OECD_RETRY_MINUTES")
# The 10-year government bond yield of every area of the OECD: same publisher, same settings.
OECD_LONG_SERIES = RateSeries(
    SOURCE, "rate_10y", "the OECD", "OECD_REFRESH_HOURS", "OECD_RETRY_MINUTES"
)
# The monthly mean of SONIA, the overnight rate of the pound (area GBR).
SONIA_SERIES = RateSeries(
    "boe", "rate_on", "the Bank of England", "BOE_REFRESH_HOURS", "BOE_RETRY_MINUTES"
)
# The US GNP price-level index (FRED, annual, 2017 = 100), for the size term of Ohlson's
# O-score: from 1929, its first year; the last 3 years read again (the BEA revises them).
GNP_DEFLATOR_SERIES = RateSeries(
    "fred",
    "gnp_deflator",
    "FRED",
    "FRED_REFRESH_HOURS",
    "FRED_RETRY_MINUTES",
    frequency="annual",
    unit="index",
    first_period=date(1929, 1, 1),
    revised_months=36,
)
# The first month read: the Treasury curve, the US rate of the same use, starts in 1990.
FIRST_PERIOD = OECD_SERIES.first_period
REVISED_MONTHS = OECD_SERIES.revised_months
_PRECISION = Decimal("0.00000001")  # macro_observations.value is NUMERIC(18, 8)
# Rows of one INSERT: 9 columns a row, 27,000 parameters, under the 32,767 asyncpg
# accepts in one statement (the whole history is about 45 areas × 430 months).
_MAX_PARAMETERS = 32_767
_CHUNK = 3000

FETCHED = "fetched"
FRESH = "fresh"
FAILED = "failed"

RatesReader = Callable[[date], Awaitable[list[ShortRate] | None]]


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def months_before(day: date, months: int) -> date:
    """The first day of the month ``months`` months before the month of ``day``."""
    index = day.year * 12 + day.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


@dataclass(frozen=True)
class StoredArea:
    """The months stored for one area, and its last reading."""

    area: str
    first_period: date | None
    last_period: date | None
    fetched_at: datetime


@dataclass
class RatesLoad:
    """What a reading asked of the source, and what it received."""

    status: str = FRESH  # fetched: read now; fresh: read recently; failed
    fetched_at: datetime | None = None  # the last reading that succeeded
    start: date | None = None  # first month asked
    received: int = 0
    areas: list[str] = field(default_factory=list)
    reason: str | None = None


class ShortRates:
    """Monthly rates of one source (the OECD by default), stored month by month and read
    again on demand."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        read_rates: RatesReader,
        *,
        now: Callable[[], datetime] | None = None,
        series: RateSeries = OECD_SERIES,
    ):
        self.session_factory = session_factory
        self.read_rates = read_rates
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.rate_series = series
        self.refresh_after = timedelta(
            hours=env_int(series.refresh_setting, 24, minimum=1, maximum=24 * 30)
        )
        self.retry_after = timedelta(
            minutes=env_int(series.retry_setting, 15, minimum=1, maximum=24 * 60)
        )
        # The last failed reading of this process, and its reason.
        self._failure: tuple[datetime, str] | None = None
        # One reading at a time: two requests needing the rates ask the source once.
        self._lock = asyncio.Lock()

    @property
    def source(self) -> str:
        return self.rate_series.source

    async def last_reading(self) -> datetime | None:
        """When the rates were last read, for any area."""
        async with self.session_factory() as session:
            return await session.scalar(
                select(func.max(MacroSeriesLoad.fetched_at)).where(
                    MacroSeriesLoad.source == self.rate_series.source,
                    MacroSeriesLoad.indicator == self.rate_series.indicator,
                )
            )

    def period_of(self, day: date) -> date:
        """The first day of the period of ``day``: of its year for an annual series, of
        its month otherwise, as the periods are stored."""
        if self.rate_series.frequency == "annual":
            return date(day.year, 1, 1)
        return date(day.year, day.month, 1)

    def first_month(self, last_reading: datetime | None) -> date:
        """The first period a reading asks for: the whole history the first time."""
        first = self.rate_series.first_period
        if last_reading is None:
            return first
        revised = months_before(_utc(self.now()).date(), self.rate_series.revised_months)
        return max(first, self.period_of(revised))

    async def refresh(self, *, force: bool = False, start: date | None = None) -> RatesLoad:
        """Read the rates of every area, unless they were read recently (always with
        ``force``). ``start`` chooses the first month asked."""
        async with self._lock:
            last = await self.last_reading()
            if (
                not force
                and last is not None
                and _utc(self.now()) - _utc(last) < self.refresh_after
            ):
                return RatesLoad(FRESH, last)
            if not force and self._failure is not None:
                failed_at, reason = self._failure
                if _utc(self.now()) - failed_at < self.retry_after:
                    return RatesLoad(
                        FAILED,
                        last,
                        reason=f"{reason} (at {failed_at:%Y-%m-%d %H:%M} UTC; asked again "
                        f"{int(self.retry_after.total_seconds() // 60)} minutes after)",
                    )
            first = self.period_of(start) if start else self.first_month(last)
            result = RatesLoad(FAILED, last, first)
            publisher = self.rate_series.publisher
            try:
                rates = await self.read_rates(first)
            except Exception as error:  # an answer not read (OECDError, BoEError), network
                result.reason = (
                    f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
                )
            else:
                if rates is None:
                    result.reason = (
                        f"{publisher} did not answer (refused, over its limit, or no rate)"
                    )
                elif not rates:
                    result.reason = f"{publisher} gave no rate from {first:%Y-%m}"
                else:
                    result.status, result.fetched_at = FETCHED, await self._store(rates)
                    result.received = len(rates)
                    result.areas = sorted({rate.area for rate in rates})
            if result.reason:
                self._failure = (_utc(self.now()), result.reason)
                logger.warning("Rates of %s not read: %s", publisher, result.reason)
            else:
                self._failure = None
            return result

    async def _store(self, rates: list[ShortRate]) -> datetime:
        fetched_at = _utc(self.now())
        rows = [
            {
                "source": self.rate_series.source,
                "indicator": self.rate_series.indicator,
                "geo": rate.area,
                "period": rate.period,
                "frequency": self.rate_series.frequency,
                "value": rate.value.quantize(_PRECISION),
                "unit": self.rate_series.unit,
                "status": rate.status,
                "fetched_at": fetched_at,
            }
            for rate in rates
        ]
        areas = sorted({rate.area for rate in rates})
        async with self.session_factory() as session:
            async with session.begin():
                for chunk in range(0, len(rows), _CHUNK):
                    statement = insert(MacroObservation).values(rows[chunk : chunk + _CHUNK])
                    await session.execute(
                        statement.on_conflict_do_update(
                            index_elements=["source", "indicator", "geo", "period"],
                            set_={
                                "value": statement.excluded.value,
                                "status": statement.excluded.status,
                                "fetched_at": statement.excluded.fetched_at,
                            },
                        )
                    )
                ranges = await session.execute(
                    select(
                        MacroObservation.geo,
                        func.min(MacroObservation.period),
                        func.max(MacroObservation.period),
                    )
                    .where(
                        MacroObservation.source == self.rate_series.source,
                        MacroObservation.indicator == self.rate_series.indicator,
                        MacroObservation.geo.in_(areas),
                    )
                    .group_by(MacroObservation.geo)
                )
                for area, first_period, last_period in ranges:
                    await session.merge(
                        MacroSeriesLoad(
                            source=self.rate_series.source,
                            indicator=self.rate_series.indicator,
                            geo=area,
                            fetched_at=fetched_at,
                            first_period=first_period,
                            last_period=last_period,
                        )
                    )
        return fetched_at

    async def stored_areas(self) -> list[StoredArea]:
        """The areas stored, with their months and their last reading."""
        async with self.session_factory() as session:
            loads = await session.scalars(
                select(MacroSeriesLoad)
                .where(
                    MacroSeriesLoad.source == self.rate_series.source,
                    MacroSeriesLoad.indicator == self.rate_series.indicator,
                )
                .order_by(MacroSeriesLoad.geo)
            )
            return [
                StoredArea(load.geo, load.first_period, load.last_period, load.fetched_at)
                for load in loads
            ]

    async def series(
        self, area: str, start: date | None = None, end: date | None = None
    ) -> list[tuple[date, Decimal]]:
        """The stored rates of an area, as ratios, oldest month first."""
        statement = select(MacroObservation.period, MacroObservation.value).where(
            MacroObservation.source == self.rate_series.source,
            MacroObservation.indicator == self.rate_series.indicator,
            MacroObservation.geo == area,
        )
        if start is not None:
            statement = statement.where(MacroObservation.period >= start)
        if end is not None:
            statement = statement.where(MacroObservation.period <= end)
        async with self.session_factory() as session:
            rows = await session.execute(statement.order_by(MacroObservation.period))
            return [(period, value) for period, value in rows]
