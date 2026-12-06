"""Schemas of the statement, ratio and score routes (``/statements``, ``/ratios``,
``/scores``).

Every figure is a ``float`` (Pydantic writes a ``Decimal`` as a string in JSON) with its
``unit``; a figure that cannot be measured is ``null`` with its ``reason``.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional

from pydantic import BaseModel, Field


class MeasureInfo(BaseModel):
    """A ratio or a component of a score."""

    value: Optional[float] = None
    unit: str = Field(..., description="ratio (0.12 for 12 %), times, days, amount, index, flag")
    reason: Optional[str] = Field(None, description="Why the value is null")
    missing: List[str] = Field(default_factory=list, description="Lines not published")
    sources: List[str] = Field(
        default_factory=list, description="sec, esef, yahoo, and prices for the share price"
    )
    mixed_sources: bool = Field(False, description="Lines of two statement sources")
    derived_inputs: List[str] = Field(
        default_factory=list, description="Lines computed from published lines"
    )
    warnings: List[str] = Field(default_factory=list)


class StatementSources(BaseModel):
    filing: Optional[str] = Field(None, description="sec or esef, when a filing is stored")


class MarketInfo(BaseModel):
    """The share price of the fiscal year end, in the currency of the statements."""

    price: Optional[float] = Field(None, description="In the currency of the listing")
    price_date: Optional[date] = None
    fx_rate: Optional[float] = Field(
        None, description="Units of the statements' currency for one of the listing's"
    )
    shares: Optional[float] = None
    shares_kind: str = Field("diluted", description="diluted or basic weighted average")
    reason: Optional[str] = Field(None, description="Why there is no market figure")


class RatiosYear(BaseModel):
    period_end: date
    currency: str
    primary_source: str = Field(..., description="sec, esef or yahoo")
    classified_balance_sheet: Optional[bool] = None
    market: MarketInfo
    profitability: Dict[str, MeasureInfo]
    liquidity: Dict[str, MeasureInfo]
    efficiency: Dict[str, MeasureInfo]
    solvency: Dict[str, MeasureInfo]
    valuation: Dict[str, MeasureInfo]
    warnings: List[str] = Field(default_factory=list)


class RatiosResponse(BaseModel):
    """The ratios of a listing by fiscal year, most recent first."""

    ticker: str
    listing: Dict[str, Optional[str]]
    years_asked: int
    statements: StatementSources
    years: List[RatiosYear]
    warnings: List[str] = Field(default_factory=list)


class ScoreInfo(BaseModel):
    model: str
    value: Optional[float] = None
    reason: Optional[str] = None
    zone: Optional[str] = None
    probability: Optional[float] = None
    components: Dict[str, MeasureInfo] = Field(default_factory=dict)
    notes: List[str] = Field(default_factory=list)


class ScoresYear(BaseModel):
    period_end: date
    currency: str
    primary_source: str
    classified_balance_sheet: Optional[bool] = None
    piotroski: ScoreInfo
    altman_z_double_prime: ScoreInfo
    altman_z_original: ScoreInfo
    beneish: ScoreInfo
    ohlson: ScoreInfo
    warnings: List[str] = Field(default_factory=list)


class ScoresResponse(BaseModel):
    """The quality and distress scores of a listing by fiscal year, most recent first."""

    ticker: str
    listing: Dict[str, Optional[str]]
    years_asked: int
    statements: StatementSources
    years: List[ScoresYear]
    warnings: List[str] = Field(default_factory=list)


class StatementLine(BaseModel):
    """A line of a fiscal year and where it comes from."""

    value: float
    source: str = Field(..., description="sec, esef or yahoo")
    concept: Optional[str] = Field(
        None, description="The XBRL concept read, or the concepts summed for a derived line"
    )
    derived: bool = Field(False, description="Computed from published lines")


class ConceptChangeInfo(BaseModel):
    previous: Optional[str] = Field(None, description="Concept read the fiscal year before")
    current: Optional[str] = Field(None, description="Concept read this fiscal year")


class StatementsYear(BaseModel):
    period_end: date
    currency: str
    primary_source: str = Field(..., description="sec, esef or yahoo")
    classified_balance_sheet: Optional[bool] = None
    lines: Dict[str, StatementLine] = Field(
        ..., description="The lines published or derived; a line absent is not published"
    )
    concept_changes: Dict[str, ConceptChangeInfo] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)


class StatementsResponse(BaseModel):
    """The lines the ratios and scores read, by fiscal year, most recent first."""

    ticker: str
    listing: Dict[str, Optional[str]]
    years_asked: int
    statements: StatementSources
    financial_company: bool = Field(..., description="A bank or an insurer, told by its sector")
    signs: str = Field(
        "Payments and expenses (capex, dividends_paid, stock_repurchases, interest_expense, "
        "depreciation_amortization) are positive amounts; the tax keeps its sign.",
    )
    years: List[StatementsYear]
    warnings: List[str] = Field(default_factory=list)
