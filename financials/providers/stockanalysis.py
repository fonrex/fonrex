"""StockAnalysis — the quarterly income statement of a listing, read from stockanalysis.com.

Yahoo hands over five or six quarters for a European paper and eight for a US one;
stockanalysis.com publishes twenty - five years - in one plain table, without a key and
without a quota. A trailing-twelve-month comparison needs eight, because it puts one
window against the window before it, and a growth trend over years needs all twenty.

What this module is
-------------------
The reader: the URL of an instrument (:func:`url_for`), the page read into periods
(:func:`parse`), and :class:`StockAnalysisQuarters`, which applies the HTTP policy of the
project and refuses a page it cannot trust. Turning those periods into rows and writing
them belongs to the database side, ``financials/enrichment/stockanalysis_quarters.py``.

It is registered as a specialised provider so that ``/health`` reports an import failure
instead of the source disappearing silently; no ``/fundamental`` call reaches it, because a
fundamentals provider answers with one snapshot of ratios where a quarter cannot come out
of one.

What is deliberately not done
-----------------------------
* **No guessing.** A scale the page does not state, a row that does not line up with its
  dates, a period end without a year, six-month periods: the page is refused rather than
  read on hope.
* **No second number reader.** Cells go through ``parse_number``, the one reader of the
  project, so every page it scrapes is read by the same rules.
"""

from __future__ import annotations

import html as html_module
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import pairwise
from typing import Any

from financials.numbers import parse_number
from financials.providers.base import BaseFinancialProvider

logger = logging.getLogger(__name__)

BASE = "https://stockanalysis.com"

#: Ticker suffix → exchange path on the site. The empty suffix is a US listing.
#: Checked against the site before these were written down: every one of them answers
#: with the income table, and a paper without one carries no second source at all.
EXCHANGES = {
    ".DE": "etr",
    ".F": "fra",
    ".PA": "epa",
    ".AS": "ams",
    ".BR": "bru",
    ".LS": "lis",
    ".MC": "bme",
    ".MI": "bit",
    ".L": "lon",
    ".SW": "swx",
    ".VI": "vie",
    ".ST": "sto",
    ".CO": "cph",
    ".OL": "osl",
    ".HE": "hel",
    ".IR": "ise",
    ".WA": "wse",
    ".PR": "prg",
    ".HK": "hkg",
    ".T": "tyo",
    ".SS": "sha",
    ".SZ": "she",
    ".TO": "tsx",
    ".AX": "asx",
}

#: Row label on the page → column in ``financial_statements``, with the scale that is
#: applied to the published figure. Per-share figures are published as they are.
FIELDS: dict[str, tuple[str, str]] = {
    "Revenue": ("revenue", "scaled"),
    "Gross Profit": ("gross_profit", "scaled"),
    "Operating Income": ("operating_income", "scaled"),
    "EBITDA": ("ebitda", "scaled"),
    "EBIT": ("ebit", "scaled"),
    "Net Income": ("net_income", "scaled"),
    "EPS (Basic)": ("eps_basic", "as_is"),
    "EPS (Diluted)": ("eps_diluted", "as_is"),
    "Shares Outstanding (Basic)": ("shares_basic", "scaled"),
    "Shares Outstanding (Diluted)": ("shares_diluted", "scaled"),
}
#: Columns that hold whole share counts, published in the same millions as the figures.
WHOLE_NUMBER_COLUMNS = frozenset({"shares_basic", "shares_diluted"})

#: "Financials in millions EUR." - the scale of the table, and the currency where the page
#: names one. A page without the scale line is refused: the figures would be written a
#: thousand times too large or too small, and a backfill never revisits them.
SCALE_TEXT = re.compile(r"Financials in (millions|thousands)\b")
CURRENCY_TEXT = re.compile(r"Financials in (?:millions|thousands)\s+([A-Z]{3})\b")
SCALES = {"millions": Decimal(1_000_000), "thousands": Decimal(1_000)}
#: "Sep '26 Sep 30, 2026" - the cell carries the short and the long date; the long one counts.
PERIOD_TEXT = re.compile(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4})")
MONTHS = {
    name: number
    for number, name in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
        start=1,
    )
}

#: Name in logs: a constant, so a test that replaces the class does not also rename the log.
PROVIDER_NAME = "StockAnalysis"

