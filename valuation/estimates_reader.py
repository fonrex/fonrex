"""The analysts' estimates of the current and next fiscal years, as the enrichment stored
them (``earnings_trend``). Nothing is asked to Yahoo here."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models import EarningsTrend
from ratios.estimates import Estimate
from valuation.currency import MINOR_UNITS, currency_code

FISCAL_YEARS = ("0y", "+1y")


def _in_major_unit(
    amount: Decimal | None, currency: str | None
) -> tuple[Decimal | None, str | None]:
    """An amount and its currency, pence turned into pounds."""
    code = currency_code(currency)
    if code not in MINOR_UNITS:
        return amount, code
    major, units = MINOR_UNITS[code]
    return (amount / units if amount is not None else None), major


class StoredEstimates:
    """Reads the estimates of the fiscal years of an instrument."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def read(self, asset_id: int) -> list[Estimate]:
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(EarningsTrend).where(
                        EarningsTrend.asset_id == asset_id,
                        EarningsTrend.period.in_(FISCAL_YEARS),
                    )
                )
            ).scalars()
            by_period: dict[str, Any] = {str(row.period): row for row in rows}
        estimates = []
        for period in FISCAL_YEARS:
            row = by_period.get(period)
            if row is None:
                continue
            eps, eps_currency = _in_major_unit(row.eps_avg, row.eps_currency)
            revenue, revenue_currency = _in_major_unit(row.revenue_avg, row.revenue_currency)
            estimates.append(
                Estimate(
                    period,
                    row.period_end,
                    row.fetched_at,
                    eps=eps,
                    eps_growth=row.eps_growth,
                    eps_currency=eps_currency,
                    eps_analysts=row.eps_nb_analysts,
                    revenue=revenue,
                    revenue_currency=revenue_currency,
                    revenue_analysts=row.revenue_nb_analysts,
                )
            )
        return estimates
