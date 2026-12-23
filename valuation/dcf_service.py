#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DCFService — Computes DCF valuations (FCF, EPS, DDM) and sensitivity analysis.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Literal, Optional

from sqlalchemy import case, func, select

from concurrency import run_sync
from database.price_series import latest_daily_close_of_asset
from database.ticker_suffix import (
    homonym_order,
    listing_named,
    place_country_rank,
    ticker_lookups,
    verified_symbol_rank,
    warn_homonym_tie,
)
from factors.cost_of_equity import FactorCostOfEquity, factor_cost_of_equity
from financials.fiscal_years import FiscalYear, fiscal_years
from macro.long_rates import LongRateRepository
from models import (
    AnalystRatings,
    Asset,
    AssetListing,
    EarningsTrend,
    FinancialStatement,
    FundamentalsHighlights,
)
from schemas.dcf import (
    DEFAULT_RISK_FREE_RATE,
    DCFModelResult,
    DCFRequest,
    DCFResult,
    FactorCostOfEquityResult,
    SensitivityCell,
    SensitivityResult,
    WACCInput,
    WACCResult,
)
from schemas.macro import RiskFreeRate
from settings import env_decimal
from valuation.currency import valuation_currency
from valuation.eps_growth import next_year_growth, reported_part, trailing_eps_end, year_before

logger = logging.getLogger(__name__)

# Fiscal years a valuation looks back on (growth rates, averages).
FISCAL_YEARS = 5

# Equity risk premium used when the request does not override it.
# A ratio: 0.055 for 5.5 % (DCF_EQUITY_RISK_PREMIUM in .env.example).
DEFAULT_EQUITY_RISK_PREMIUM = env_decimal(
    "DCF_EQUITY_RISK_PREMIUM", "0.055", minimum="0", maximum="1"
)


