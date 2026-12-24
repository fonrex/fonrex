"""HTTP route of the ratios of a listing by fiscal year (``/ratios``)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from cache.adapters import ResilientAsyncJsonCache
from financials.statement_years import FILING_ONLY_LINES
from ratios.inputs import MarketInputs, Measure
from ratios.reasons import Reason
from schemas.ratios import (
    EstimatedYear,
    MarketInfo,
    MeasureInfo,
    RatiosResponse,
    RatiosYear,
    StatementSources,
)
from valuation.ratios_service import DEFAULT_YEARS, RatiosError, RatiosResult, RatiosService

router = APIRouter(prefix="/ratios", tags=["Ratios and scores"])

# Statements change a few times a year and the price of a past year end never: a day.
RATIOS_CACHE_TTL = 24 * 3600
# An answer the enrichment may complete is kept five minutes: it may be running (both are
# asked together), and a day would hide what it stores.
INCOMPLETE_CACHE_TTL = 5 * 60

YearsParameter = Query(DEFAULT_YEARS, ge=1, le=10, description="Fiscal years given")
CurrencyParameter = Query(None, description="Currency of the listing to read")
ExchangeParameter = Query(None, description="Exchange of the listing to read")
IsinParameter = Query(None, description="Instrument of the listing to read")
ForceParameter = Query(False, description="Measure again instead of the cached answer")


def get_ratios_service(request: Request) -> RatiosService:
    # The service is built even when the database is refused at startup (rule 24).
    if getattr(request.app.state, "db_available", True) is False:
        raise HTTPException(status_code=503, detail="Database schema unavailable or outdated")
    service = getattr(request.app.state, "ratios_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Ratios unavailable (no database)")
    return service


def get_ratios_cache(request: Request) -> Optional[ResilientAsyncJsonCache]:
    redis_client = getattr(request.app.state, "redis_client", None)
    return ResilientAsyncJsonCache(redis_client) if redis_client is not None else None


def cache_key(
    kind: str,
    ticker: str,
    years: int,
    currency: Optional[str],
    exchange: Optional[str],
    isin: Optional[str],
) -> str:
    """Every parameter that changes the answer (rule 19)."""
    listing = ":".join((value or "").upper() for value in (currency, exchange, isin))
    return f"{kind}:{ticker.upper()}:{years}y:{listing}"


def worth_caching(markets: list[MarketInputs]) -> bool:
    """An answer without exchange rate is not kept: the ECB rates may not be loaded yet,
    and the cached answer would hide the valuation for a day."""
    return all(market.blocking_reason is not Reason.NO_FX_RATE for market in markets)


def _may_be_completed(measure: Measure) -> bool:
    """Whether an enrichment may give what the measure lacks."""
    if measure.reason is Reason.LINE_NOT_PUBLISHED:
        return not FILING_ONLY_LINES.issuperset(measure.missing)
    return measure.reason in (Reason.NO_SHARES, Reason.NO_PREVIOUS_YEAR)


def cache_ttl(latest: Iterable[Measure]) -> int:
    """How long an answer is kept: a day, or minutes when an enrichment may complete it.

    ``latest`` are the measures of the most recent fiscal year (and of the estimates): an
    older year often lacks a line, or the year before it, for good.
    """
    if any(_may_be_completed(measure) for measure in latest):
        return INCOMPLETE_CACHE_TTL
    return RATIOS_CACHE_TTL


def _float(value: Optional[Decimal]) -> Optional[float]:
    return float(value) if value is not None else None


def measure_info(measure: Measure) -> MeasureInfo:
    return MeasureInfo(
        value=float(measure.value) if measure.value is not None else None,
        unit=measure.unit,
        reason=measure.reason.value if measure.reason is not None else None,
        missing=list(measure.missing),
        sources=sorted(measure.sources),
        mixed_sources=measure.mixed_sources,
        derived_inputs=list(measure.derived_inputs),
        warnings=list(measure.warnings),
    )


def family_info(family: Mapping[str, Measure]) -> dict[str, MeasureInfo]:
    return {key: measure_info(measure) for key, measure in family.items()}


def market_info(market: MarketInputs) -> MarketInfo:
    reason = market.blocking_reason
    return MarketInfo(
        price=float(market.price) if market.price is not None else None,
        price_date=market.price_date,
        fx_rate=float(market.fx_rate) if market.fx_rate is not None else None,
        shares=float(market.shares) if market.shares is not None else None,
        shares_kind=market.shares_kind,
        reason=reason.value if reason is not None else None,
    )


def response_of(result: RatiosResult, years: int) -> RatiosResponse:
    return RatiosResponse(
        ticker=result.listing.ticker,
        listing=result.listing.as_dict(),
        years_asked=years,
        statements=StatementSources(filing=result.filing_source),
        years=[
            RatiosYear(
                period_end=item.year.period_end,
                currency=item.year.currency,
                primary_source=item.year.primary_source,
                classified_balance_sheet=item.year.classified_balance_sheet,
                market=market_info(item.market),
                warnings=list(item.year.warnings),
                **{name: family_info(family) for name, family in item.families.items()},
            )
            for item in result.years
        ],
        estimates=[
            EstimatedYear(
                period_end=item.dated.period_end,
                period=item.dated.estimate.period,
                fetched_at=item.dated.estimate.fetched_at,
                balance_sheet_date=item.balance_sheet_date,
                currency=item.currency,
                eps_currency=item.dated.estimate.eps_currency,
                eps_growth=_float(item.dated.estimate.eps_growth),
                eps_analysts=item.dated.estimate.eps_analysts,
                revenue=_float(item.dated.estimate.revenue),
                revenue_currency=item.dated.estimate.revenue_currency,
                revenue_analysts=item.dated.estimate.revenue_analysts,
                market=market_info(item.market),
                valuation=family_info(item.ratios),
                warnings=item.warnings,
            )
            for item in result.estimates
        ],
        warnings=result.warnings,
    )


@router.get("/{ticker}", response_model=RatiosResponse)
async def get_ratios_of_listing(
    ticker: str,
    years: int = YearsParameter,
    currency: Optional[str] = CurrencyParameter,
    exchange: Optional[str] = ExchangeParameter,
    isin: Optional[str] = IsinParameter,
    force_refresh: bool = ForceParameter,
    service: RatiosService = Depends(get_ratios_service),
    cache: Optional[ResilientAsyncJsonCache] = Depends(get_ratios_cache),
) -> RatiosResponse:
    """Financial ratios of a listing by fiscal year, most recent first.

    Profitability, liquidity, efficiency, solvency and valuation (at the share price of
    the fiscal year end), from the SEC or ESEF filing first, then Yahoo's statements for
    the same year. ``estimates`` gives the fiscal years not published yet: P/E, PEG, P/S and
    EV/sales on the analysts' estimates and the last stored close. Each ratio gives its unit, the sources of its lines, the lines derived
    or not published, and the reason it is null when it is.
    """
    key = cache_key("ratios", ticker, years, currency, exchange, isin)
    if cache is not None and not force_refresh:
        cached = await cache.get(key)
        if cached:
            try:
                return RatiosResponse.model_validate_json(cached)
            except ValidationError:
                pass  # an entry of an older shape is measured again
    try:
        result = await service.ratios(
            ticker, years=years, currency=currency, exchange=exchange, isin=isin
        )
    except RatiosError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error
    response = response_of(result, years)
    markets = [item.market for item in result.years]
    for estimated in result.estimates:
        markets.append(estimated.market)
        if estimated.eps_market.fx_rate is None and estimated.dated.estimate.eps_currency:
            markets.append(estimated.eps_market)
    if cache is not None and worth_caching(markets):
        families = [
            *(family for item in result.years[:1] for family in item.families.values()),
            *(estimated.ratios for estimated in result.estimates),
        ]
        ttl = cache_ttl(measure for family in families for measure in family.values())
        if not result.estimates:  # the enrichment stores them too
            ttl = INCOMPLETE_CACHE_TTL
        await cache.setex(key, ttl, response.model_dump_json())
    return response
