"""
YFinanceEnricher — reads and structures every deep fundamental data point
yfinance gives for an asset.

Usage:
    enricher = YFinanceEnricher(db_service)
    await enricher.enrich(asset_id=42, ticker="AIR.PA")
"""

import asyncio
import logging
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import httpx
import numpy as np
import pandas as pd
import yfinance as yf
from dateutil.relativedelta import relativedelta
from sqlalchemy.exc import SQLAlchemyError

from concurrency import run_sync
from database.assets import ProfileMetadataRefused
from database.isin import clean_yahoo_isin
from financials.enrichment.event_dates import next_earnings
from financials.enrichment.statement_store import upsert_rows
from financials.enrichment.stockanalysis_quarters import backfill as backfill_quarters

if TYPE_CHECKING:
    from database.service import DatabaseService

logger = logging.getLogger(__name__)

# Global semaphore limiting yfinance requests (at most 2 per second)
_yfinance_semaphore = asyncio.Semaphore(2)


def _to_decimal(value) -> Decimal | None:
    """A value as a Decimal; None when it cannot be converted."""
    if value is None:
        return None
    if isinstance(value, float) and (pd.isna(value) or math.isinf(value)):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


# Statement columns stored as integers (share counts).
_WHOLE_NUMBER_COLUMNS = frozenset({"shares_basic", "shares_diluted"})


def _percent_to_ratio(value) -> Decimal | None:
    """Store as a ratio a figure Yahoo publishes in percent.

    ``dividendYield`` is ``0.32`` for a yield of 0.32 %. Every reader of the
    stored highlights (valuation, validation ranges, rendered document) expects
    the ratio ``0.0032``: stored as published, the dividend rebuilt from the
    yield by the valuation was a hundred times too large.
    """
    percent = _to_decimal(value)
    return None if percent is None else percent / Decimal(100)


def _to_int(value) -> int | None:
    """A value as an int; None when it cannot be converted."""
    if value is None:
        return None
    if isinstance(value, float) and (pd.isna(value) or math.isinf(value)):
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _safe_get(source, key, converter=_to_decimal):
    """Defensive read with conversion."""
    if isinstance(source, dict) or isinstance(source, pd.Series):
        value = source.get(key)
    else:
        value = None
    return converter(value) if value is not None else None


def _safe_date(value):
    """A date from a pandas timestamp, a datetime, a text, or Yahoo epoch seconds.

    Yahoo gives the dates of ``info`` (``exDividendDate``, ``dateShortInterest``,
    ``dividendDate``) as seconds since 1970. Read by ``pd.Timestamp`` as they are,
    they were nanoseconds: every such date became 1970-01-01.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        if not math.isfinite(value) or value <= 0:
            return None
        try:
            return pd.Timestamp(value, unit="s", tz="UTC").date()
        except (ValueError, OverflowError):  # OutOfBoundsDatetime is a ValueError
            return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    try:
        return pd.Timestamp(value).date()
    except (TypeError, ValueError, OverflowError):
        return None


# Reason reported in the summary for the steps that need Yahoo's info.
NO_INFO = "Yahoo returned no info"


def _price_target_values(targets) -> dict:
    """The stored price targets from Yahoo's ``analyst_price_targets`` (dict or row).

    Yahoo gives ``current`` (the share price), ``low``, ``high``, ``mean`` and
    ``median``. Each target is read from its own key, never ``a or b``: a real
    ``0.0`` is kept, not replaced by another figure.
    """
    return {
        "target_mean": _to_decimal(targets.get("mean")),
        "target_median": _to_decimal(targets.get("median")),
        "target_low": _to_decimal(targets.get("low")),
        "target_high": _to_decimal(targets.get("high")),
    }


_TARGET_COLUMNS = ("target_mean", "target_median", "target_low", "target_high")
_VOTE_COLUMNS = ("strong_buy", "buy", "hold", "sell", "strong_sell")


def _current_month_recommendations(recs: pd.DataFrame) -> pd.Series | None:
    """The votes of the current month in Yahoo's ``recommendations``.

    Yahoo gives one row per month, ``0m`` first, then ``-1m``, ``-2m``, ``-3m``:
    the last row is three months old. The row is picked by its ``period``; without
    that column, the first row is the current month. ``None`` when a ``period``
    column has no ``0m`` row: an older month is not stored as the current votes.
    """
    if "period" not in recs.columns:
        return recs.iloc[0]
    current = recs[recs["period"] == "0m"]
    return None if current.empty else current.iloc[0]


# The relative periods of Yahoo's earnings trend that are stored, in their order.
_TREND_PERIODS = ("0q", "+1q", "0y", "+1y")

# EPS methodology of the estimates read: None is Yahoo's default for the ticker, the one
# ``t.earnings_estimate`` and ``t.revenue_estimate`` read. The period dates are read from
# the same module, so that the dates and the figures always come from one answer.
_TREND_METHODOLOGY = None


# 0q is either the last quarter of the fiscal year 0y (it ends with it) or, after a Q4
# report, the first quarter of the next one (it ends about 3 months after it). The two
# ends can differ by some days even in the first case: Yahoo's endDate is a month end
# when info keeps the day of a 52/53-week year, and a 53-week year ends a week after
# lastFiscalYearEnd + 12 months. Half a quarter separates the two cases.
_ROLLOVER_GAP = timedelta(days=45)


def _add_months(day: date, months: int) -> date:
    """``day`` moved by calendar months; a month end stays a month end.

    2026-09-30 + 3 months is 2026-12-31, not 2026-12-30. Another day keeps its
    number when the target month has it (2026-09-26 + 3 months is 2026-12-26).
    """
    moved = day + relativedelta(months=months)
    if (day + timedelta(days=1)).day == 1:
        moved += relativedelta(day=31)  # relativedelta clamps day=31 to the last day
    return moved


def _iso_date(value) -> date | None:
    """A ``YYYY-MM-DD`` text as a date; None for any other type or text."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _trend_period_ends(trend_items: list[dict], info: dict) -> dict[str, date | None]:
    """The last day of each relative period of the earnings trend (``0q`` … ``+1y``).

    Yahoo's ``endDate`` of a trend item wins: it is Yahoo's own label for the period
    (Yahoo can move it to the month end) and it moves with the estimates. A period without one is computed from
    ``info``: ``0q`` is ``mostRecentQuarter`` + 3 months and ``+1q`` 3 months later;
    ``0y`` is ``lastFiscalYearEnd`` + 12 months and ``+1y`` 12 months after ``0y``
    (Yahoo's or the computed one). Right after a Q4 report ``0q`` is already in the
    next fiscal year while ``lastFiscalYearEnd`` may still be the year before: a
    computed ``0y`` ending more than ``_ROLLOVER_GAP`` before ``0q`` is moved one year
    on. A period with neither source is None, never a guess.
    """
    from_yahoo: dict[str, date | None] = {}
    for item in trend_items if isinstance(trend_items, list) else []:
        if isinstance(item, dict) and item.get("period") in _TREND_PERIODS:
            from_yahoo[item["period"]] = _iso_date(item.get("endDate"))
    if not isinstance(info, dict):
        info = {}

    last_quarter = _safe_date(info.get("mostRecentQuarter"))
    q0 = from_yahoo.get("0q") or (last_quarter and _add_months(last_quarter, 3))
    q1 = from_yahoo.get("+1q") or (q0 and _add_months(q0, 3))

    y0 = from_yahoo.get("0y")
    last_year = _safe_date(info.get("lastFiscalYearEnd"))
    if not y0 and last_year:
        y0 = _add_months(last_year, 12)
        if q0 and q0 - y0 > _ROLLOVER_GAP:
            y0 = _add_months(y0, 12)
    y1 = from_yahoo.get("+1y") or (y0 and _add_months(y0, 12))

    return {"0q": q0 or None, "+1q": q1 or None, "0y": y0 or None, "+1y": y1 or None}


