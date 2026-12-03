"""The quarters Yahoo does not keep: the backfill into ``financial_statements``.

``/fundamental/deep`` serves whatever ``financial_statements`` holds. Yahoo stops at five or
six quarters for a European paper; the page of stockanalysis.com carries twenty, and
``financials/providers/stockanalysis.py`` reads it. This module is the database side:

* ``backfill`` - asks the source for the periods the table is missing and writes them;
  returns how many were added.
* ``as_rows`` - the rows to hand to the insert, minus the periods already stored.
* ``stored_quarters`` - what the table holds for an asset, each period with its currency.

What is deliberately not done
-----------------------------
* **No overwriting.** A period the database already holds stays untouched: the Yahoo
  enrichment and this source may round differently, and a row that keeps its own source is
  worth more than a row stitched from two. The insert itself is
  ``statement_store.insert_rows``, an ``ON CONFLICT DO NOTHING``.
* **No request without a reason.** The backfill is off by default (the site's terms forbid
  automated collection), an asset with no income statement is never asked, and an attempt
  that added nothing keeps that asset quiet for ``STOCKANALYSIS_COOLDOWN_SECONDS``.
* **No second currency in one series.** A page whose currency differs from the stored
  statements is refused: the insert never revisits a row.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

from concurrency import run_sync
from financials.enrichment.statement_store import insert_rows
from financials.providers.stockanalysis import PROVIDER_NAME, StockAnalysisQuarters
from settings import env_int

if TYPE_CHECKING:
    from database.service import DatabaseService

logger = logging.getLogger(__name__)

#: How many quarters the table should hold before the source is asked at all. Off by default:
#: the site's terms forbid automated collection, so using it is a decision of the operator, not
#: something an upgrade switches on.
MIN_QUARTERS_ENV_VAR = "STOCKANALYSIS_MIN_QUARTERS"
DEFAULT_MIN_QUARTERS = 0

#: How long an attempt that added nothing keeps the source from being asked again for the same
#: asset. Without it every cache miss of a listing the site cannot fill (an ETF, a fund, a page
#: without the scale line) pays one HTTP request with retries on the request path.
COOLDOWN_ENV_VAR = "STOCKANALYSIS_COOLDOWN_SECONDS"
DEFAULT_COOLDOWN_SECONDS = 6 * 60 * 60

#: Two period ends closer than this belong to the same quarter.
SAME_QUARTER_DAYS = 10


def minimum_quarters() -> int:
    """How many quarters the table should hold; 0 switches the backfill off."""
    return env_int(MIN_QUARTERS_ENV_VAR, DEFAULT_MIN_QUARTERS, minimum=0, maximum=80)


def cooldown_seconds() -> int:
    """How long an attempt that added nothing keeps this asset from being asked again."""
    return env_int(COOLDOWN_ENV_VAR, DEFAULT_COOLDOWN_SECONDS, minimum=0, maximum=7 * 24 * 3600)


#: Asset and ticker → the moment the source may be asked again. Process-wide on purpose: it is a
#: traffic guard, not state the application reads back, and it dies with the worker.
_cooldown_until: dict[tuple[int, str], float] = {}


def in_cooldown(asset_id: int, ticker: str) -> bool:
    """Tell whether the last attempt for this asset added nothing and is still recent."""
    return _cooldown_until.get((asset_id, ticker), 0.0) > time.monotonic()


def cool_down(asset_id: int, ticker: str) -> None:
    """Remember that asking this asset again soon would only cost another request."""
    seconds = cooldown_seconds()
    if seconds <= 0:
        _cooldown_until.pop((asset_id, ticker), None)
        return
    _cooldown_until[(asset_id, ticker)] = time.monotonic() + seconds


def stored_quarters(db_service: DatabaseService, asset_id: int) -> dict[date, str | None]:
    """The quarterly periods the database holds for this asset, each with its currency."""
    from models import FinancialStatement

    session = db_service.get_session()
    try:
        rows = (
            session.query(FinancialStatement.period_end, FinancialStatement.currency)
            .filter_by(asset_id=asset_id, statement_type="income", period_type="quarterly")
            .all()
        )
    finally:
        session.close()
    return {row[0]: row[1] for row in rows}


def _is_the_same_quarter(one: date, other: date) -> bool:
    """Tell whether two period ends name one quarter.

    Yahoo normalises a 52/53-week fiscal year to the month end; the site publishes the week it
    actually closed (Apple: 2025-09-30 against 2025-09-27). Matching the date exactly would store
    every Apple quarter twice, three days apart, and every trailing-twelve-month sum would add up
    one period too many.
    """
    return abs((one - other).days) <= SAME_QUARTER_DAYS


def as_rows(
    asset_id: int,
    periods: list[dict[str, Any]],
    currency: str | None,
    known: Iterable[date],
) -> list[dict[str, Any]]:
    """The rows to hand to the insert: only the periods the database does not have yet.

    A period counts as known when a stored one lies within a few days of it, which covers the
    52/53-week calendars. Two periods of the page itself that close the same quarter (the ratio
    table repeats the columns) also count as one row.

    This saves rows, it is not the guarantee - ``insert_rows`` decides, so a period another
    enrichment added while the page was in flight is not overwritten by these values.

    A period it already holds keeps the figures it was given: Yahoo and this source may
    round differently, and one row from one source is worth more than a mixture.
    """
    stored = list(known)
    rows = []
    for period in periods:
        end = period["period_end"]
        if any(_is_the_same_quarter(end, other) for other in stored):
            continue
        values: dict[str, Any] = {
            "asset_id": asset_id,
            "statement_type": "income",
            "period_type": "quarterly",
            "period_end": end,
            "fetched_at": datetime.now(timezone.utc),
            "currency": currency,
        }
        for column, figure in period.items():
            if column != "period_end":
                values[column] = figure
        rows.append(values)
        stored.append(end)
    return rows


async def backfill(db_service: DatabaseService, asset_id: int, ticker: str) -> int:
    """Fill the quarters Yahoo did not bring; return how many were added.

    Nothing is fetched when the table already holds what it should, which is the usual case
    after the first run, and nothing is fetched for an asset whose series cannot be extended:
    a fund, an index and an ETF carry no income statement, and asking for one on every
    enrichment is a request that never pays off.
    """
    wanted = minimum_quarters()
    if wanted <= 0:
        return 0
    # Synchronous database work goes through the worker pool: a query that waits for a
    # connection would otherwise stall every other request on this event loop.
    known = await run_sync(stored_quarters, db_service, asset_id)
    if not known:
        # No income statement at all: this listing is not an equity with statements, so there is
        # no series to extend. This is what keeps an ETF from costing a request per view.
        logger.debug("[%s] %s: no income statement stored, not asked", PROVIDER_NAME, ticker)
        return 0
    if len(known) >= wanted:
        return 0
    if in_cooldown(asset_id, ticker):
        logger.debug("[%s] %s: an earlier attempt added nothing, waiting", PROVIDER_NAME, ticker)
        return 0
    page = await StockAnalysisQuarters().quarters(ticker)
    if page is None or not page.periods:
        cool_down(asset_id, ticker)
        return 0
    stored_currency = next((value for value in known.values() if value), None)
    if stored_currency is None or page.currency != stored_currency:
        # The page may sit on another instrument, or report in another currency: mixing two
        # currencies in one series is worse than a series one quarter short, and the write is
        # insert-only, so a wrong row stays.
        logger.warning(
            "[%s] %s: the page states %s, the stored statements %s; not written",
            PROVIDER_NAME,
            ticker,
            page.currency,
            stored_currency,
        )
        cool_down(asset_id, ticker)
        return 0
    rows = as_rows(asset_id, page.periods, page.currency, known)
    if not rows:
        logger.debug("[%s] %s: no quarter left to add", PROVIDER_NAME, ticker)
        cool_down(asset_id, ticker)
        return 0
    # The list above only saves rows; the insert is what keeps a stored period untouched when
    # another enrichment added it while this page was in flight.
    added = await run_sync(insert_rows, db_service, rows)
    if added == 0:
        cool_down(asset_id, ticker)
    logger.info(
        "[%s] %s: %d quarter(s) added (the table held %d)",
        PROVIDER_NAME,
        ticker,
        added,
        len(known),
    )
    return added
