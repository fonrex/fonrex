"""FredCsvProvider — series of FRED (St. Louis Fed) read as CSV, without key.

Source: FRED, Federal Reserve Bank of St. Louis (https://fred.stlouisfed.org). The graph
download of a series answers a CSV without key::

    https://fred.stlouisfed.org/graph/fredgraph.csv?id=A001RD3A086NBEA&cosd=1929-01-01

    observation_date,A001RD3A086NBEA
    1968-01-01,18.246

Fonrex reads one series this way: the implicit price deflator of the US gross national
product (``A001RD3A086NBEA``, annual, index 2017 = 100, from 1929, published by the BEA),
the price-level index of the size term of Ohlson's O-score (1968 = 100 there). A value
FRED does not have is written ``.``: it is skipped, never read as zero. Each year is kept
as an observation of the area ``USA`` dated by its first day. An answer that is not this
CSV is refused, never ignored, so that a change of FRED is seen.

``macro/fred_service.py`` reads FRED differently (its API, with ``FRED_API_KEY``) and keeps
the last value of a rate only; this provider needs no key and gives the whole series.
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import date
from decimal import Decimal, InvalidOperation

from financials.providers.base import BaseFinancialProvider
from financials.providers.oecd import ShortRate

logger = logging.getLogger(__name__)

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
GNP_DEFLATOR = "A001RD3A086NBEA"  # GNP implicit price deflator, annual, 2017 = 100
AREA = "USA"
SOURCE = "FRED, GNP implicit price deflator, BEA (https://fred.stlouisfed.org)"
# The date column: "observation_date" since 2025, "DATE" before.
_DATE_COLUMNS = ("observation_date", "DATE")
# An index of a few hundred at most; beyond this the answer is not read.
_LARGEST_INDEX = Decimal(100_000)


class FredError(ValueError):
    """An answer of FRED could not be read: nothing of it is kept."""


def series_params(series: str, start: date) -> dict[str, str]:
    """The query of a series from the day ``start``."""
    return {"id": series, "cosd": start.isoformat()}


def _day(cell: str, line: int) -> date:
    try:
        return date.fromisoformat(cell.strip())
    except ValueError as error:
        raise FredError(f"line {line}: {cell!r} is not a day such as 1968-01-01") from error


def _index(cell: str, line: int) -> Decimal | None:
    text = cell.strip()
    if text in ("", "."):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise FredError(f"line {line}: {text!r} is not a number") from error
    if not value.is_finite() or not 0 < value < _LARGEST_INDEX:
        raise FredError(f"line {line}: {text!r} is not an index")
    return value


def parse_fred_csv(text: str, series: str) -> list[ShortRate]:
    """Read a CSV answer of FRED: the observations of ``series``, oldest first."""
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    header = [cell.strip() for cell in rows[0]] if rows else []
    if len(header) != 2 or header[0] not in _DATE_COLUMNS or header[1] != series:
        shown = text.strip()[:60].replace("\r", " ").replace("\n", " ")
        raise FredError(f"the answer is not the CSV of {series}: {shown!r}")
    observations: dict[date, ShortRate] = {}
    for line, row in enumerate(rows[1:], start=2):
        if not row:
            continue
        if len(row) != 2:
            raise FredError(f"line {line}: {len(row)} cells for 2 columns")
        day = _day(row[0], line)
        if (day.month, day.day) != (1, 1):
            # An annual series of FRED dates a year by its first day: another day is not
            # the series asked, and would be stored as a second period of its year.
            raise FredError(f"line {line}: {day} is not the first day of a year")
        value = _index(row[1], line)
        if value is None:
            continue
        if day in observations:
            raise FredError(f"line {line}: {day} is given twice")
        observations[day] = ShortRate(AREA, day, value)
    return [observations[day] for day in sorted(observations)]


class FredCsvProvider(BaseFinancialProvider):
    """Series of FRED read as CSV, without key."""

    name = "FRED"
    timeout = 60.0

    async def gnp_deflator(self, start: date) -> list[ShortRate] | None:
        """The GNP implicit price deflator from the year of ``start``; ``None`` when FRED
        did not answer. An answer that cannot be read raises ``FredError``."""
        first = date(start.year, 1, 1)
        text = await self._get(FRED_CSV_URL, params=series_params(GNP_DEFLATOR, first))
        if text is None:
            return None
        return parse_fred_csv(text, GNP_DEFLATOR)