#: A quarterly series steps about 90 days; a semi-annual one (LVMH, Nestlé, most UK and HK
#: issuers) steps about 182. Above this gap the page does not carry quarters, and summing four
#: rows would add up two years.
MAX_QUARTER_DAYS = 120

#: The page weighs about 280 kB. A page far beyond that is refused before it is parsed, so a
#: redirect to some other document is not read as a statement.
MAX_BYTES = 2_000_000


@dataclass(frozen=True)
class Page:
    """One income statement page: its scale, its currency and its quarters."""

    multiplier: Decimal | None
    currency: str | None
    periods: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.periods)


def multiplier_and_currency(page: str) -> tuple[Decimal | None, str | None]:
    """The scale the page announces and the currency it names, if any.

    ``(None, None)`` when the page does not state its scale. There is no default: a table
    published in thousands, read as millions, makes the revenue a thousand times too large,
    and a backfill never revisits a period it has written.
    """
    match = SCALE_TEXT.search(page)
    if match is None:
        return None, None
    currency = CURRENCY_TEXT.search(page)
    return SCALES[match.group(1)], currency.group(1) if currency else None


def figure(text: str) -> Decimal | None:
    """A table cell as a figure, read by the one number reader of the project.

    ``parse_number`` knows what a cell can carry - a thousands separator, brackets meaning a
    negative, a dash meaning no figure, a currency code that is not a scale - and its rules are
    written once for every page this project scrapes. A second reader here would drift from it.
    """
    value = parse_number(text, decimal=".")
    if value is None:
        return None
    # The reader answers with a float; the column expects the exact figure the page displays.
    return Decimal(str(value))


def period_end_of(cell: str) -> date | None:
    """The period end of a "Period Ending" cell, or None when it carries no full date."""
    match = PERIOD_TEXT.search(html_module.unescape(cell or ""))
    if match is None or match.group(1) not in MONTHS:
        return None
    try:
        return date(int(match.group(3)), MONTHS[match.group(1)], int(match.group(2)))
    except ValueError:
        return None


def _cells(row: str) -> list[str]:
    """The text of each cell, with the entities the page writes resolved.

    The site carries ``&minus;`` for a negative figure and ``&nbsp;`` inside a thousands
    separator; ``parse_number`` reads neither, so an unresolved cell would come back as no
    figure at all and the quarter would lose that field without a word.
    """
    found = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
    return [html_module.unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in found]


def parse(page: str) -> Page:
    """Read the quarters of an income statement page, newest first.

    The page has two tables: the statement itself and a block of ratios that repeats the
    quarter columns. Each table is read on its own, so a row is attached to the dates above it
    in the same table - never to the dates of the other block. A row whose cell count does not
    match those dates is refused: a column read one place off would put one quarter's figures
    under another's date without ever raising.
    """
    multiplier, currency = multiplier_and_currency(page)
    if multiplier is None:
        return Page(multiplier, currency)

    seen: dict[date, dict[str, str]] = {}
    for table in re.split(r"<table[^>]*>", page)[1:]:
        rows = [_cells(row) for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)]
        rows = [row for row in rows if row]
        ends: list[date | None] = []
        for row in rows:
            label = row[0]
            cells = row[1:]
            if label == "Period Ending":
                ends = [period_end_of(cell) for cell in cells]
                dates = [end for end in ends if end is not None]
                if len(set(dates)) != len(dates):
                    # One date twice: the page sets the trailing-twelve-month column beside the
                    # quarter it closes with. Keeping the first column would store a year as a
                    # quarter, so this table is not read at all.
                    logger.debug(
                        "stockanalysis: a Period Ending row repeats a date, table refused"
                    )
                    ends = []
                    continue
                for end in dates:
                    seen.setdefault(end, {})
                continue
            if label not in FIELDS or not ends:
                continue
            if len(cells) != len(ends):
                logger.debug(
                    "stockanalysis: row %r has %d cells for %d dates", label, len(cells), len(ends)
                )
                continue
            for end, cell in zip(ends, cells, strict=True):
                if end is not None:
                    seen[end].setdefault(label, cell)

    periods = []
    for end in sorted(seen, reverse=True):
        values: dict[str, Any] = {}
        for label, text in seen[end].items():
            column, scale = FIELDS[label]
            value = figure(text)
            if value is None:
                continue
            if scale == "scaled":
                value *= multiplier
            if column in WHOLE_NUMBER_COLUMNS:
                # A share count is a whole number, and the column is a BigInteger: a Decimal
                # raises on SQLite ("type 'decimal.Decimal' is not supported") and on asyncpg.
                value = int(value)  # type: ignore[assignment]
            values[column] = value
        if "revenue" not in values and "eps_diluted" not in values:
            continue
        periods.append({"period_end": end, **values})
    return Page(multiplier, currency, periods)


