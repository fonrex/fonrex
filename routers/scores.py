"""HTTP route of the quality and distress scores of a listing (``/scores``)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from cache.adapters import ResilientAsyncJsonCache
from ratios.reasons import Reason
from routers.ratios import (
    CurrencyParameter,
    ExchangeParameter,
    ForceParameter,
    IsinParameter,
    YearsParameter,
    cache_key,
    cache_ttl,
    get_ratios_cache,
    get_ratios_service,
    measure_info,
)
from schemas.ratios import ScoreInfo, ScoresResponse, ScoresYear, StatementSources
from scores.common import Score
from valuation.ratios_service import RatiosError, RatiosService, ScoresResult

router = APIRouter(prefix="/scores", tags=["Ratios and scores"])


def score_info(score: Score) -> ScoreInfo:
    return ScoreInfo(
        model=score.model,
        value=float(score.value) if score.value is not None else None,
        reason=score.reason.value if score.reason is not None else None,
        zone=score.zone,
        probability=float(score.probability) if score.probability is not None else None,
        components={key: measure_info(measure) for key, measure in score.components.items()},
        notes=list(score.notes),
    )


def response_of(result: ScoresResult, years: int) -> ScoresResponse:
    return ScoresResponse(
        ticker=result.listing.ticker,
        listing=result.listing.as_dict(),
        years_asked=years,
        statements=StatementSources(filing=result.filing_source),
        years=[
            ScoresYear(
                period_end=item.year.period_end,
                currency=item.year.currency,
                primary_source=item.year.primary_source,
                classified_balance_sheet=item.year.classified_balance_sheet,
                warnings=list(item.year.warnings),
                **{name: score_info(score) for name, score in item.scores.items()},
            )
            for item in result.years
        ],
        warnings=result.warnings,
    )


def worth_caching(result: ScoresResult) -> bool:
    """An answer whose Ohlson score or original Z lacks an exchange rate, or whose Ohlson
    score lacks the price-level index, is not kept: the rates or the index may be loaded
    at any moment, and the cached answer would hide them for a day."""
    if result.price_level_missing:
        return False
    for item in result.years:
        for score in item.scores.values():
            if any(m.reason is Reason.NO_FX_RATE for m in score.components.values()):
                return False
    return True


@router.get("/{ticker}", response_model=ScoresResponse)
async def get_scores_of_listing(
    ticker: str,
    years: int = YearsParameter,
    currency: Optional[str] = CurrencyParameter,
    exchange: Optional[str] = ExchangeParameter,
    isin: Optional[str] = IsinParameter,
    force_refresh: bool = ForceParameter,
    service: RatiosService = Depends(get_ratios_service),
    cache: Optional[ResilientAsyncJsonCache] = Depends(get_ratios_cache),
) -> ScoresResponse:
    """Quality and distress scores of a listing by fiscal year, most recent first.

    Piotroski F-score, Altman Z'' and original Z, Beneish M-score and Ohlson O-score, each
    with its components, its zone or probability, and the reason it is null when it is
    (a missing component, a bank or an insurer, a balance sheet without current totals).
    """
    key = cache_key("scores", ticker, years, currency, exchange, isin)
    if cache is not None and not force_refresh:
        cached = await cache.get(key)
        if cached:
            try:
                return ScoresResponse.model_validate_json(cached)
            except ValidationError:
                pass  # an entry of an older shape is measured again
    try:
        result = await service.scores(
            ticker, years=years, currency=currency, exchange=exchange, isin=isin
        )
    except RatiosError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error
    response = response_of(result, years)
    if cache is not None and worth_caching(result):
        measures = (
            measure
            for item in result.years
            for score in item.scores.values()
            for measure in score.components.values()
        )
        await cache.setex(key, cache_ttl(measures), response.model_dump_json())
    return response
