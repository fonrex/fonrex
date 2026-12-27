"""The next earnings date in Yahoo's ``info``.

Measured on 20 companies on 2026-12-27 (issue #114):

- ``earningsTimestampStart`` / ``earningsTimestampEnd`` are the next report, on all of them.
  ``earningsTimestamp`` is the *last* report on 9 of them: it is never read.
- ``isEarningsDateEstimate`` tells an estimated date from a published one.
- yfinance's ``Ticker.calendar`` reads the dates in the time zone of the machine, and gave
  every ex-dividend date one day early in New York: it is never read either.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date, datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _exchange_zone(name: object) -> tzinfo:
    if not isinstance(name, str) or not name:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _local_day(value: object, zone: tzinfo) -> date | None:
    """The day of an instant (epoch seconds) at the exchange."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, zone).date()
    except (ValueError, OverflowError, OSError):
        return None


def next_earnings(info: Mapping[str, object]) -> dict[str, date | bool | None]:
    """The stored columns of the next earnings report; all ``None`` when Yahoo gives none.

    The instant is dated at the exchange: a report at 08:30 in Sydney is still the day
    before in UTC.
    """
    zone = _exchange_zone(info.get("exchangeTimezoneName"))
    start = _local_day(info.get("earningsTimestampStart"), zone)
    if start is None:
        return {
            "next_earnings_start": None,
            "next_earnings_end": None,
            "next_earnings_estimated": None,
        }
    end = _local_day(info.get("earningsTimestampEnd"), zone)
    estimated = info.get("isEarningsDateEstimate")
    return {
        "next_earnings_start": start,
        "next_earnings_end": end if end is not None and end >= start else start,
        "next_earnings_estimated": estimated if isinstance(estimated, bool) else None,
    }
