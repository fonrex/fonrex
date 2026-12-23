"""The statements, ratios and scores of a listing, by fiscal year, from what the database
holds.

The listing a request designates gives its instrument; the statements of the instrument
are read with their sources (``financials/statement_years_reader.py``), the share price of
each fiscal year end in the currency of the statements (``valuation/fiscal_year_prices.py``),
and the engines compute (``ratios/engine.py``, ``scores/``). Nothing is asked to a source
during a request.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

from financials.statement_years import StatementYear, previous_of
from financials.statement_years_reader import StatementYears, StoredStatements
from macro.price_levels import PriceLevel, rebased_index
from ratios.engine import Family, measure_ratios
from ratios.estimates import DatedEstimate, Estimate, estimated_valuation, upcoming
from ratios.inputs import ONE, MarketInputs
from ratios.market import FX_DAYS, PRICE_DAYS, last_on_or_before
from ratios.reasons import Reason
from scores.altman import Z_DOUBLE_PRIME, Z_ORIGINAL, altman
from scores.beneish import beneish
from scores.common import Score
from scores.ohlson import ohlson
from scores.piotroski import piotroski
from valuation.fiscal_year_prices import FiscalYearPrices, Listing

DEFAULT_YEARS = 5
USD = "USD"
# Ohlson (1980): "the index year is as of the year prior to the year of the balance sheet
# date".
PRICE_LEVEL_LAG_YEARS = 1


class PriceLevelsLoad(Protocol):
    @property
    def reason(self) -> str | None: ...


class PriceLevelsPort(Protocol):
    """The stored US GNP price-level index (``ShortRates`` of ``GNP_DEFLATOR_SERIES``)."""

    async def refresh(self) -> PriceLevelsLoad: ...

    async def series(
        self, area: str, start: date | None = None, end: date | None = None
    ) -> list[tuple[date, Decimal]]: ...


class EstimatesPort(Protocol):
    """The stored estimates of an instrument (``StoredEstimates``)."""

    async def read(self, asset_id: int) -> list[Estimate]: ...


class RatiosError(Exception):
    """The ratios of a listing cannot be given; ``status`` is the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class RatiosYear:
    year: StatementYear
    market: MarketInputs
    families: dict[str, Family]


@dataclass
class EstimatedYear:
    """An estimated fiscal year: the last close, and the ratios on the estimates."""

    dated: DatedEstimate
    balance_sheet_date: date
    currency: str
    market: MarketInputs
    eps_market: MarketInputs
    ratios: Family
    warnings: list[str] = field(default_factory=list)


@dataclass
class ScoresYear:
    year: StatementYear
    scores: dict[str, Score]


@dataclass
class _Read:
    listing: Listing
    stored: StoredStatements
    years: list[StatementYear]
    market: dict[date, MarketInputs]


@dataclass
class StatementsResult:
    """The lines of each fiscal year as the engines read them, most recent first."""

    listing: Listing
    filing_source: str | None
    financial_company: bool
    years: list[StatementYear]
    warnings: list[str] = field(default_factory=list)


@dataclass
class RatiosResult:
    listing: Listing
    filing_source: str | None
    years: list[RatiosYear]
    warnings: list[str] = field(default_factory=list)
    #: The fiscal years not published yet, furthest first.
    estimates: list[EstimatedYear] = field(default_factory=list)


@dataclass
class ScoresResult:
    listing: Listing
    filing_source: str | None
    years: list[ScoresYear]
    warnings: list[str] = field(default_factory=list)
    #: An Ohlson score measured without the price-level index although its store is
    #: there: the index may be loaded at any moment, the answer is not worth keeping.
    price_level_missing: bool = False