def _raw_trend_items(t) -> list[dict]:
    """The items of Yahoo's ``earningsTrend`` module, as yfinance received them.

    yfinance builds ``earnings_estimate`` from this module but keeps only ``period`` and
    the estimate of each item: the ``endDate`` Yahoo sends is dropped. The module stays
    cached on the ticker once the estimates are read, so this costs no request. It is a
    private API of yfinance (1.8.0): anything unexpected gives ``[]``, so that an upgrade
    can only lose the dates, never break the step.
    """
    try:
        module = t._analysis._fetch_earnings_trend(_TREND_METHODOLOGY)
    except Exception as exc:
        logger.debug("Raw earnings trend unavailable: %s", exc)
        return []
    if not isinstance(module, dict) or not isinstance(module.get("trend"), list):
        return []
    return [item for item in module["trend"] if isinstance(item, dict)]


_ESTIMATE_COLUMNS = ("numberOfAnalysts", "avg", "low", "high", "growth")


def _holds_estimates(frame) -> bool:
    """Whether a yfinance estimate table holds any estimate column.

    yfinance builds one row per period even when Yahoo's estimate dicts are empty: the
    table then has the period labels as its index but no column (``.empty`` is True),
    or only the ``currency`` column it adds. Neither is an estimate.
    """
    return (
        isinstance(frame, pd.DataFrame)
        and not frame.empty
        and any(column in frame.columns for column in _ESTIMATE_COLUMNS)
    )


def _estimate_values(row, prefix: str) -> dict:
    """The stored columns of one estimate (``eps`` or ``revenue``) of a trend row.

    With ``numberOfAnalysts == 0`` nobody covers the period: Yahoo's 0.00 figures are no
    estimate, so ``avg``, ``low``, ``high`` and ``growth`` are None (a growth of -100 %
    would otherwise reach the DCF). The count of 0 is kept. A missing count leaves the
    figures as they are.
    """
    nb_analysts = _to_int(row.get("numberOfAnalysts"))
    figures = {f"{prefix}_{key}": _to_decimal(row.get(key)) for key in ("avg", "low", "high")}
    figures[f"{prefix}_growth"] = _to_decimal(row.get("growth"))
    if nb_analysts == 0:
        figures = dict.fromkeys(figures)
    figures[f"{prefix}_nb_analysts"] = nb_analysts
    # Yahoo's own currency of the estimate: not always the one of the prices, nor the same
    # for the EPS and the revenue (TSMC's ADR: USD and TWD).
    currency = row.get("currency")
    code = currency.strip() if isinstance(currency, str) else ""
    # Longer than the column: not a currency code.
    figures[f"{prefix}_currency"] = code if 0 < len(code) <= 10 else None
    return figures


class _StepSkipped(Exception):
    """Raised by a step that stored nothing on purpose: its reason goes to ``skipped``."""


def _load_info(t) -> dict:
    """``t.info`` read once; ``{}`` when Yahoo gives nothing usable.

    With yfinance 1.7, threads reading ``.info`` of one Ticker at the same time
    do not all get it: one gets the data, the others ``{}``, without an error.
    The enrichment reads it here, before its parallel steps, and hands the dict
    to every step that needs it.
    """
    try:
        info = t.info or {}
    except Exception as exc:
        logger.warning("Yahoo info unavailable: %s", exc)
        return {}
    # yfinance sometimes returns {"trailingPegRatio": None} for missing tickers
    return info if len(info) > 1 else {}


def _statements_currency(info: dict) -> str | None:
    """Currency of the financial statements in Yahoo's info (``financialCurrency``).

    It is not always the currency of the share price: Airbus reports in EUR,
    a London line is quoted in pence. ``None`` when Yahoo does not give it.
    """
    value = info.get("financialCurrency")
    if isinstance(value, str) and len(value.strip()) == 3 and value.strip().isalpha():
        return value.strip().upper()
    return None


