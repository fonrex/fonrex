"""OECDProvider — the 3-month and 10-year interest rates of the OECD, every country at once.

Source: the SDMX API of the OECD (https://sdmx.oecd.org, official, free, no key).
The monthly financial indicators of the Short-Term Economic Statistics
(dataflow ``OECD.SDD.STES,DSD_STES@DF_FINMARK,4.0``) give, for each country or
area, the 3-month interbank rate (measure ``IR3TIB``) and the 10-year government
bond yield (measure ``IRLT``), in percent a year. One request returns every
country for one measure, the reference area left empty in the key::

    https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_FINMARK,4.0/
        .M.IR3TIB.PA._Z._Z._Z._Z.N?startPeriod=2026-01&dimensionAtObservation=AllDimensions

(``.M.IRLT.PA...`` for the 10-year yields) with ``Accept:
application/vnd.sdmx.data+csv``: one row per country and month (``REF_AREA``
such as ``CHE``, ``GBR`` or ``EA20`` for the euro area, ``TIME_PERIOD``
``2026-10``, ``OBS_VALUE`` ``-0.0415``). A period without any value answers
HTTP 404 with ``NoRecordsFound``.

The two measures are asked in two requests, so that the failure or the delay of
one does not stop the other. The OECD allows about 60 downloads an hour from
one address, and answers 429 beyond: the provider asks once, without retrying,
and the caller keeps the rates it has. The rates are kept as ratios (``2.63``
becomes ``0.0263``); a row that is not a monthly rate of the measure asked, in
percent, is refused, never ignored, so that a change of the dataflow is seen.

One value beyond ``_LARGEST_PERCENT`` is another matter: the history from 1990 holds
one (``104.31``, seen on 2026-12-23), and refusing the answer for it left every other
country without any rate. Such a month is left out, with a warning naming it; an
answer where most values are beyond is not in percent, and is refused.
"""

from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from financials.providers.base import BaseFinancialProvider

logger = logging.getLogger(__name__)

OECD_API_URL = "https://sdmx.oecd.org/public/rest/data"
DATAFLOW = "OECD.SDD.STES,DSD_STES@DF_FINMARK,4.0"
SHORT_RATE = "IR3TIB"
LONG_RATE = "IRLT"
# What each measure is, as written in the errors.
_MEASURES = {SHORT_RATE: "3-month rate", LONG_RATE: "10-year rate"}
CSV_MEDIA_TYPE = "application/vnd.sdmx.data+csv; charset=utf-8"
SOURCE = (
    "OECD, Short-Term Economic Statistics, 3-month interbank rate and "
    "10-year government bond yield (https://sdmx.oecd.org)"
)

# The columns read; the others (TIME_HORIZ, DECIMALS, BASE_PER...) are not used.
_COLUMNS = ("REF_AREA", "FREQ", "MEASURE", "UNIT_MEASURE", "TIME_PERIOD", "OBS_VALUE")
# A rate is a percent of a few units, a few tens at most; a month beyond this is left out.
_LARGEST_PERCENT = Decimal(100)
_HUNDRED = Decimal(100)
_LARGEST_RATE = _LARGEST_PERCENT / _HUNDRED
_NAMED = 5  # months left out named in a message


class OECDError(ValueError):
    """An answer of the OECD could not be read: nothing of it is kept."""


@dataclass(frozen=True)
class ShortRate:
    """A rate of a country for a month (3-month or 10-year, as asked), as a ratio; the month is
    dated by its first day."""

    area: str
    period: date
    value: Decimal
    status: str | None = None


def _measure(measure: str) -> str:
    if measure not in _MEASURES:
        raise ValueError(f"{measure!r} is not a rate of the OECD: {', '.join(_MEASURES)}")
    return measure


def rates_url(measure: str) -> str:
    """Every reference area, monthly, the rate of ``measure`` in percent a year."""
    return f"{OECD_API_URL}/{DATAFLOW}/.M.{_measure(measure)}.PA._Z._Z._Z._Z.N"


def short_rates_url() -> str:
    return rates_url(SHORT_RATE)


def _period(cell: str, line: int) -> date:
    try:
        year, month = (int(part) for part in cell.strip().split("-"))
        return date(year, month, 1)
    except ValueError as error:
        raise OECDError(f"line {line}: {cell!r} is not a month YYYY-MM") from error