class DCFService:
    """Financial valuation service using Discounted Cash Flow (DCF) methodology."""

    def __init__(
        self,
        db_service,
        redis_client=None,
        fred_service=None,
        ecb_service=None,
        factor_exposure=None,
        long_rates: Optional[LongRateRepository] = None,
    ):
        self.db_service = db_service
        self.redis = redis_client
        self.fred = fred_service
        self.ecb = ecb_service
        # Betas on the Fama/French factors, for a cost of equity asked as ff3, ff5 or carhart.
        self.factor_exposure = factor_exposure
        # The 10-year rates of the OECD, for the currencies the ECB and FRED do not give.
        self.long_rates = long_rates

    def _dec(self, val) -> Decimal:
        """Safely converts a value to Decimal, returning 0 if None."""
        if val is None:
            return Decimal("0")
        if isinstance(val, Decimal):
            return val
        return Decimal(str(val))

    def _upside(self, value: Decimal, price: Decimal, currency) -> Optional[Decimal]:
        """Upside of ``value`` over the price, in percent; ``None`` when they cannot be compared."""
        if not currency.price_comparable or price <= 0:
            return None
        return (self._safe_div(value - price, price) * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def _safe_div(self, num: Decimal, denom: Decimal, fallback: Decimal = Decimal("0")) -> Decimal:
        """Safe division to avoid ZeroDivisionError."""
        if denom == 0:
            return fallback
        return num / denom

    def _fallback_free_cash_flows(self, statements: List[FiscalYear]) -> List[Decimal]:
        """The free cash flows of the last three years when none is stored, one per year kept.

        Shared by the FCF model and its sensitivity table, so that both keep the same years.
        A published figure is tested, not its value: a published 0 is a figure.

        - With an operating cash flow: operating cash flow - |capex|. capex is Yahoo's
          "Purchase Of PPE" (issue #80), narrower than the "Capital Expenditure" inside
          Yahoo's free_cashflow, so this comes out higher than Yahoo's own free cash flow,
          by the purchases of intangibles. A year with no capex is left out: counting it as
          zero would make its free cash flow the whole operating cash flow.
        - Without an operating cash flow: the net income, when there is one.
        - A year with neither is left out.
        """
        fcfs = []
        for s in statements[:3]:
            if s.operating_cashflow is not None:
                if s.capex is not None:
                    fcfs.append(self._dec(s.operating_cashflow) - abs(self._dec(s.capex)))
            elif s.net_income is not None:
                fcfs.append(self._dec(s.net_income))
        return fcfs

    @staticmethod
    def _annual_statements(session, asset_id: int) -> List[FiscalYear]:
        """The last fiscal years of an instrument, most recent first, one row per year.

        A fiscal year is stored as three rows (income statement, balance sheet,
        cash flow). They are put together here: taking the five latest *rows*
        gave less than two fiscal years, and a "latest statement" that was one
        statement out of three — the debt without the interest, or the reverse.
        """
        rows = (
            session.execute(
                select(FinancialStatement)
                .where(FinancialStatement.asset_id == asset_id)
                .where(FinancialStatement.period_type == "annual")
                .order_by(FinancialStatement.period_end.desc())
            )
            .scalars()
            .all()
        )
        return fiscal_years(rows, limit=FISCAL_YEARS)

    async def compute_dcf(self, ticker: str, request: DCFRequest) -> DCFResult:
        """Run the synchronous SQLAlchemy valuation workflow off the event loop."""
        currency = await run_sync(self._currency_of, ticker)
        rf = await self._risk_free_rate(currency)
        factor = None
        model = request.wacc_params.cost_of_equity_model if request.wacc_params else "capm"
        if model != "capm":
            if self.factor_exposure is None:
                raise ValueError(
                    "Factor cost of equity unavailable: the database is not configured"
                )
            factor = await factor_cost_of_equity(self.factor_exposure, ticker, model)
        return await run_sync(self._compute_dcf_sync, ticker, request, rf, factor)

    def has_rate_source(self, currency: Optional[str]) -> bool:
        """Whether a source gives the 10-year rate of ``currency`` (else DCF_RISK_FREE_RATE)."""
        if currency == "EUR" and self.ecb:
            return True
        if currency in (None, "USD") and self.fred:
            return True
        return self.long_rates is not None and self.long_rates.has_source(currency or "USD")

    async def _risk_free_rate(self, currency: Optional[str]) -> RiskFreeRate:
        """The 10-year risk-free rate of the currency of the cash flows.

        EUR: the AAA 10-year rate of the ECB, else the German 10-year rate of the OECD;
        USD (and an unknown currency): the 10-year Treasury rate of FRED, or of the
        Treasury curve when FRED gives none, else the US 10-year rate of the OECD;
        other currencies: the 10-year rate of the OECD of the area of the currency
        (``macro/long_rates.py``). Without any, ``DCF_RISK_FREE_RATE`` with the reason:
        a rate of another currency would be wrong.
        """
        reasons: List[str] = []
        if currency == "EUR" and self.ecb:
            rate = await self.ecb.get_euro_risk_free_rate()
            if rate is not None:
                return rate
            reasons.append("the ECB gave no rate")
        elif currency in (None, "USD") and self.fred:
            rate = await self.fred.get_risk_free_rate()
            if rate.source != "env_fallback":
                return rate
            reasons.append("FRED and the Treasury gave no rate")
        if self.long_rates is not None:
            long = await self.long_rates.latest(
                currency or "USD", today=datetime.now(timezone.utc).date()
            )
            if long.value is not None and long.source is not None:
                return RiskFreeRate(long.value, long.source, long.observation_date)
            reasons.append(long.reason or "no OECD 10-year rate")
        elif not reasons:
            reasons.append(f"no 10-year rate source for {currency or 'an unknown currency'}")
        return RiskFreeRate(DEFAULT_RISK_FREE_RATE, "env_fallback", reason="; ".join(reasons))

    def _currency_of(self, ticker: str) -> Optional[str]:
        """Currency of the valuation of a ticker; ``None`` when the ticker is unknown."""
        session = self.db_service.get_session()
        try:
            asset = self._find_asset_by_ticker(session, ticker)
            return valuation_currency(session, asset).currency if asset else None
        finally:
            session.close()

    def _find_asset_by_ticker(self, session, ticker: str) -> Optional[Asset]:
        """Resolves an Asset from its ticker, then from its bare symbol on the place of its suffix.

        ``AIR.PA`` falls back on ``AIR`` only when that listing carries ``AIR`` in Paris
        (:mod:`database.ticker_suffix`): the ``AIR`` of New York is AAR Corp.
        """
        for lookup in ticker_lookups(ticker):
            sym = lookup.symbol
            if lookup.place is not None:
                v_rank = verified_symbol_rank(ticker)
                c_rank = place_country_rank(lookup.place)
                stmt_place = (
                    select(Asset, v_rank, c_rank)
                    .join(AssetListing, AssetListing.asset_id == Asset.id)
                    .where(listing_named(sym, lookup.place))
                    .where(AssetListing.is_active.is_(True))
                    .order_by(*homonym_order(ticker, lookup.place))
                    .limit(2)
                )
                rows = [
                    row for row in session.execute(stmt_place).all() if isinstance(row[0], Asset)
                ]
                if rows:
                    if (
                        len(rows) > 1
                        and rows[0][0].id != rows[1][0].id
                        and (rows[0][1], rows[0][2]) == (rows[1][1], rows[1][2])
                    ):
                        warn_homonym_tie(ticker, rows[0][0].isin, rows[1][0].isin)
                    return rows[0][0]
            else:
                has_highlights = case((FundamentalsHighlights.id.is_not(None), 0), else_=1)
                stmt_asset = (
                    select(Asset)
                    .join(AssetListing, AssetListing.asset_id == Asset.id)
                    .outerjoin(FundamentalsHighlights, FundamentalsHighlights.asset_id == Asset.id)
                    .where(AssetListing.ticker == sym)
                    .where(AssetListing.is_active.is_(True))
                    .order_by(
                        has_highlights,
                        AssetListing.is_primary.desc(),
                        AssetListing.id.asc(),
                    )
                    .limit(1)
                )
                asset = session.execute(stmt_asset).scalars().first()
                if asset:
                    return asset

            stmt_asset2 = select(Asset).where(Asset.ticker == sym).where(Asset.is_active.is_(True))
            if lookup.place is not None:
                stmt_asset2 = stmt_asset2.where(
                    Asset.listings.any(listing_named(sym, lookup.place))
                ).order_by(place_country_rank(lookup.place), Asset.id.asc())
            else:
                stmt_asset2 = stmt_asset2.order_by(Asset.id.asc())
            asset = session.execute(stmt_asset2.limit(1)).scalars().first()
            if asset:
                return asset

        return None

    def _compute_dcf_sync(
        self,
        ticker: str,
        request: DCFRequest,
        rf: Optional[RiskFreeRate] = None,
        factor: Optional[FactorCostOfEquity] = None,
    ) -> DCFResult:
        """
        Computes the DCF valuation for a given ticker.
        """
        session = self.db_service.get_session()
        try:
            # 1. Resolve the asset
            asset = self._find_asset_by_ticker(session, ticker)
            if not asset:
                raise ValueError(f"Ticker {ticker} not found or inactive.")

            # 2. Load financial data
            # Highlights
            stmt_hl = select(FundamentalsHighlights).where(
                FundamentalsHighlights.asset_id == asset.id
            )
            highlights = session.execute(stmt_hl).scalars().first()
            if not highlights:
                raise ValueError(f"FundamentalsHighlights data missing for {ticker}.")

            # Statements (last 5 fiscal years)
            statements = self._annual_statements(session, asset.id)
            if not statements:
                raise ValueError(f"Annual financial statements missing for {ticker}.")

            # EarningsTrend
            trends_dict = self._earnings_trends(session, asset.id)

            # AnalystRatings
            stmt_ratings = select(AnalystRatings).where(AnalystRatings.asset_id == asset.id)
            ratings = session.execute(stmt_ratings).scalars().first()

            # 3. Retrieve current share price and shares outstanding
            current_price = self._dec(highlights.week_52_high + highlights.week_52_low) / Decimal(
                "2"
            )
            if highlights.pe_ratio and highlights.eps_trailing:
                current_price = self._dec(highlights.pe_ratio) * self._dec(highlights.eps_trailing)

            # Use the most recent daily close of the instrument's main listing if available
            latest_price_db = session.execute(latest_daily_close_of_asset(asset.id)).scalar()
            if latest_price_db:
                current_price = self._dec(latest_price_db)
            # In the currency of the statements when it can be (pence -> pounds).
            currency = valuation_currency(session, asset)
            if currency.price_comparable:
                current_price = current_price * currency.price_factor

            shares = highlights.shares_outstanding or 0
            if not shares and statements:
                shares = statements[0].shares_diluted or statements[0].shares_basic or 0
            shares = int(shares)
            if shares <= 0:
                raise ValueError(f"Invalid or missing shares outstanding for {ticker}.")

            # 4. Compute WACC
            wacc_res = self._compute_wacc(
                highlights,
                statements,
                request.wacc_params,
                rf.value if rf else None,
                rf.source if rf else None,
                rf.observation_date if rf else None,
            )
            # Only a rate read from the source of the currency names it: the
            # configured rate and a rate given in the request name none.
            rf_source = wacc_res.risk_free_rate_source or ""
            wacc_res.risk_free_rate_currency = (
                currency.currency
                if rf_source.startswith(("fred_", "treasury_", "ecb_", "oecd_"))
                else None
            )
            result_warnings = [currency.warning] if currency.warning else []
            if rf_source == "env_fallback" and rf is not None and rf.reason:
                result_warnings.append(
                    f"DCF_RISK_FREE_RATE ({DEFAULT_RISK_FREE_RATE * 100:.2f} %) used: {rf.reason}"
                )
            if factor is not None:
                wacc_res, factor_warnings = self._with_factor_cost_of_equity(
                    wacc_res, factor, request.wacc_params
                )
                result_warnings += factor_warnings

            # 5. Compute requested models
            model_results: Dict[str, DCFModelResult] = {}
            for model_name in request.models:
                if model_name == "fcf":
                    model_results["fcf"] = self._dcf_fcf(
                        statements=statements,
                        wacc=wacc_res.wacc,
                        shares_outstanding=shares,
                        projection_years=request.projection_years,
                        terminal_growth=request.terminal_growth_rate,
                        growth_override=request.fcf_growth_override,
                    )
                elif model_name == "eps":
                    model_results["eps"] = self._dcf_eps(
                        statements=statements,
                        trend_dict=trends_dict,
                        wacc=wacc_res.wacc,
                        cost_of_equity=wacc_res.cost_of_equity,
                        highlights=highlights,
                        shares_outstanding=shares,
                        projection_years=request.projection_years,
                        terminal_growth=request.terminal_growth_rate,
                        growth_override=request.eps_growth_override,
                        last_balance=self._last_quarterly_balance(session, asset.id),
                    )
                elif model_name == "ddm":
                    model_results["ddm"] = self._dcf_ddm(
                        highlights=highlights,
                        statements=statements,
                        cost_of_equity=wacc_res.cost_of_equity,
                        projection_years=request.projection_years,
                        terminal_growth=request.terminal_growth_rate,
                        growth_override=request.dividend_growth_override,
                    )

            # 6. Compute consensus value (weighted average)
            consensus_val = None
            consensus_upside = None
            if model_results:
                # Default weights: FCF=50%, EPS=30%, DDM=20%
                weights = request.model_weights or {
                    "fcf": Decimal("0.5"),
                    "eps": Decimal("0.3"),
                    "ddm": Decimal("0.2"),
                }
                # Normalize weights for computed and available models
                active_weights = {k: self._dec(v) for k, v in weights.items() if k in model_results}
                sum_weights = sum(active_weights.values())

                if sum_weights > 0:
                    weighted_sum = Decimal("0")
                    for k, val_res in model_results.items():
                        weight = active_weights[k] / sum_weights
                        weighted_sum += val_res.intrinsic_value_per_share * weight
                    consensus_val = weighted_sum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

                    consensus_upside = self._upside(consensus_val, current_price, currency)
                for result in model_results.values():
                    result.upside_pct = self._upside(
                        result.intrinsic_value_per_share, current_price, currency
                    )

            # Analyst target price
            analyst_target = (
                self._dec(ratings.target_mean) if ratings and ratings.target_mean else None
            )

            # Solvency Ratios
            from schemas.macro import SolvencyRatios

            solvency = SolvencyRatios(
                debt_to_equity_ratio=highlights.debt_to_equity_ratio,
                debt_to_assets_ratio=highlights.debt_to_assets_ratio,
                net_debt_to_ebitda=highlights.net_debt_to_ebitda,
                interest_coverage_ratio=highlights.interest_coverage_ratio,
                actual_cost_of_debt=highlights.actual_cost_of_debt,
                cost_of_debt_source=highlights.cost_of_debt_source,
            )

            # Build the response
            return DCFResult(
                ticker=ticker,
                currency=currency.currency,
                current_price=current_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                price_currency=(
                    currency.currency if currency.price_comparable else currency.price_currency
                ),
                warnings=result_warnings,
                shares_outstanding=shares,
                wacc=wacc_res,
                models=model_results,
                solvency=solvency,
                consensus_value=consensus_val,
                consensus_upside_pct=consensus_upside,
                analyst_target=analyst_target,
                computed_at=datetime.now(timezone.utc),
            )

        finally:
            session.close()

    def _compute_wacc(
        self,
        highlights: FundamentalsHighlights,
        statements: List[FiscalYear],
        params: Optional[WACCInput],
        rf_fred: Optional[Decimal] = None,
        rf_source: Optional[str] = None,
        rf_date: Optional[date] = None,
    ) -> WACCResult:
        """Computes the Weighted Average Cost of Capital (WACC)."""
        # Default base parameters: the rate of a source, otherwise DCF_RISK_FREE_RATE.
        if rf_fred is not None:
            risk_free, current_rf_source = rf_fred, rf_source or "fred_cached"
        else:
            risk_free, current_rf_source, rf_date = DEFAULT_RISK_FREE_RATE, "env_fallback", None

        erp = DEFAULT_EQUITY_RISK_PREMIUM
        beta = self._dec(highlights.beta) if highlights.beta else Decimal("1.0")

        # User overrides
        if params:
            if params.risk_free_rate is not None:
                risk_free = params.risk_free_rate
                current_rf_source, rf_date = "client_override", None
            if params.equity_risk_premium is not None:
                erp = params.equity_risk_premium
            if params.beta_override is not None:
                beta = params.beta_override

        # Cost of equity: Ke = Rf + Beta * ERP
        cost_of_equity = risk_free + beta * erp

        # Cost of debt (Kd) and tax rate
        # Use data from the most recent available balance sheet
        latest_statement = statements[0] if statements else None

        interest_expense = Decimal("0")
        ebit = Decimal("0")
        tax_provision = Decimal("0")
        total_debt = Decimal("0")
        total_equity = Decimal("0")

        if latest_statement:
            interest_expense = self._dec(latest_statement.interest_expense)
            # operating_income is Yahoo's "Total Operating Income As Reported" (issue #80),
            # read only when EBIT is missing. Both include unusual items: Yahoo's EBIT is
            # its pretax income plus its interest expense.
            ebit = self._dec(latest_statement.ebit or latest_statement.operating_income)
            tax_provision = self._dec(latest_statement.tax_provision)
            total_debt = self._dec(latest_statement.total_debt)
            total_equity = self._dec(latest_statement.total_equity)

        # Cost of debt: Kd priority
        cost_of_debt = None
        current_kd_source = None

        if params and params.cost_of_debt_override is not None:
            cost_of_debt = params.cost_of_debt_override
            current_kd_source = "client_override"
        elif highlights.actual_cost_of_debt and highlights.cost_of_debt_source == "calculated":
            cost_of_debt = self._dec(highlights.actual_cost_of_debt)
            current_kd_source = "calculated"
        else:
            cost_of_debt = self._safe_div(
                abs(interest_expense), total_debt, fallback=risk_free + Decimal("0.02")
            )
            current_kd_source = "sector_estimate"

        # Effective tax rate: t = tax_provision / ebit
        tax_rate = self._safe_div(tax_provision, ebit, fallback=Decimal("0.25"))
        if tax_rate < 0 or tax_rate > 1:
            tax_rate = Decimal("0.25")
        if params and params.tax_rate_override is not None:
            tax_rate = params.tax_rate_override

        # Capital structure weights (Market Cap vs Debt)
        market_cap = self._dec(highlights.market_cap)
        if market_cap <= 0:
            market_cap = total_equity
        if market_cap <= 0:
            market_cap = Decimal("1000000")  # minimal dummy value to avoid division by zero

        total_capital = market_cap + total_debt
        weight_equity = self._safe_div(market_cap, total_capital, fallback=Decimal("1.0"))
        weight_debt = self._safe_div(total_debt, total_capital, fallback=Decimal("0.0"))

        # WACC = We * Ke + Wd * Kd * (1 - t)
        wacc = (weight_equity * cost_of_equity) + (
            weight_debt * cost_of_debt * (Decimal("1.0") - tax_rate)
        )

        # Clamp WACC between 5% and 20%
        wacc = max(Decimal("0.05"), min(Decimal("0.20"), wacc))

        return WACCResult(
            wacc=wacc.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            cost_of_equity=cost_of_equity.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            cost_of_debt=cost_of_debt.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            tax_rate=tax_rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            weight_equity=weight_equity.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            weight_debt=weight_debt.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            beta_used=beta.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            cost_of_debt_source=current_kd_source,
            risk_free_rate=risk_free,
            risk_free_rate_source=current_rf_source,
            risk_free_rate_date=rf_date,
        )

    @staticmethod
    def _with_factor_cost_of_equity(
        wacc_res: WACCResult, factor: FactorCostOfEquity, params: Optional[WACCInput]
    ) -> tuple[WACCResult, List[str]]:
        """The WACC again, with Ke = Rf + Σ beta × premium of the Fama/French factors."""
        warnings = list(factor.warnings)
        if params and (params.beta_override is not None or params.equity_risk_premium is not None):
            warnings.append(
                "beta_override and equity_risk_premium apply to the CAPM: they are not used "
                f"with the {factor.model} cost of equity."
            )
        risk_free = wacc_res.risk_free_rate or Decimal(0)
        cost_of_equity = risk_free + factor.premium
        if cost_of_equity < risk_free:
            warnings.append(
                f"The {factor.model} cost of equity is below the risk-free rate: the factor "
                "exposures lower it."
            )
        wacc = wacc_res.weight_equity * cost_of_equity + wacc_res.weight_debt * (
            wacc_res.cost_of_debt * (Decimal("1.0") - wacc_res.tax_rate)
        )
        wacc = max(Decimal("0.05"), min(Decimal("0.20"), wacc))
        quantum = Decimal("0.0001")
        detail = FactorCostOfEquityResult(
            model=factor.model,
            region=factor.region,
            betas=factor.betas,
            premia=factor.premia,
            premium=factor.premium.quantize(quantum, rounding=ROUND_HALF_UP),
            start=factor.start,
            end=factor.end,
            periods=factor.periods,
            r_squared=round(factor.r_squared, 4),
        )
        return (
            wacc_res.model_copy(
                update={
                    "wacc": wacc.quantize(quantum, rounding=ROUND_HALF_UP),
                    "cost_of_equity": cost_of_equity.quantize(quantum, rounding=ROUND_HALF_UP),
                    "beta_used": factor.market_beta,
                    "cost_of_equity_model": factor.model,
                    "factor_cost_of_equity": detail,
                }
            ),
            warnings,
        )

    def _dcf_fcf(
        self,
        statements: List[FiscalYear],
        wacc: Decimal,
        shares_outstanding: int,
        projection_years: int,
        terminal_growth: Decimal,
        growth_override: Optional[Decimal],
    ) -> DCFModelResult:
        """Valuation using Free Cash Flow (FCF) discounted cash flow model."""
        warnings = []

        # 1. Base FCF — average of the last 3 FCF values
        fcfs = [self._dec(s.free_cashflow) for s in statements[:3] if s.free_cashflow is not None]
        if not fcfs:
            # Fallback: Operating Cash Flow - CapEx, or Net Income (see the helper).
            fcfs = self._fallback_free_cash_flows(statements)
            warnings.append(
                "Free cash flow not directly available; computed via Operating Cash Flow or Net Income."
            )

        if not fcfs:
            fcfs = [Decimal("0")]
            warnings.append("No cash flow data found. Base set to 0.")

        base_fcf = sum(fcfs) / len(fcfs)
        if base_fcf < 0:
            warnings.append(
                f"Base cash flow is negative ({base_fcf.quantize(Decimal('0.01'))}). Valuation may be skewed."
            )

        # 2. Growth rate
        growth_rate = Decimal("0.04")  # default 4%
        if growth_override is not None:
            growth_rate = growth_override
        else:
            # Compute historical FCF CAGR over available statements (up to 5 years)
            valid_fcfs = [
                self._dec(s.free_cashflow)
                for s in reversed(statements)
                if s.free_cashflow is not None
            ]
            if len(valid_fcfs) >= 2 and valid_fcfs[0] > 0 and valid_fcfs[-1] > 0:
                n = len(valid_fcfs) - 1
                try:
                    cagr = (valid_fcfs[-1] / valid_fcfs[0]) ** Decimal(str(1 / n)) - Decimal("1.0")
                    # Clamp growth between 0% and 20% for conservatism
                    growth_rate = max(Decimal("0.0"), min(Decimal("0.20"), cagr))
                except (ArithmeticError, ValueError):
                    pass
            else:
                # Fallback: use revenue CAGR
                revs = [self._dec(s.revenue) for s in reversed(statements) if s.revenue is not None]
                if len(revs) >= 2 and revs[0] > 0 and revs[-1] > 0:
                    n = len(revs) - 1
                    try:
                        cagr_rev = (revs[-1] / revs[0]) ** Decimal(str(1 / n)) - Decimal("1.0")
                        growth_rate = max(Decimal("0.0"), min(Decimal("0.20"), cagr_rev))
                        warnings.append(
                            f"FCF CAGR unavailable; using Revenue CAGR ({growth_rate.quantize(Decimal('0.0001'))})"
                        )
                    except (ArithmeticError, ValueError):
                        pass
                else:
                    warnings.append("Historical growth rate not computable; using default 4%.")

        # Guard: terminal growth must stay below WACC
        if terminal_growth >= wacc - Decimal("0.005"):
            terminal_growth = wacc - Decimal("0.005")
            warnings.append(
                f"Terminal growth rate too high. Clamped to {terminal_growth.quantize(Decimal('0.0001'))} to prevent divergence."
            )

        # 3. Project FCF
        projected_fcfs = []
        current_fcf = base_fcf
        for _ in range(projection_years):
            current_fcf = current_fcf * (Decimal("1.0") + growth_rate)
            projected_fcfs.append(current_fcf)

        # 4. Discount to present value
        present_values = []
        for t, fcf in enumerate(projected_fcfs, start=1):
            pv = fcf / ((Decimal("1.0") + wacc) ** Decimal(str(t)))
            present_values.append(pv)

        # 5. Terminal Value (Gordon Growth Model)
        fcf_N = projected_fcfs[-1]
        terminal_value = self._safe_div(
            fcf_N * (Decimal("1.0") + terminal_growth), wacc - terminal_growth
        )
        pv_terminal = terminal_value / ((Decimal("1.0") + wacc) ** Decimal(str(projection_years)))

        # 6. Enterprise Value
        enterprise_value = sum(present_values) + pv_terminal

        # 7. Equity Value = EV - Net Debt (Total Debt - Cash)
        latest_stmt = statements[0] if statements else None
        total_debt = self._dec(latest_stmt.total_debt) if latest_stmt else Decimal("0")
        cash = self._dec(latest_stmt.cash_and_equivalents) if latest_stmt else Decimal("0")

        net_debt = total_debt - cash
        equity_value = enterprise_value - net_debt

        intrinsic_value_per_share = self._safe_div(equity_value, Decimal(str(shares_outstanding)))
        if intrinsic_value_per_share < 0:
            intrinsic_value_per_share = Decimal("0")
            warnings.append("Computed intrinsic value is negative. Set to 0.")

        # Upside (computed at endpoint level with current price)
        upside = Decimal("0")

        return DCFModelResult(
            model_name="FCF DCF",
            intrinsic_value_per_share=intrinsic_value_per_share.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            upside_pct=upside,
            projected_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in projected_fcfs
            ],
            terminal_value=terminal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            present_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in present_values
            ],
            pv_terminal=pv_terminal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            warnings=warnings,
        )

    def _eps_base_and_growth(
        self,
        highlights: FundamentalsHighlights,
        statements: List[FiscalYear],
        trend_dict: Dict[str, EarningsTrend],
        growth_override: Optional[Decimal] = None,
        last_balance: Optional[date] = None,
    ) -> tuple[Decimal, Decimal, List[str]]:
        """The EPS the projection starts from, its first growth rate, and the warnings.

        Shared by the EPS model and its sensitivity table, so that both give the same value.
        The growth is the one of the request, else the analysts' over the twelve months
        after the base EPS (:mod:`valuation.eps_growth`), else the historical one, else 5 %.
        """
        warnings: List[str] = []
        trend_0q, trend_0y, trend_1y = (trend_dict.get(key) for key in ("0q", "0y", "+1y"))

        base_eps = self._dec(highlights.eps_trailing)
        eps_end = trailing_eps_end(last_balance, trend_0q.period_end if trend_0q else None)
        if base_eps <= 0 and statements:
            base_eps = self._dec(statements[0].eps_diluted or statements[0].eps_basic)
            eps_end = statements[0].period_end
        if base_eps <= 0:
            base_eps = Decimal("0.01")
            warnings.append("Base EPS is negative or zero. Set to 0.01 for projection.")

        if growth_override is not None:
            return base_eps, growth_override, warnings

        current_year_end = trend_0y.period_end if trend_0y else None
        expected = next_year_growth(
            trend_0y.eps_growth if trend_0y else None,
            trend_1y.eps_growth if trend_1y else None,
            reported_part(eps_end, current_year_end),
            current_eps=trend_0y.eps_avg if trend_0y else None,
            last_year_was_a_loss=self._loss_before(statements, current_year_end),
        )
        if expected is not None:
            if expected.warning:
                warnings.append(expected.warning)
            if expected.value > 1:
                warnings.append(
                    f"Analyst growth of {expected.value * 100:.0f} % applied to the EPS: a rebound "
                    "from a very low EPS inflates the value; eps_growth_override sets another one."
                )
            return base_eps, expected.value, warnings

        # Historical EPS CAGR from available statements
        growth_rate = Decimal("0.05")  # default 5%
        eps_history = [
            self._dec(s.eps_diluted) for s in reversed(statements) if s.eps_diluted is not None
        ]
        if len(eps_history) >= 2 and eps_history[0] > 0 and eps_history[-1] > 0:
            n = len(eps_history) - 1
            try:
                cagr_eps = (eps_history[-1] / eps_history[0]) ** Decimal(str(1 / n)) - Decimal(
                    "1.0"
                )
                growth_rate = max(Decimal("0.0"), min(Decimal("0.20"), cagr_eps))
            except (ArithmeticError, ValueError):
                pass
        else:
            warnings.append("No analyst estimate nor valid EPS CAGR. Growth fixed at 5%.")
        return base_eps, growth_rate, warnings

    @staticmethod
    def _loss_before(statements: List[FiscalYear], year_end: Optional[date]) -> bool:
        """Whether the fiscal year before the one ending on ``year_end`` was a loss."""
        if year_end is None:
            return False
        end = year_before(year_end)
        for year in statements:
            # A few days apart: a 52/53-week year next to a month end of Yahoo.
            if year.period_end and abs(year.period_end - end) <= timedelta(days=15):
                figures = (year.eps_diluted, year.eps_basic, year.net_income)
                return next((figure < 0 for figure in figures if figure is not None), False)
        return False

    @staticmethod
    def _last_quarterly_balance(session, asset_id: int) -> Optional[date]:
        """Date of the last quarterly (or half-yearly) balance sheet stored."""
        return session.execute(
            select(func.max(FinancialStatement.period_end))
            .where(FinancialStatement.asset_id == asset_id)
            .where(FinancialStatement.period_type == "quarterly")
            .where(FinancialStatement.statement_type == "balance")
        ).scalar()

    @staticmethod
    def _earnings_trends(session, asset_id: int) -> Dict[str, EarningsTrend]:
        """The analyst estimates of an instrument by period (``0q``, ``+1q``, ``0y``, ``+1y``)."""
        rows = session.execute(select(EarningsTrend).where(EarningsTrend.asset_id == asset_id))
        return {trend.period: trend for trend in rows.scalars().all()}

    def _dcf_eps(
        self,
        statements: List[FiscalYear],
        trend_dict: Dict,
        wacc: Decimal,
        cost_of_equity: Decimal,
        highlights: FundamentalsHighlights,
        shares_outstanding: int,
        projection_years: int,
        terminal_growth: Decimal,
        growth_override: Optional[Decimal],
        last_balance: Optional[date] = None,
    ) -> DCFModelResult:
        """Valuation using Earnings Per Share (EPS) discounted cash flow model."""
        warnings = []

        # 1. Base EPS and growth rate
        base_eps, growth_rate, base_warnings = self._eps_base_and_growth(
            highlights, statements, trend_dict, growth_override, last_balance
        )
        warnings += base_warnings

        # Guard: terminal growth vs Cost of Equity (EPS is an equity measure, discounted by Ke)
        if terminal_growth >= cost_of_equity - Decimal("0.005"):
            terminal_growth = cost_of_equity - Decimal("0.005")
            warnings.append(
                f"Terminal growth rate too high. Clamped to {terminal_growth.quantize(Decimal('0.0001'))} to prevent divergence."
            )

        # 3. Project EPS with linear fade toward terminal growth
        projected_eps = []
        current_eps = base_eps
        for t in range(1, projection_years + 1):
            # Linearly transition growth rate from initial to terminal
            factor = Decimal(str(t / projection_years))
            yearly_growth = growth_rate * (Decimal("1.0") - factor) + terminal_growth * factor
            current_eps = current_eps * (Decimal("1.0") + yearly_growth)
            projected_eps.append(current_eps)

        # 4. Discount by cost of equity (Ke), since EPS is an equity metric
        present_values = []
        for t, eps in enumerate(projected_eps, start=1):
            pv = eps / ((Decimal("1.0") + cost_of_equity) ** Decimal(str(t)))
            present_values.append(pv)

        # 5. Terminal Value using target P/E multiple applied to final projected EPS
        pe_ratio = self._dec(highlights.pe_ratio or highlights.pe_forward)
        if pe_ratio <= 0:
            pe_ratio = Decimal("15.0")
        else:
            # Clamp target P/E between 10 and 30 for conservatism
            pe_ratio = max(Decimal("10.0"), min(Decimal("30.0"), pe_ratio))

        eps_N = projected_eps[-1]
        terminal_value = eps_N * pe_ratio
        pv_terminal = terminal_value / (
            (Decimal("1.0") + cost_of_equity) ** Decimal(str(projection_years))
        )

        # 6. Intrinsic value per share (direct equity measure)
        intrinsic_value_per_share = sum(present_values) + pv_terminal
        if intrinsic_value_per_share < 0:
            intrinsic_value_per_share = Decimal("0")

        return DCFModelResult(
            model_name="EPS DCF (Target Multiple)",
            intrinsic_value_per_share=intrinsic_value_per_share.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            upside_pct=Decimal("0"),
            projected_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in projected_eps
            ],
            terminal_value=terminal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            present_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in present_values
            ],
            pv_terminal=pv_terminal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            warnings=warnings,
        )

    def _dcf_ddm(
        self,
        highlights: FundamentalsHighlights,
        statements: List[FiscalYear],
        cost_of_equity: Decimal,
        projection_years: int,
        terminal_growth: Decimal,
        growth_override: Optional[Decimal],
    ) -> DCFModelResult:
        """Valuation using Dividend Discount Model (DDM)."""
        warnings = []

        # 1. Base dividend per share
        base_div = self._dec(highlights.dividend_rate)
        if (
            base_div <= 0
            and highlights.dividend_yield
            and highlights.pe_ratio
            and highlights.eps_trailing
        ):
            # Attempt to reconstruct dividend from yield, P/E and EPS
            base_div = (
                self._dec(highlights.dividend_yield)
                * self._dec(highlights.pe_ratio)
                * self._dec(highlights.eps_trailing)
            )

        if base_div <= 0 and statements:
            # Dividends paid / shares outstanding
            latest_stmt = statements[0]
            div_paid = abs(self._dec(latest_stmt.dividends_paid))
            shares = (
                latest_stmt.shares_diluted
                or latest_stmt.shares_basic
                or highlights.shares_outstanding
                or 0
            )
            base_div = self._safe_div(div_paid, self._dec(shares))

        if base_div <= 0:
            raise ValueError(
                "Base dividend per share is zero or missing. DDM model cannot be applied."
            )

        # 2. Growth rate
        growth_rate = Decimal("0.03")  # default 3%
        if growth_override is not None:
            growth_rate = growth_override
        else:
            # Historical dividend CAGR from paid dividends
            div_history = [
                abs(self._dec(s.dividends_paid))
                for s in reversed(statements)
                if s.dividends_paid is not None
            ]
            if len(div_history) >= 2 and div_history[0] > 0 and div_history[-1] > 0:
                n = len(div_history) - 1
                try:
                    cagr_div = (div_history[-1] / div_history[0]) ** Decimal(str(1 / n)) - Decimal(
                        "1.0"
                    )
                    growth_rate = max(Decimal("0.0"), min(Decimal("0.15"), cagr_div))
                except (ArithmeticError, ValueError):
                    pass
            else:
                warnings.append("Insufficient dividend history. Default growth rate set to 3%.")

        # Guard: terminal growth vs Cost of Equity
        if terminal_growth >= cost_of_equity - Decimal("0.005"):
            terminal_growth = cost_of_equity - Decimal("0.005")
            warnings.append(
                f"Terminal growth rate too high. Clamped to {terminal_growth.quantize(Decimal('0.0001'))} to prevent divergence."
            )

        # 3. Project dividends
        projected_divs = []
        current_div = base_div
        for _ in range(projection_years):
            current_div = current_div * (Decimal("1.0") + growth_rate)
            projected_divs.append(current_div)

        # 4. Discount to present value
        present_values = []
        for t, div in enumerate(projected_divs, start=1):
            pv = div / ((Decimal("1.0") + cost_of_equity) ** Decimal(str(t)))
            present_values.append(pv)

        # 5. Terminal Value (Gordon Growth Model on final projected DPS)
        div_N = projected_divs[-1]
        terminal_value = self._safe_div(
            div_N * (Decimal("1.0") + terminal_growth), cost_of_equity - terminal_growth
        )
        pv_terminal = terminal_value / (
            (Decimal("1.0") + cost_of_equity) ** Decimal(str(projection_years))
        )

        # 6. Intrinsic value per share
        intrinsic_value_per_share = sum(present_values) + pv_terminal
        if intrinsic_value_per_share < 0:
            intrinsic_value_per_share = Decimal("0")

        return DCFModelResult(
            model_name="Dividend Discount Model (Gordon)",
            intrinsic_value_per_share=intrinsic_value_per_share.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            upside_pct=Decimal("0"),
            projected_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in projected_divs
            ],
            terminal_value=terminal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            present_values=[
                v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for v in present_values
            ],
            pv_terminal=pv_terminal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            warnings=warnings,
        )

    def compute_sensitivity(
        self,
        ticker: str,
        model_name: Literal["fcf", "eps", "ddm"],
        wacc_range: List[Decimal],
        growth_range: List[Decimal],
    ) -> SensitivityResult:
        """
        Computes a WACC × Terminal Growth sensitivity matrix using numpy.
        """
        # Load base data to quickly re-run the calculation
        session = self.db_service.get_session()
        try:
            # Resolve the asset
            asset = self._find_asset_by_ticker(session, ticker)
            if not asset:
                raise ValueError(f"Ticker {ticker} not found or inactive.")

            # Highlights
            stmt_hl = select(FundamentalsHighlights).where(
                FundamentalsHighlights.asset_id == asset.id
            )
            highlights = session.execute(stmt_hl).scalars().first()
            if not highlights:
                raise ValueError(f"Highlights missing for {ticker}.")

            # Statements (last 5 fiscal years)
            statements = self._annual_statements(session, asset.id)
            if not statements:
                raise ValueError(f"Statements missing for {ticker}.")

            # 1. Retrieve common variables
            # Current price
            current_price = self._dec(highlights.week_52_high + highlights.week_52_low) / Decimal(
                "2"
            )
            if highlights.pe_ratio and highlights.eps_trailing:
                current_price = self._dec(highlights.pe_ratio) * self._dec(highlights.eps_trailing)

            latest_price_db = session.execute(latest_daily_close_of_asset(asset.id)).scalar()
            if latest_price_db:
                current_price = self._dec(latest_price_db)
            # In the currency of the statements when it can be (pence -> pounds).
            currency = valuation_currency(session, asset)
            if currency.price_comparable:
                current_price = current_price * currency.price_factor

            shares = highlights.shares_outstanding or 0
            if not shares and statements:
                shares = statements[0].shares_diluted or statements[0].shares_basic or 0
            shares = int(shares)
            if shares <= 0:
                raise ValueError("Invalid shares outstanding.")

            # Extract base values and growth rates for each model
            # Re-run once with nominal values to derive intermediate parameters
            base_val = Decimal("0")
            growth_rate = Decimal("0.04")
            growth_warnings: List[str] = []

            if model_name == "fcf":
                # FCF base value
                fcfs = [
                    self._dec(s.free_cashflow)
                    for s in statements[:3]
                    if s.free_cashflow is not None
                ]
                if not fcfs:
                    # The same fallback and the same years as _dcf_fcf.
                    fcfs = self._fallback_free_cash_flows(statements)
                base_val = sum(fcfs) / len(fcfs) if fcfs else Decimal("0")

                # Historical FCF CAGR
                growth_rate = Decimal("0.04")
                valid_fcfs = [
                    self._dec(s.free_cashflow)
                    for s in reversed(statements)
                    if s.free_cashflow is not None
                ]
                if len(valid_fcfs) >= 2 and valid_fcfs[0] > 0 and valid_fcfs[-1] > 0:
                    n = len(valid_fcfs) - 1
                    try:
                        growth_rate = (valid_fcfs[-1] / valid_fcfs[0]) ** Decimal(
                            str(1 / n)
                        ) - Decimal("1.0")
                    except (ArithmeticError, ValueError):
                        pass
                else:
                    revs = [
                        self._dec(s.revenue) for s in reversed(statements) if s.revenue is not None
                    ]
                    if len(revs) >= 2 and revs[0] > 0 and revs[-1] > 0:
                        n = len(revs) - 1
                        try:
                            growth_rate = (revs[-1] / revs[0]) ** Decimal(str(1 / n)) - Decimal(
                                "1.0"
                            )
                        except (ArithmeticError, ValueError):
                            pass
                growth_rate = max(Decimal("0.0"), min(Decimal("0.20"), growth_rate))

            elif model_name == "eps":
                # The same base and the same growth as _dcf_eps.
                base_val, growth_rate, growth_warnings = self._eps_base_and_growth(
                    highlights,
                    statements,
                    self._earnings_trends(session, asset.id),
                    last_balance=self._last_quarterly_balance(session, asset.id),
                )

            elif model_name == "ddm":
                # DDM base value
                base_val = self._dec(highlights.dividend_rate)
                if base_val <= 0:
                    latest_stmt = statements[0]
                    div_paid = abs(self._dec(latest_stmt.dividends_paid))
                    s_shares = (
                        latest_stmt.shares_diluted
                        or latest_stmt.shares_basic
                        or highlights.shares_outstanding
                        or 0
                    )
                    base_val = self._safe_div(div_paid, self._dec(s_shares))
                if base_val <= 0:
                    raise ValueError("Zero dividends.")

                # Historical dividend CAGR
                div_history = [
                    abs(self._dec(s.dividends_paid))
                    for s in reversed(statements)
                    if s.dividends_paid is not None
                ]
                if len(div_history) >= 2 and div_history[0] > 0 and div_history[-1] > 0:
                    n = len(div_history) - 1
                    try:
                        growth_rate = (div_history[-1] / div_history[0]) ** Decimal(
                            str(1 / n)
                        ) - Decimal("1.0")
                    except (ArithmeticError, ValueError):
                        pass
                growth_rate = max(Decimal("0.0"), min(Decimal("0.15"), growth_rate))

            # 2. Vectorized computation with numpy
            # Convert ranges to float arrays for numpy
            # Output matrix: len(wacc_range) x len(growth_range)
            results_matrix = []

            # Convert common variables to float for performance
            float_base = float(base_val)
            float_growth_rate = float(growth_rate)
            float_shares = float(shares)

            # Balance sheet values for FCF model
            float_debt = float(self._dec(statements[0].total_debt)) if statements else 0.0
            float_cash = float(self._dec(statements[0].cash_and_equivalents)) if statements else 0.0
            float_net_debt = float_debt - float_cash

            # Target P/E for EPS model
            float_pe = float(self._dec(highlights.pe_ratio or highlights.pe_forward))
            if float_pe <= 0:
                float_pe = 15.0
            float_pe = max(10.0, min(30.0, float_pe))

            # Iterate over the WACC × growth grid
            for w_val in wacc_range:
                row_cells = []
                w = float(w_val)
                for g_val in growth_range:
                    g = float(g_val)

                    # Guard: prevent divergence if g >= w
                    if g >= w - 0.005:
                        g_used = w - 0.005
                    else:
                        g_used = g

                    intrinsic_value = 0.0

                    if model_name == "fcf":
                        # 5-year FCF projection
                        proj = [float_base * ((1.0 + float_growth_rate) ** t) for t in range(1, 6)]
                        pv_list = [val / ((1.0 + w) ** t) for t, val in enumerate(proj, start=1)]
                        # Terminal Value
                        tv = (proj[-1] * (1.0 + g_used)) / (w - g_used) if (w - g_used) > 0 else 0.0
                        pv_tv = tv / ((1.0 + w) ** 5)
                        ev = sum(pv_list) + pv_tv
                        equity_val = ev - float_net_debt
                        intrinsic_value = max(0.0, equity_val / float_shares)

                    elif model_name == "eps":
                        # 5-year EPS projection with linear growth fade
                        proj = []
                        curr = float_base
                        for t in range(1, 6):
                            factor = t / 5.0
                            yr_growth = float_growth_rate * (1.0 - factor) + g_used * factor
                            curr = curr * (1.0 + yr_growth)
                            proj.append(curr)
                        pv_list = [val / ((1.0 + w) ** t) for t, val in enumerate(proj, start=1)]
                        # Terminal Value via target P/E
                        tv = proj[-1] * float_pe
                        pv_tv = tv / ((1.0 + w) ** 5)
                        intrinsic_value = max(0.0, sum(pv_list) + pv_tv)

                    elif model_name == "ddm":
                        # 5-year dividend projection
                        proj = [float_base * ((1.0 + float_growth_rate) ** t) for t in range(1, 6)]
                        pv_list = [val / ((1.0 + w) ** t) for t, val in enumerate(proj, start=1)]
                        # Terminal Value (Gordon Growth)
                        tv = (proj[-1] * (1.0 + g_used)) / (w - g_used) if (w - g_used) > 0 else 0.0
                        pv_tv = tv / ((1.0 + w) ** 5)
                        intrinsic_value = max(0.0, sum(pv_list) + pv_tv)

                    # Convert to Decimal for the cell
                    dec_val = Decimal(str(intrinsic_value)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    upside = self._upside(dec_val, current_price, currency)

                    row_cells.append(
                        SensitivityCell(
                            wacc=w_val,
                            terminal_growth=g_val,
                            intrinsic_value=dec_val,
                            upside_pct=upside,
                        )
                    )
                results_matrix.append(row_cells)

            return SensitivityResult(
                ticker=ticker,
                model=model_name,
                wacc_range=wacc_range,
                growth_range=growth_range,
                matrix=results_matrix,
                warnings=growth_warnings,
            )

        finally:
            session.close()