def profile_metadata(info: dict) -> dict:
    """The profile of an instrument in Yahoo's info, in the shape of profile metadata.

    Pure: it reads the dict and asks nothing. ``update_asset_profile_from_metadata``
    writes the result. Used by the deep enrichment and by
    ``import_assets.fetch_yfinance_data`` (the profile enrichment of ``/fundamental``),
    which completes it with Yahoo's search. ``{}`` for an empty info.
    """
    if not info:
        return {}
    return {
        "name": info.get("shortName") or info.get("longName"),
        "display_name": info.get("longName") or info.get("shortName"),
        "official_symbol": info.get("symbol"),
        "symbol": info.get("symbol"),
        "exchange": info.get("exchange"),
        "currency": info.get("currency"),
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "description": info.get("longBusinessSummary"),
        "long_business_summary": info.get("longBusinessSummary"),
        "website": info.get("website"),
        "ir_website": info.get("irWebsite") or info.get("website"),
        "country": info.get("country"),
        "quote_type": info.get("quoteType"),
        "fund_family": info.get("fundFamily"),
        "isin": clean_yahoo_isin(info.get("isin")),
        "profile": {
            "country": info.get("country"),
            "city": info.get("city"),
            "fullTimeEmployees": info.get("fullTimeEmployees"),
            "auditRisk": info.get("auditRisk"),
            "boardRisk": info.get("boardRisk"),
            "compensationRisk": info.get("compensationRisk"),
            "shareHolderRightsRisk": info.get("shareHolderRightsRisk"),
            "overallRisk": info.get("overallRisk"),
        },
    }


