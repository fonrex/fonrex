"""HTTP route of the statement lines of a listing by fiscal year (``/statements``)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from routers.ratios import (
    CurrencyParameter,
    ExchangeParameter,
    IsinParameter,
    YearsParameter,
    get_ratios_service,
)
from schemas.ratios import (
    ConceptChangeInfo,
    StatementLine,
    StatementSources,
    StatementsResponse,
    StatementsYear,
)
from valuation.ratios_service import RatiosError, RatiosService, StatementsResult

router = APIRouter(prefix="/statements", tags=["Ratios and scores"])


def response_of(result: StatementsResult, years: int) -> StatementsResponse:
    return StatementsResponse(
        ticker=result.listing.ticker,
        listing=result.listing.as_dict(),
        years_asked=years,
        statements=StatementSources(filing=result.filing_source),
        financial_company=result.financial_company,
        years=[
            StatementsYear(
                period_end=year.period_end,
                currency=year.currency,
                primary_source=year.primary_source,
                classified_balance_sheet=year.classified_balance_sheet,
                lines={
                    name: StatementLine(
                        value=float(line.value),
                        source=line.source,
                        concept=line.concept,
                        derived=line.derived,
                    )
                    for name, line in sorted(year.lines.items())
                },
                concept_changes={
                    name: ConceptChangeInfo(previous=change.previous, current=change.current)
                    for name, change in sorted(year.concept_changes.items())
                },
                warnings=list(year.warnings),
            )
            for year in result.years
        ],
        warnings=result.warnings,
    )


@router.get("/{ticker}", response_model=StatementsResponse)
async def get_statements_of_listing(
    ticker: str,
    years: int = YearsParameter,
    currency: Optional[str] = CurrencyParameter,
    exchange: Optional[str] = ExchangeParameter,
    isin: Optional[str] = IsinParameter,
    service: RatiosService = Depends(get_ratios_service),
) -> StatementsResponse:
    """Annual statement lines of a listing by fiscal year, most recent first.

    The lines the ratios and scores read: the SEC or ESEF filing first, then Yahoo's
    statements for the same year and currency, each line with its source, its concept and
    whether it is derived; payments as positive amounts. Not cached: the statements are
    read from the database, and an enrichment would leave a cached answer behind.
    """
    try:
        result = await service.statement_lines(
            ticker, years=years, currency=currency, exchange=exchange, isin=isin
        )
    except RatiosError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error
    return response_of(result, years)