class RatiosService:
    """Measures the ratios and scores of a listing from what the database holds."""

    def __init__(
        self,
        statements: StatementYears,
        prices: FiscalYearPrices,
        price_levels: PriceLevelsPort | None = None,
        *,
        refresh_price_levels: bool = False,
        estimates: EstimatesPort | None = None,
    ) -> None:
        self.statements = statements
        self.prices = prices
        self.price_levels = price_levels
        self.estimates = estimates
        # Read FRED again when the stored index is older than FRED_REFRESH_HOURS, as the
        # risk-free rates are (a failure keeps the stored index): a new year is published
        # each autumn, and nothing else would read it.
        self.refresh_price_levels = refresh_price_levels

    async def _stored(
        self,
        ticker: str,
        currency: str | None,
        exchange: str | None,
        isin: str | None,
    ) -> tuple[Listing, StoredStatements]:
        listing = await self.prices.listing(ticker, currency, exchange, isin)
        if listing is None:
            raise RatiosError(404, f"No listing found for {ticker}")
        stored = await self.statements.read(listing.asset_id, listing.ticker)
        if not stored.years:
            raise RatiosError(
                404,
                f"No annual statements stored for {listing.ticker}: enrich it with "
                f"GET /fundamental/deep?ticker={listing.ticker}&refresh=true, or read its "
                f"filings with POST /sec/{listing.ticker}/refresh or "
                f"POST /esef/{listing.ticker}/refresh",
            )
        return listing, stored

    async def _read(
        self,
        ticker: str,
        years: int,
        currency: str | None,
        exchange: str | None,
        isin: str | None,
    ) -> _Read:
        listing, stored = await self._stored(ticker, currency, exchange, isin)
        kept = stored.years[:years]
        market = await self.prices.market(listing, kept)
        return _Read(listing, stored, kept, market)

    async def statement_lines(
        self,
        ticker: str,
        years: int = DEFAULT_YEARS,
        currency: str | None = None,
        exchange: str | None = None,
        isin: str | None = None,
    ) -> StatementsResult:
        """The lines the ratios and scores read, without the share prices."""
        listing, stored = await self._stored(ticker, currency, exchange, isin)
        return StatementsResult(
            listing,
            stored.filing_source,
            stored.financial_company,
            stored.years[:years],
            list(stored.warnings),
        )

    async def ratios(
        self,
        ticker: str,
        years: int = DEFAULT_YEARS,
        currency: str | None = None,
        exchange: str | None = None,
        isin: str | None = None,
    ) -> RatiosResult:
        read = await self._read(ticker, years, currency, exchange, isin)
        financial = read.stored.financial_company
        measured = []
        for position, year in enumerate(read.years):
            previous = previous_of(read.stored.years, position)
            measured.append(
                RatiosYear(
                    year,
                    read.market[year.period_end],
                    measure_ratios(
                        year.inputs(financial_company=financial),
                        previous.inputs(financial_company=financial) if previous else None,
                        read.market[year.period_end],
                    ),
                )
            )
        estimated, notes = await self._estimated(read)
        return RatiosResult(
            read.listing,
            read.stored.filing_source,
            measured,
            [*read.stored.warnings, *notes],
            estimated,
        )

    async def _estimated(self, read: _Read) -> tuple[list[EstimatedYear], list[str]]:
        """The ratios of the fiscal years not published yet, on the last stored close."""
        if self.estimates is None:
            return [], []
        last = read.stored.years[0]
        dated, warnings = upcoming(
            await self.estimates.read(read.listing.asset_id), last.period_end
        )
        if warnings:
            warnings.append(
                "Read the estimates again with GET /fundamental/deep?"
                f"ticker={read.listing.ticker}&refresh=true"
            )
        if not dated:
            return [], warnings
        lines = last.inputs(financial_company=read.stored.financial_company)
        close = await self.prices.last_close(read.listing)
        split = await self.prices.last_split(read.listing.listing_id, last.period_end)
        line = last.lines.get("shares_diluted") or last.lines.get("shares_basic")
        kind = "diluted" if "shares_diluted" in last.lines else "basic"

        async def priced(
            currency: str | None, shares: Decimal | None, shares_kind: str, counted_on: date
        ) -> MarketInputs:
            """The last close in ``currency``, for amounts per share of ``counted_on``."""
            if close is None:
                return MarketInputs(None, None, shares, shares_kind)
            return MarketInputs(
                close.price,
                close.day,
                shares,
                shares_kind,
                fx_rate=(
                    await self.prices.rate(close.currency, currency, close.day)
                    if currency is not None
                    else None
                ),
                # The close is adjusted for the split, the older figure is not.
                reason=(
                    Reason.SHARE_SPLIT_SUSPECTED
                    if split is not None and split > counted_on
                    else None
                ),
            )

        market = await priced(
            last.currency, line.value if line is not None else None, kind, last.period_end
        )
        notes = []
        today = datetime.now(timezone.utc).date()
        if close is not None and (today - close.day).days > PRICE_DAYS:
            notes.append(f"last stored close of {close.day}: ingest the prices to update it")
        years = []
        for item in dated:
            read_on = item.estimate.fetched_at
            eps_market = await priced(
                item.estimate.eps_currency,
                ONE,  # a price over an EPS needs no number of shares
                "diluted",
                read_on.date() if read_on is not None else last.period_end,
            )
            years.append(
                EstimatedYear(
                    item,
                    last.period_end,
                    last.currency,
                    market,
                    eps_market,
                    estimated_valuation(item, lines, market, eps_market),
                    list(notes),
                )
            )
        return years, warnings

    async def _dollars_per_unit(self, year: StatementYear) -> Decimal | None:
        """US dollars for one unit of the currency of the statements, at the year end."""
        if year.currency == USD:
            return ONE
        if self.prices.fx_rates is None:
            return None
        rates = await self.prices.fx_rates.rates(
            year.currency, USD, year.period_end - timedelta(days=FX_DAYS), year.period_end
        )
        day = last_on_or_before(rates, year.period_end, FX_DAYS)
        return rates[day] if day is not None else None

    async def _price_levels(self) -> tuple[list[tuple[date, Decimal]], str | None]:
        """The stored index, read again from FRED first when it is old; and why the last
        reading failed, if it did."""
        if self.price_levels is None:
            return [], None
        failure = None
        if self.refresh_price_levels:
            failure = (await self.price_levels.refresh()).reason
        return await self.price_levels.series("USA"), failure

    def _price_level(
        self, levels: list[tuple[date, Decimal]], failure: str | None, year: StatementYear
    ) -> PriceLevel:
        """The index of the year before the fiscal year end, on the 1968 base."""
        if self.price_levels is None:
            return PriceLevel(None, None, "no store of the GNP price-level index")
        level = rebased_index(levels, year.period_end.year - PRICE_LEVEL_LAG_YEARS)
        if level.index is None and failure:
            return PriceLevel(None, None, f"{level.reason}; last reading of FRED: {failure}")
        return level

    async def scores(
        self,
        ticker: str,
        years: int = DEFAULT_YEARS,
        currency: str | None = None,
        exchange: str | None = None,
        isin: str | None = None,
    ) -> ScoresResult:
        read = await self._read(ticker, years, currency, exchange, isin)
        financial = read.stored.financial_company
        levels, failure = await self._price_levels()
        missing = False
        measured = []
        for position, year in enumerate(read.years):
            previous = previous_of(read.stored.years, position)
            level = self._price_level(levels, failure, year)
            missing = missing or (self.price_levels is not None and level.index is None)
            before_previous = previous_of(read.stored.years, position + 1) if previous else None
            current = year.inputs(financial_company=financial)
            earlier = previous.inputs(financial_company=financial) if previous else None
            oldest = (
                before_previous.inputs(financial_company=financial) if before_previous else None
            )
            z = altman(current, read.market[year.period_end])
            measured.append(
                ScoresYear(
                    year,
                    {
                        "piotroski": piotroski(current, earlier, oldest),
                        "altman_z_double_prime": z[Z_DOUBLE_PRIME],
                        "altman_z_original": z[Z_ORIGINAL],
                        "beneish": beneish(current, earlier),
                        "ohlson": ohlson(
                            current,
                            earlier,
                            await self._dollars_per_unit(year),
                            level.index,
                            level.year,
                            level.note,
                        ),
                    },
                )
            )
        return ScoresResult(
            read.listing,
            read.stored.filing_source,
            measured,
            list(read.stored.warnings),
            price_level_missing=missing,
        )