class YFinanceEnricher:
    """
    Enriches an asset with the deep fundamentals of yfinance.
    Every private method is synchronous (run in a thread pool).
    """

    def __init__(self, db_service: "DatabaseService") -> None:
        """
        Args:
            db_service: DatabaseService instance (gives the sessions).
        """
        self.db_service = db_service

    async def enrich(self, asset_id: int, ticker: str, listing_id: int | None = None) -> dict:
        """Main entry point — runs every enrichment.

        ``listing_id`` is the listing ``ticker`` was verified for: the profile step
        fills its blank exchange and currency.
        """
        async with _yfinance_semaphore:
            yf_ticker = await run_sync(yf.Ticker, ticker)
        info = await run_sync(_load_info, yf_ticker)

        steps = {
            "profile": (self._store_profile, info, listing_id),
            "highlights": (self._fetch_highlights, info),
            "statements": (self._fetch_statements, yf_ticker, info),
            "earnings": (self._fetch_earnings, yf_ticker),
            "ratings": (self._fetch_ratings, yf_ticker, info),
            "esg": (self._fetch_esg, yf_ticker),
            "earnings_trend": (self._fetch_earnings_trend, yf_ticker, info),
            "shares_history": (self._fetch_outstanding_shares, yf_ticker),
        }
        # A step that stores nothing is reported as skipped, not as a success.
        skipped = {}
        if not info:
            skipped = {
                "profile": NO_INFO,
                "highlights": NO_INFO,
                "statements_currency": NO_INFO,
                "ratings_nb_analysts": NO_INFO,
            }
        operations = {name: step for name, step in steps.items() if name not in skipped}

        # SQLite's StaticPool shares one connection across threads and cannot
        # safely handle concurrent writes. PostgreSQL keeps the faster parallel
        # path used in production.
        is_sqlite = await run_sync(self._database_is_sqlite)

        if is_sqlite:
            results = []
            for operation, *args in operations.values():
                try:
                    results.append(await run_sync(operation, asset_id, *args))
                except Exception as exc:
                    results.append(exc)
        else:
            results = await asyncio.gather(
                *(run_sync(operation, asset_id, *args) for operation, *args in operations.values()),
                return_exceptions=True,
            )

        outcomes = dict(zip(operations, results, strict=True))
        skipped.update(
            {name: str(r) for name, r in outcomes.items() if isinstance(r, _StepSkipped)}
        )
        summary: dict[str, Any] = {
            name: name in outcomes and not isinstance(outcomes[name], Exception) for name in steps
        }
        summary["errors"] = [
            str(r) for r in results if isinstance(r, Exception) and not isinstance(r, _StepSkipped)
        ]
        summary["skipped"] = skipped

        # Compute the solvency ratios when the statements and highlights succeeded
        if summary["highlights"] and summary["statements"]:
            try:
                await run_sync(self._fetch_solvency_ratios, asset_id)
                summary["solvency"] = True
            except Exception as e:
                summary["solvency"] = False
                summary["errors"].append(str(e))
        else:
            summary["solvency"] = False

        # The quarters Yahoo does not keep. It reads the table the step above wrote, so it
        # runs after it and never in the gather: a count is only trustworthy once the
        # statements are in. It adds periods, it never replaces one.
        #
        # Only the failures that belong to the source are caught: a database that refuses the
        # connection or a transport that dies must not stop the Yahoo data from being served,
        # and everything else is a programming error, which belongs in the log as one. A
        # failure is reported as None, not as 0: "nothing to add" and "could not ask" are two
        # different answers, and ``False == 0`` would hide the difference.
        if summary["statements"]:
            try:
                summary["quarters"] = await backfill_quarters(self.db_service, asset_id, ticker)
            except (SQLAlchemyError, httpx.HTTPError) as e:
                summary["quarters"] = None
                summary["errors"].append(f"quarters: {e}")
        else:
            summary["quarters"] = 0

        if summary["errors"]:
            logger.warning(
                "Enrichissement yfinance %s (asset_id=%s) — erreurs: %s",
                ticker,
                asset_id,
                summary["errors"],
            )
        elif skipped:
            logger.info(
                "yfinance enrichment done for %s (asset_id=%s), skipped: %s",
                ticker,
                asset_id,
                skipped,
            )
        else:
            logger.info(
                "✅ yfinance enrichment done for %s (asset_id=%s)",
                ticker,
                asset_id,
            )

        return summary

    def _database_is_sqlite(self):
        session = self.db_service.get_session()
        try:
            return session.get_bind().dialect.name == "sqlite"
        finally:
            session.close()

    # ------------------------------------------------------------------
    # Profile (Yahoo's info)
    # ------------------------------------------------------------------

    def _store_profile(self, asset_id: int, info: dict, listing_id: int | None) -> None:
        """Fill the blank profile fields of the asset (and of its listing) from Yahoo's info.

        The same write as the profile enrichment of ``/fundamental``: existing
        values are kept, and metadata of another instrument (ISIN, quote type) is
        refused there. The symbol was verified for ``listing_id`` by the caller
        (``import_assets.enrich_after_import``, ``/fundamental/deep``), so that
        listing receives Yahoo's exchange and currency when it has none.

        Nothing left to fill is a success. Metadata of another instrument is
        reported as skipped, with the check that refused it; a database error
        is raised, and reported in ``errors``.
        """
        try:
            self.db_service.update_asset_profile_from_metadata(
                asset_id,
                profile_metadata(info),
                listing_id,
                symbol_verified=listing_id is not None,
                strict=True,
            )
        except ProfileMetadataRefused as refused:
            raise _StepSkipped(
                f"Yahoo info belongs to another instrument ({refused.reason})"
            ) from refused

    # ------------------------------------------------------------------
    # Highlights (Yahoo's info)
    # ------------------------------------------------------------------

    def _fetch_highlights(self, asset_id: int, info: dict) -> None:
        """Read the key metrics of Yahoo's info and upsert them."""
        try:
            read_at = datetime.now(timezone.utc)
            values = {
                "asset_id": asset_id,
                "fetched_at": read_at,
                # Valuation
                "market_cap": _to_decimal(info.get("marketCap")),
                "enterprise_value": _to_decimal(info.get("enterpriseValue")),
                "pe_ratio": _to_decimal(info.get("trailingPE")),
                "pe_forward": _to_decimal(info.get("forwardPE")),
                "pb_ratio": _to_decimal(info.get("priceToBook")),
                "ps_ratio": _to_decimal(info.get("priceToSalesTrailing12Months")),
                "peg_ratio": _to_decimal(info.get("pegRatio")),
                "ev_ebitda": _to_decimal(info.get("enterpriseToEbitda")),
                "ev_revenue": _to_decimal(info.get("enterpriseToRevenue")),
                # Profitability
                "roe": _to_decimal(info.get("returnOnEquity")),
                "roa": _to_decimal(info.get("returnOnAssets")),
                # No "roic": Yahoo publishes none (issue #65). The ROIC of a
                # fiscal year is the one of ratios/engine.py (GET /ratios/{ticker}).
                "net_margin": _to_decimal(info.get("profitMargins")),
                "operating_margin": _to_decimal(info.get("operatingMargins")),
                "gross_margin": _to_decimal(info.get("grossMargins")),
                # Per share
                "eps_trailing": _to_decimal(info.get("trailingEps")),
                "eps_forward": _to_decimal(info.get("forwardEps")),
                "book_value_per_share": _to_decimal(info.get("bookValue")),
                "revenue_per_share": _to_decimal(info.get("revenuePerShare")),
                # Dividend
                "dividend_yield": _percent_to_ratio(info.get("dividendYield")),
                "dividend_rate": _to_decimal(info.get("dividendRate")),
                "dividend_ex_date": _safe_date(info.get("exDividendDate")),
                "dividend_pay_date": _safe_date(info.get("dividendDate")),
                "payout_ratio": _to_decimal(info.get("payoutRatio")),
                # Next earnings report
                **next_earnings(info),
                "event_dates_read_at": read_at,
                # Technical
                "beta": _to_decimal(info.get("beta")),
                "week_52_high": _to_decimal(info.get("fiftyTwoWeekHigh")),
                "week_52_low": _to_decimal(info.get("fiftyTwoWeekLow")),
                "ma_50": _to_decimal(info.get("fiftyDayAverage")),
                "ma_200": _to_decimal(info.get("twoHundredDayAverage")),
                # Ownership
                "shares_outstanding": _to_int(info.get("sharesOutstanding")),
                "float_shares": _to_int(info.get("floatShares")),
                "pct_insiders": _to_decimal(info.get("heldPercentInsiders")),
                "pct_institutions": _to_decimal(info.get("heldPercentInstitutions")),
                # Short selling
                "shares_short": _to_int(info.get("sharesShort")),
                "shares_short_prior": _to_int(info.get("sharesShortPriorMonth")),
                "short_ratio": _to_decimal(info.get("shortRatio")),
                "short_percent_float": _to_decimal(info.get("shortPercentOfFloat")),
                "short_percent_outstanding": _to_decimal(info.get("sharesPercentSharesOut")),
                "shares_short_date": _safe_date(info.get("dateShortInterest")),
                # TTM and growth
                "gross_profit_ttm": _to_decimal(info.get("grossProfits")),
                "diluted_eps_ttm": _to_decimal(info.get("trailingEps")),
                "return_on_assets_ttm": _to_decimal(info.get("returnOnAssets")),
                "return_on_equity_ttm": _to_decimal(info.get("returnOnEquity")),
                "quarterly_revenue_growth_yoy": _to_decimal(info.get("revenueGrowth")),
                "quarterly_earnings_growth_yoy": _to_decimal(info.get("earningsGrowth")),
                "revenue_ttm": _to_decimal(info.get("totalRevenue")),
                "ebitda_ttm": _to_decimal(info.get("ebitda")),
            }

            self._upsert_highlights(values)
            logger.debug("Highlights upserted for asset_id=%s", asset_id)

        except Exception as e:
            logger.error("_fetch_highlights error asset_id=%s: %s", asset_id, e)
            raise

    def _upsert_highlights(self, values: dict) -> None:
        """Upsert of the highlights with INSERT ... ON CONFLICT."""
        from models import FundamentalsHighlights

        session = self.db_service.get_session()
        try:
            # Look for an existing row of this asset
            existing = (
                session.query(FundamentalsHighlights).filter_by(asset_id=values["asset_id"]).first()
            )

            if existing:
                for key, value in values.items():
                    if key != "asset_id":
                        setattr(existing, key, value)
            else:
                obj = FundamentalsHighlights(**values)
                session.add(obj)

            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ------------------------------------------------------------------
    # Financial Statements (income_stmt, balance_sheet, cashflow)
    # ------------------------------------------------------------------

    # yfinance line names → model columns
    INCOME_MAPPING = {
        "Total Revenue": "revenue",
        "Gross Profit": "gross_profit",
        "EBITDA": "ebitda",
        # As published, like the SEC and ESEF figure (issue #80). Yahoo's "Operating
        # Income" is adjusted (unusual items left out): it is never read, so a year
        # without the as-reported line stays None.
        "Total Operating Income As Reported": "operating_income",
        "Net Income": "net_income",
        "Basic EPS": "eps_basic",
        "Diluted EPS": "eps_diluted",
        # Read by the valuation (cost of debt, tax rate, dividend per share) and
        # by the solvency ratios: left out, they were always missing there.
        "EBIT": "ebit",
        "Interest Expense": "interest_expense",
        "Tax Provision": "tax_provision",
        "Basic Average Shares": "shares_basic",
        "Diluted Average Shares": "shares_diluted",
        # Read by the ratios and scores (issue #70).
        "Pretax Income": "income_before_tax",
        "Selling General And Administration": "sga_expense",
        "Research And Development": "rd_expense",
    }

    BALANCE_MAPPING = {
        "Total Assets": "total_assets",
        "Total Liabilities Net Minority Interest": "total_liabilities",
        "Total Equity Gross Minority Interest": "total_equity",
        "Total Debt": "total_debt",
        "Cash And Cash Equivalents": "cash_and_equivalents",
        "Cash Cash Equivalents And Short Term Investments": "cash_and_equivalents",
        # Read by the ratios and scores (issue #70). The narrow line of each figure,
        # never a wider one: "Payables", "Receivables", "Long Term Debt And Capital
        # Lease Obligation" and "Goodwill And Other Intangible Assets" are left out.
        # A bank publishes no current assets nor liabilities: they stay None.
        "Current Assets": "total_current_assets",
        "Current Liabilities": "total_current_liabilities",
        # May include operating-lease right-of-use assets (Yahoo has no narrower line);
        # "Gross PPE" is never read in its place.
        "Net PPE": "ppe_net",
        "Accounts Payable": "accounts_payable",
        "Accounts Receivable": "accounts_receivable",
        "Inventory": "inventory",
        "Retained Earnings": "retained_earnings",
        "Long Term Debt": "long_term_debt",
        "Goodwill": "goodwill",
        "Other Intangible Assets": "intangible_assets",
        "Other Short Term Investments": "short_term_investments",
    }

    CASHFLOW_MAPPING = {
        "Operating Cash Flow": "operating_cashflow",
        "Investing Cash Flow": "investing_cashflow",
        "Financing Cash Flow": "financing_cashflow",
        # Yahoo's own line, computed with its wider "Capital Expenditure".
        "Free Cash Flow": "free_cashflow",
        # Property, plant and equipment only, like the SEC and ESEF figure (issue #80),
        # with Yahoo's sign (negative). "Capital Expenditure" also counts intangible
        # assets and capitalised software: it is never read, not even as a fallback,
        # so that every year holds the same definition.
        "Purchase Of PPE": "capex",
        # Dividends of the year, for the dividend model (first line that has a value).
        "Cash Dividends Paid": "dividends_paid",
        "Common Stock Dividend Paid": "dividends_paid",
        # Read by the ratios and scores (issue #70), first line that has a value. Yahoo's
        # signs are kept: repurchases are negative cash flows, like the capex.
        "Depreciation And Amortization": "depreciation_amortization",
        "Depreciation Amortization Depletion": "depreciation_amortization",
        "Repurchase Of Capital Stock": "stock_repurchases",
        "Common Stock Payments": "stock_repurchases",
    }

    # Cash read from the line that adds the short-term investments: those investments
    # are then left out, so that a ratio adding both never counts them twice.
    CASH_WITH_INVESTMENTS = "Cash Cash Equivalents And Short Term Investments"

    def _fetch_statements(self, asset_id: int, t: yf.Ticker, info: dict) -> None:
        """Read the 3 financial statements × 2 frequencies."""
        try:
            statement_configs = [
                ("income", "annual", t.income_stmt, self.INCOME_MAPPING),
                ("income", "quarterly", t.quarterly_income_stmt, self.INCOME_MAPPING),
                ("balance", "annual", t.balance_sheet, self.BALANCE_MAPPING),
                ("balance", "quarterly", t.quarterly_balance_sheet, self.BALANCE_MAPPING),
                ("cashflow", "annual", t.cashflow, self.CASHFLOW_MAPPING),
                ("cashflow", "quarterly", t.quarterly_cashflow, self.CASHFLOW_MAPPING),
            ]

            currency = _statements_currency(info)
            count = 0
            for statement_type, period_type, df, mapping in statement_configs:
                if df is None or df.empty:
                    continue
                count += self._process_statement_df(
                    asset_id, statement_type, period_type, df, mapping, currency
                )

            logger.debug("Statements upserted for asset_id=%s: %d periods", asset_id, count)

        except Exception as e:
            logger.error("_fetch_statements error asset_id=%s: %s", asset_id, e)
            raise

    def _process_statement_df(
        self,
        asset_id: int,
        statement_type: str,
        period_type: str,
        df: pd.DataFrame,
        mapping: dict,
        currency: str | None = None,
    ) -> int:
        """Read the periods of a statement DataFrame and hand the rows to the store.

        A refresh never turns a stored figure into NULL: Yahoo often leaves a line of a
        period empty (its oldest quarter is frequently an almost empty column), so only
        the figures that have a value are handed over and the store writes exactly those.
        The one deliberate clearing is ``short_term_investments`` when the cash comes from
        the line that already holds them; the store applies that rule, because whether the
        stored cash holds the investments depends on the row already there.

        The write itself lives in ``statement_store.upsert_rows``: the stockanalysis
        backfill fills the same table, and both must agree on what a row is.
        """
        rows = []
        # The DataFrame columns are the period end dates
        for period_date in df.columns:
            period_end = _safe_date(period_date)
            if not period_end:
                continue

            # The figures Yahoo gives for this period, first line that has a value
            # (e.g. cash_and_equivalents with its fallback). A line left empty is
            # absent, so that it never replaces a stored figure.
            figures: dict[str, Decimal | int | None] = {}
            column_data = df[period_date]
            for yf_key, model_col in mapping.items():
                if model_col in figures:
                    continue
                val = _to_decimal(column_data.get(yf_key))
                if val is None:
                    continue
                if model_col in _WHOLE_NUMBER_COLUMNS:
                    # Share counts are stored in integer columns.
                    val = int(val)
                figures[model_col] = val

            if not figures:
                # An empty period: nothing to store, nothing to count.
                continue

            if (
                statement_type == "balance"
                and _to_decimal(column_data.get("Cash And Cash Equivalents")) is None
                and _to_decimal(column_data.get(self.CASH_WITH_INVESTMENTS)) is not None
            ):
                # Deliberate clearing, on insert and on update: the cash already holds
                # the investments, a ratio adding both would count them twice.
                figures["short_term_investments"] = None

            row: dict[str, object] = {
                "asset_id": asset_id,
                "statement_type": statement_type,
                "period_type": period_type,
                "period_end": period_end,
                **figures,
                "fetched_at": datetime.now(timezone.utc),
            }
            if currency is not None:
                # Currency of the figures (Yahoo's financialCurrency); a fetch where it is
                # unknown keeps the stored one.
                row["currency"] = currency
            rows.append(row)

        return upsert_rows(self.db_service, rows)

    # ------------------------------------------------------------------
    # Earnings History
    # ------------------------------------------------------------------

    def _fetch_earnings(self, asset_id: int, t: yf.Ticker) -> None:
        """Read the EPS history, actual vs estimate."""
        try:
            from models import EarningsHistory

            # yfinance gives earnings_history as a DataFrame indexed by the end
            # date of each quarter (index named "quarter"), with the columns
            # epsActual, epsEstimate, epsDifference and surprisePercent.
            try:
                eh = t.earnings_history
            except Exception:
                eh = None

            if not isinstance(eh, pd.DataFrame) or eh.empty:
                logger.debug("No earnings history for asset_id=%s", asset_id)
                return

            session = self.db_service.get_session()
            try:
                count = 0

                for quarter_end, row in eh.iterrows():
                    period_end = _safe_date(quarter_end)
                    if period_end is None:
                        continue
                    # Calendar quarter of the period end: "2025Q3" for 2025-09-30
                    period_label = f"{period_end.year}Q{(period_end.month - 1) // 3 + 1}"

                    values = {
                        "asset_id": asset_id,
                        "period": period_label,
                        "period_end": period_end,
                        "eps_actual": _to_decimal(row.get("epsActual")),
                        "eps_estimate": _to_decimal(row.get("epsEstimate")),
                        "surprise": _to_decimal(row.get("epsDifference")),
                        # A ratio, as Yahoo gives it: 0.1273 for a 12.73 % surprise
                        "surprise_pct": _to_decimal(row.get("surprisePercent")),
                        "fetched_at": datetime.now(timezone.utc),
                    }

                    existing = (
                        session.query(EarningsHistory)
                        .filter_by(asset_id=asset_id, period=period_label)
                        .first()
                    )

                    if existing:
                        for key, value in values.items():
                            if key not in ("asset_id", "period"):
                                setattr(existing, key, value)
                    else:
                        session.add(EarningsHistory(**values))

                    count += 1

                if count == 0:
                    logger.warning(
                        "Earnings history of asset_id=%s has %d rows but no quarter date: "
                        "nothing stored (index %r)",
                        asset_id,
                        len(eh),
                        eh.index.name,
                    )

                session.commit()
                logger.debug(
                    "Earnings upserted for asset_id=%s: %d periods",
                    asset_id,
                    count,
                )
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        except Exception as e:
            logger.error("_fetch_earnings error asset_id=%s: %s", asset_id, e)
            raise

    # ------------------------------------------------------------------
    # Analyst Ratings
    # ------------------------------------------------------------------

    def _fetch_ratings(self, asset_id: int, t: yf.Ticker, info: dict) -> None:
        """Read the analyst consensus, the price targets and the count of analysts.

        ``info`` is Yahoo's info read once by ``enrich()``: it holds the count of
        analysts (``numberOfAnalystOpinions``), left empty when info is.
        """
        try:
            from sqlalchemy import null

            from models import AnalystRatings

            # Price targets
            try:
                targets = t.analyst_price_targets
            except Exception:
                targets = None

            # Recommendations
            try:
                recs = t.recommendations
            except Exception:
                recs = None

            # Every column is written with what this fetch gives, NULL when it gives
            # nothing: a refreshed row never keeps a figure of an earlier fetch, and it
            # holds the same as a row created by this fetch (the vote columns' model
            # default 0 would read as real "0 votes" in /fundamental).
            empty_targets = dict.fromkeys(_TARGET_COLUMNS)
            empty_votes = dict.fromkeys(_VOTE_COLUMNS)

            # Read the price targets. Their "current" key is the share price, not a target.
            target_values = {}
            if targets is not None:
                if isinstance(targets, dict):
                    target_values = _price_target_values(targets)
                elif isinstance(targets, pd.DataFrame) and not targets.empty:
                    # Some yfinance versions return a DataFrame
                    row = targets.iloc[-1] if len(targets) > 0 else None
                    if row is not None:
                        target_values = _price_target_values(row)
            # The count of analysts is in info, not in the price targets.
            nb_analysts = _to_int(info.get("numberOfAnalystOpinions"))

            # Read the recommendations (Strong Buy, Buy, Hold, Sell, Strong Sell)
            rec_values = {}
            consensus = None
            if recs is not None and isinstance(recs, pd.DataFrame) and not recs.empty:
                latest = _current_month_recommendations(recs)
                if latest is not None:
                    rec_values = {
                        "strong_buy": _to_int(latest.get("strongBuy")),
                        "buy": _to_int(latest.get("buy")),
                        "hold": _to_int(latest.get("hold")),
                        "sell": _to_int(latest.get("sell")),
                        "strong_sell": _to_int(latest.get("strongSell")),
                    }

                    # Derive the consensus from the votes
                    votes = {
                        "Strong Buy": rec_values.get("strong_buy") or 0,
                        "Buy": rec_values.get("buy") or 0,
                        "Hold": rec_values.get("hold") or 0,
                        "Sell": rec_values.get("sell") or 0,
                        "Strong Sell": rec_values.get("strong_sell") or 0,
                    }
                    if any(v > 0 for v in votes.values()):
                        consensus = max(votes, key=votes.get)

            if not target_values and not rec_values and nb_analysts is None:
                logger.debug("No ratings for asset_id=%s", asset_id)
                return

            values = {
                "asset_id": asset_id,
                "fetched_at": datetime.now(timezone.utc),
                "consensus": consensus,
                "nb_analysts": nb_analysts,
                **empty_targets,
                **target_values,
                **empty_votes,
                **rec_values,
            }

            session = self.db_service.get_session()
            try:
                existing = session.query(AnalystRatings).filter_by(asset_id=asset_id).first()

                if existing:
                    for key, value in values.items():
                        if key != "asset_id":
                            setattr(existing, key, value)
                else:
                    # null(), not None: on an INSERT the ORM replaces None by the
                    # column's default (0 votes), and the update path stores NULL.
                    obj = AnalystRatings(
                        **{key: null() if value is None else value for key, value in values.items()}
                    )
                    session.add(obj)

                session.commit()
                logger.debug("Ratings upserted for asset_id=%s", asset_id)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        except Exception as e:
            logger.error("_fetch_ratings error asset_id=%s: %s", asset_id, e)
            raise

    # ------------------------------------------------------------------
    # ESG Scores
    # ------------------------------------------------------------------

    def _fetch_esg(self, asset_id: int, t: yf.Ticker) -> None:
        """Read the ESG data (sustainability)."""
        try:
            from models import ESGScores

            esg = t.sustainability
            if esg is None or (isinstance(esg, pd.DataFrame) and esg.empty):
                return

            # yfinance returns a DataFrame indexed by label
            data = esg.to_dict()[0] if isinstance(esg, pd.DataFrame) else {}

            values = {
                "asset_id": asset_id,
                "total_esg": _to_decimal(data.get("totalEsg")),
                "environment_score": _to_decimal(data.get("environmentScore")),
                "social_score": _to_decimal(data.get("socialScore")),
                "governance_score": _to_decimal(data.get("governanceScore")),
                "controversy_level": _to_int(data.get("highestControversy")),
                "peer_group": data.get("peerGroup"),
                "esg_risk_rating": data.get("ratingCategory"),
                "adult": data.get("adult"),
                "alcoholic": data.get("alcoholic"),
                "animal_testing": data.get("animalTesting"),
                "catholic": data.get("catholic"),
                "controversial_weapons": data.get("controversialWeapons"),
                "small_arms": data.get("smallArms"),
                "fur_leather": data.get("furLeather"),
                "gambling": data.get("gambling"),
                "gmo": data.get("gmo"),
                "military_contract": data.get("militaryContract"),
                "nuclear": data.get("nuclear"),
                "pesticides": data.get("pesticides"),
                "palm_oil": data.get("palmOil"),
                "coal": data.get("coal"),
                "tobacco": data.get("tobacco"),
                "fetched_at": datetime.now(timezone.utc),
            }

            session = self.db_service.get_session()
            try:
                existing = session.query(ESGScores).filter_by(asset_id=asset_id).first()
                if existing:
                    for k, v in values.items():
                        if k != "asset_id":
                            setattr(existing, k, v)
                else:
                    session.add(ESGScores(**values))
                session.commit()
            finally:
                session.close()

        except Exception as e:
            logger.error("_fetch_esg error asset_id=%s: %s", asset_id, e)

    # ------------------------------------------------------------------
    # Earnings Trend
    # ------------------------------------------------------------------

    def _fetch_earnings_trend(self, asset_id: int, t: yf.Ticker, info: dict) -> None:
        """Read the future estimates (earnings & revenue trend), each dated by its period.

        Raises ``_StepSkipped`` when Yahoo gives no estimate; any other failure is raised,
        so that the summary reports it.
        """
        try:
            from models import EarningsTrend

            # Both read Yahoo's earningsTrend module with the default methodology
            # (_TREND_METHODOLOGY): the raw items read below are the same answer.
            ee = t.earnings_estimate
            re = t.revenue_estimate

            # Nothing is written unless both tables hold estimates: a refresh never
            # replaces stored estimates with NULLs because Yahoo answered empty.
            if not _holds_estimates(ee) or not _holds_estimates(re):
                raise _StepSkipped("Yahoo returned no estimates")
            # Iterate over the common periods (0q, +1q, 0y, +1y)
            periods = ee.index.intersection(re.index)
            if periods.empty:
                raise _StepSkipped("Yahoo returned no estimates")

            period_ends = _trend_period_ends(_raw_trend_items(t), info)

            session = self.db_service.get_session()
            try:
                for period in periods:
                    values = {
                        "asset_id": asset_id,
                        "period": str(period),
                        "period_end": period_ends.get(str(period)),
                        "fetched_at": datetime.now(timezone.utc),
                        **_estimate_values(re.loc[period], "revenue"),
                        **_estimate_values(ee.loc[period], "eps"),
                    }

                    # Upsert
                    existing = (
                        session.query(EarningsTrend)
                        .filter_by(asset_id=asset_id, period=str(period))
                        .first()
                    )

                    if existing:
                        for k, v in values.items():
                            if k not in ("asset_id", "period"):
                                setattr(existing, k, v)
                    else:
                        session.add(EarningsTrend(**values))

                session.commit()
            finally:
                session.close()
        except _StepSkipped:
            raise
        except Exception as e:
            logger.error("_fetch_earnings_trend error asset_id=%s: %s", asset_id, e)
            raise

    # ------------------------------------------------------------------
    # Outstanding Shares History
    # ------------------------------------------------------------------

    def _fetch_outstanding_shares(self, asset_id: int, t: yf.Ticker) -> None:
        """Read the history of the shares outstanding."""
        try:
            from models import OutstandingSharesHistory

            # yfinance: t.get_shares_full() returns a time series
            shares = t.get_shares_full()
            if shares is None or shares.empty:
                return

            session = self.db_service.get_session()
            try:
                for dt, count in shares.items():
                    date_val = _safe_date(dt)
                    if not date_val:
                        continue

                    values = {
                        "asset_id": asset_id,
                        "date": date_val,
                        "shares": int(count),
                        "fetched_at": datetime.now(timezone.utc),
                    }

                    existing = (
                        session.query(OutstandingSharesHistory)
                        .filter_by(asset_id=asset_id, date=date_val)
                        .first()
                    )

                    if not existing:
                        session.add(OutstandingSharesHistory(**values))
                session.commit()
            finally:
                session.close()
        except Exception as e:
            logger.error("_fetch_outstanding_shares error asset_id=%s: %s", asset_id, e)

    # ------------------------------------------------------------------
    # Solvency Ratios & Cost of Debt (Phase 13)
    # ------------------------------------------------------------------

    def _fetch_solvency_ratios(self, asset_id: int) -> None:
        """Compute the solvency ratios and the cost of debt from the stored data."""
        try:
            from financials.fiscal_years import fiscal_years
            from models import FinancialStatement, FundamentalsHighlights

            session = self.db_service.get_session()
            try:
                # 1. The last three fiscal years. A fiscal year is three rows (income
                # statement, balance sheet, cash flow): they are put together, so
                # that the debt of the balance sheet meets the interest of the
                # income statement. Three *rows* were one year, read one statement
                # at a time.
                rows = (
                    session.query(FinancialStatement)
                    .filter_by(asset_id=asset_id, period_type="annual")
                    .order_by(FinancialStatement.period_end.desc())
                    .all()
                )
                statements = fiscal_years(rows, limit=3)

                if not statements:
                    return

                latest = statements[0]
                
                highlights = session.query(FundamentalsHighlights).filter_by(asset_id=asset_id).first()
                if not highlights:
                    return

                # Safe read of the values
                total_debt = _to_decimal(latest.total_debt) or Decimal("0")
                total_equity = _to_decimal(latest.total_equity) or Decimal("0")
                total_assets = _to_decimal(latest.total_assets) or Decimal("0")
                cash = _to_decimal(latest.cash_and_equivalents) or Decimal("0")
                ebitda = _to_decimal(latest.ebitda) or _to_decimal(highlights.ebitda_ttm) or Decimal("0")
                interest_expense = abs(_to_decimal(latest.interest_expense) or Decimal("0"))
                ebit = _to_decimal(latest.operating_income) or Decimal("0")

                # Ratios (guarded against division by zero)
                # Debt to Equity
                if total_equity > 0:
                    highlights.debt_to_equity_ratio = total_debt / total_equity
                
                # Debt to Assets
                if total_assets > 0:
                    highlights.debt_to_assets_ratio = total_debt / total_assets
                    
                # Net Debt to EBITDA
                net_debt = total_debt - cash
                if ebitda > 0:
                    highlights.net_debt_to_ebitda = net_debt / ebitda
                
                # Interest Coverage Ratio
                if interest_expense > 0:
                    highlights.interest_coverage_ratio = ebit / interest_expense

                # Actual cost of debt (weighted average over 3 years)
                actual_cod, source = self._weighted_average_cost_of_debt(statements)
                highlights.actual_cost_of_debt = actual_cod
                highlights.cost_of_debt_source = source

                session.commit()
                logger.debug("Solvency ratios updated for asset_id=%s", asset_id)
            finally:
                session.close()
        except Exception as e:
            logger.error("_fetch_solvency_ratios error asset_id=%s: %s", asset_id, e)
            raise

    def _weighted_average_cost_of_debt(self, statements: list) -> tuple[Decimal | None, str]:
        """Cost of debt weighted over at most 3 years (50% / 30% / 20%)."""
        if not statements:
            return None, "sector_estimate"

        weights = [Decimal("0.5"), Decimal("0.3"), Decimal("0.2")]
        total_weight = Decimal("0")
        weighted_cost = Decimal("0")

        for i, stmt in enumerate(statements[:3]):
            interest = abs(_to_decimal(stmt.interest_expense) or Decimal("0"))
            debt = _to_decimal(stmt.total_debt) or Decimal("0")
            
            if debt > 0 and interest > 0:
                cost = interest / debt
                # Clamp cost between 0.5% and 25%
                cost = max(Decimal("0.005"), min(Decimal("0.25"), cost))
                weighted_cost += cost * weights[i]
                total_weight += weights[i]
        
        if total_weight > 0:
            final_cost = weighted_cost / total_weight
            return final_cost.quantize(Decimal("0.000001")), "calculated"
        
        return None, "sector_estimate"