def _rate(cell: str, line: int) -> Decimal | None:
    text = cell.strip()
    if not text:
        return None
    try:
        percent = Decimal(text)
    except InvalidOperation as error:
        raise OECDError(f"line {line}: {text!r} is not a rate") from error
    if not percent.is_finite():
        raise OECDError(f"line {line}: {text!r} is not a rate in percent")
    return percent / _HUNDRED


def _check_left_out(left_out: list[str], kept: int, measure: str) -> None:
    """Say which months are left out; refuse an answer where they are not the exception."""
    if not left_out:
        return
    named = ", ".join(left_out[:_NAMED]) + (", ..." if len(left_out) > _NAMED else "")
    if len(left_out) >= kept:
        raise OECDError(f"{len(left_out)} values are not rates in percent: {named}")
    logger.warning(
        "OECD %s: %d month(s) beyond %s %% left out: %s",
        _MEASURES[measure],
        len(left_out),
        _LARGEST_PERCENT,
        named,
    )


def parse_rates_csv(text: str, measure: str) -> list[ShortRate]:
    """Read an SDMX-CSV answer of the OECD for ``measure``: the rates, by country then month."""
    _measure(measure)
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    header = [cell.strip() for cell in rows[0]] if rows else []
    missing = [column for column in _COLUMNS if column not in header]
    if missing:
        raise OECDError(f"the answer has no column {', '.join(missing)}: {header[:4]}")
    at = {column: header.index(column) for column in header}
    rates: dict[tuple[str, date], ShortRate] = {}
    seen: set[tuple[str, date]] = set()
    left_out: list[str] = []
    for line, row in enumerate(rows[1:], start=2):
        if not row:
            continue
        if len(row) != len(header):
            raise OECDError(f"line {line}: {len(row)} cells for {len(header)} columns")
        kind = (row[at["FREQ"]], row[at["MEASURE"]], row[at["UNIT_MEASURE"]])
        if kind != ("M", measure, "PA"):
            raise OECDError(f"line {line}: {'/'.join(kind)} is not a monthly {_MEASURES[measure]}")
        if "UNIT_MULT" in at and row[at["UNIT_MULT"]].strip() not in ("", "0"):
            raise OECDError(f"line {line}: unit multiplier {row[at['UNIT_MULT']]!r}")
        area = row[at["REF_AREA"]].strip()
        if not area:
            raise OECDError(f"line {line}: no reference area")
        period = _period(row[at["TIME_PERIOD"]], line)
        value = _rate(row[at["OBS_VALUE"]], line)
        if value is None:
            continue
        if (area, period) in seen:
            raise OECDError(f"line {line}: {area} {period:%Y-%m} is given twice")
        seen.add((area, period))
        if abs(value) > _LARGEST_RATE:
            left_out.append(f"{area} {period:%Y-%m} ({row[at['OBS_VALUE']].strip()})")
            continue
        status = (row[at["OBS_STATUS"]].strip() or None) if "OBS_STATUS" in at else None
        rates[(area, period)] = ShortRate(area, period, value, status)
    _check_left_out(left_out, len(rates), measure)
    return [rates[key] for key in sorted(rates)]


def parse_short_rates_csv(text: str) -> list[ShortRate]:
    return parse_rates_csv(text, SHORT_RATE)


class OECDProvider(BaseFinancialProvider):
    """The 3-month and 10-year rates of every country the OECD publishes, one request a measure."""

    name = "OECD"
    timeout = 60.0
    # About 60 downloads an hour: a refusal (429) is not asked again.
    max_retries = 1

    async def short_rates(self, start: date) -> list[ShortRate] | None:
        """The 3-month rates of every country from the month of ``start``."""
        return await self._rates(SHORT_RATE, start)

    async def long_rates(self, start: date) -> list[ShortRate] | None:
        """The 10-year government bond yields of every country from the month of ``start``."""
        return await self._rates(LONG_RATE, start)

    async def _rates(self, measure: str, start: date) -> list[ShortRate] | None:
        """The rates of ``measure``; ``None`` when the OECD did not answer (refused, over its
        limit, or no value for the period).

        An answer that cannot be read raises ``OECDError``: nothing of it is used.
        """
        text = await self._get(
            rates_url(measure),
            headers={"Accept": CSV_MEDIA_TYPE},
            params={
                "startPeriod": f"{start:%Y-%m}",
                "dimensionAtObservation": "AllDimensions",
            },
        )
        if text is None:
            return None
        return parse_rates_csv(text, measure)
