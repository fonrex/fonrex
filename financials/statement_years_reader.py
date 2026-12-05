"""Reads the three stores of statements of an instrument and merges them by fiscal year.

The SEC first, else the ESEF (``refresh=False``: only what is stored, a route never asks
the SEC or filings.xbrl.org), then Yahoo's rows (``fiscal_years()``, rule 18). The years
are merged by ``financials/statement_years.py``. A filer whose facts were never read is
said, with the call that reads them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from financials.fiscal_years import fiscal_years
from financials.statement_years import ESEF, SEC, StatementYear, YahooYear, merge_years
from financials.xbrl_mapping import FiscalYear as FilingYear
from models import Asset, FinancialStatement

#: Yahoo's sector of the banks and insurers: the distress and manipulation models do not
#: apply to them.
FINANCIAL_SECTORS = frozenset({"Financial Services"})


class FilingLoad(Protocol):
    @property
    def status(self) -> str: ...

    @property
    def reason(self) -> str | None: ...


class FilingStatementsPort(Protocol):
    """``SecStatements`` or ``EsefStatements``."""

    async def annual(
        self, asset_id: int, *, refresh: bool = True
    ) -> tuple[FilingLoad, list[FilingYear]]: ...


@dataclass
class StoredStatements:
    """The fiscal years of an instrument and what was read to build them."""

    years: list[StatementYear]
    filing_source: str | None
    financial_company: bool
    warnings: list[str] = field(default_factory=list)


# Statuses meaning "no filer of this kind": nothing to say about it.
_NOT_A_FILER = frozenset({"no_cik", "no_lei"})


class StatementYears:
    """The statements of an instrument, each line with its source."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        sec: FilingStatementsPort | None = None,
        esef: FilingStatementsPort | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.sec = sec
        self.esef = esef

    async def read(self, asset_id: int, ticker: str) -> StoredStatements:
        warnings: list[str] = []
        filing: list[FilingYear] = []
        filing_source: str | None = None
        for source, port, route in ((SEC, self.sec, "sec"), (ESEF, self.esef, "esef")):
            if port is None:
                continue
            load, years = await port.annual(asset_id, refresh=False)
            if years:
                filing, filing_source = years, source
                break
            if load.status not in _NOT_A_FILER:
                warnings.append(
                    f"No {source.upper()} statements stored ({load.reason or load.status}): "
                    f"read them with POST /{route}/{ticker}/refresh"
                )
        rows = await self._yahoo_rows(asset_id)
        merged = merge_years(filing, filing_source, fiscal_years(rows))
        financial = await self._is_financial(asset_id)
        return StoredStatements(merged, filing_source, financial, warnings)

    async def _yahoo_rows(self, asset_id: int) -> list[YahooYear]:
        """Every annual row of Yahoo's statements of the instrument (three per year)."""
        async with self.session_factory() as session:
            result = await session.execute(
                select(FinancialStatement).where(
                    FinancialStatement.asset_id == asset_id,
                    FinancialStatement.period_type == "annual",
                )
            )
            return list(result.scalars().all())

    async def _is_financial(self, asset_id: int) -> bool:
        async with self.session_factory() as session:
            sector = (
                await session.execute(select(Asset.sector).where(Asset.id == asset_id))
            ).scalar()
        return sector in FINANCIAL_SECTORS