#: Characters a ticker stem may carry. Anything else - ``^GSPC``, an empty string, a symbol with
#: a separator - would build a path the site either refuses or answers with another instrument.
STEM_TEXT = re.compile(r"[A-Z0-9][A-Z0-9._-]*\Z")


def periods_are_quarterly(periods: list[dict[str, Any]]) -> bool:
    """Tell whether the page's period ends step like quarters.

    A semi-annual filer (LVMH, Nestlé, most UK, HK and AU issuers) publishes six-month periods.
    Stored as ``period_type="quarterly"`` they make every trailing-twelve-month sum add up two
    years, so such a page is refused instead of written. A single period says nothing about the
    spacing and passes; the page is then judged by the caller's own series.
    """
    ends = sorted(period["period_end"] for period in periods)
    if len(ends) < 2:
        return True
    gaps = [(later - earlier).days for earlier, later in pairwise(ends)]
    return sorted(gaps)[len(gaps) // 2] <= MAX_QUARTER_DAYS


def url_for(ticker: str) -> str | None:
    """The quarterly income statement page of a ticker, or None for a symbol we cannot place.

    A suffix the table does not map is an exchange the site may name differently; asking anyway
    would read the page of another listing. An index (``^GSPC``) and an empty symbol have no
    company page at all.
    """
    symbol = (ticker or "").strip().upper()
    if not symbol or symbol.startswith("^"):
        return None
    stem, _, suffix = symbol.partition(".")
    if not STEM_TEXT.match(stem):
        return None
    if not suffix:
        return f"{BASE}/stocks/{stem.lower()}/financials/income-statement/?p=quarterly"
    exchange = EXCHANGES.get("." + suffix)
    if exchange is None:
        return None
    return f"{BASE}/quote/{exchange}/{stem}/financials/income-statement/?p=quarterly"


class StockAnalysisQuarters(BaseFinancialProvider):
    """Reads the quarterly income statement of one listing.

    Extends the common base for one reason: the HTTP policy of this project - retries,
    User-Agent rotation, the limiter, the optional proxy - must apply here too, and the
    base module is the only place allowed to build a client. It is registered as a
    specialised provider so that ``/health`` reports an import failure, and it is kept out
    of ``PROVIDER_SPECS``: no ``/fundamental`` call reaches it, and a snapshot of ratios is
    not what it answers with.
    """

    name = PROVIDER_NAME
    timeout = 15.0
    max_retries = 2

    async def quarters(self, ticker: str) -> Page | None:
        """The page of a ticker, or None when it cannot be read or carries no quarter."""
        url = url_for(ticker)
        if url is None:
            logger.debug("[%s] no exchange path for %s", self.name, ticker)
            return None
        body = await self._get(url)
        if body is None:
            return None
        # The cap counts bytes, not characters: a page of non-ASCII text is larger than its
        # length suggests, and this guard exists to stop a redirect to some other document.
        if len(body.encode("utf-8")) > MAX_BYTES:
            logger.warning(
                "[%s] page of %s is larger than %d bytes, refused", self.name, ticker, MAX_BYTES
            )
            return None
        page = parse(body)
        if page.multiplier is None:
            # The page does not say whether the table is in millions or thousands. Writing its
            # figures on a guess would persist a wrong scale that no later run corrects.
            logger.warning("[%s] %s: the page states no scale, refused", self.name, ticker)
            return None
        if not page.periods:
            logger.warning("[%s] %s: the table carries no readable quarter", self.name, ticker)
            return None
        if not periods_are_quarterly(page.periods):
            # Six-month periods stored as quarters break every trailing-twelve-month sum.
            logger.warning("[%s] %s: the periods do not step like quarters, refused", self.name, ticker)
            return None
        return page

