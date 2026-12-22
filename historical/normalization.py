"""Normalization rules for external OHLCV bars."""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


def normalize_bars(
    bars: list[dict[str, Any]],
    asset_id: int,
    listing_id: int | None,
    resolution: str,
) -> list[dict[str, Any]]:
    """Normalize, validate and deduplicate external OHLCV bars, given oldest first.

    A session without a price has no bar. The dividend or split Yahoo gives for it goes
    to the next bar, the first one traded without the dividend.
    """
    normalized = []
    waiting = _Waiting(listing_id)
    seen_timestamps = set()
    for bar in bars:
        timestamp = bar["timestamp"]
        if timestamp in seen_timestamps:
            continue
        seen_timestamps.add(timestamp)

        open_price = bar["open"]
        high = bar["high"]
        low = bar["low"]
        close = bar["close"]
        if any(pd.isna(value) for value in (open_price, high, low, close)):
            waiting.keep(bar, resolution)
            continue
        bar = waiting.give(bar)
        if high < low:
            high, low = low, high
        high = max(open_price, high, low, close)
        low = min(open_price, high, low, close)
        volume = max(0, bar["volume"]) if bar["volume"] is not None else 0

        normalized.append(
            {
                "time": timestamp,
                "asset_id": asset_id,
                "asset_listing_id": listing_id,
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                # The close adjusted for splits and dividends, when the source gives
                # one (Yahoo); readers fall back on the close otherwise.
                "adj_close": _adjusted_close(bar),
                "volume": volume,
                "resolution": resolution,
                "adjusted": bar.get("adjusted", True),
                "source": bar.get("source", "unknown"),
                "dividend": _dividend(bar, close, listing_id, resolution),
                "split_ratio": _split_ratio(bar, listing_id, resolution),
            }
        )
    waiting.report()
    return normalized


class _Waiting:
    """The dividend and split of sessions without a price, until the next bar."""

    def __init__(self, listing_id: int | None):
        self.listing_id = listing_id
        self._clear()

    def _clear(self) -> None:
        self.dividend = 0.0
        self.split_ratio = 0.0
        self.since: Any = None

    def keep(self, bar: dict[str, Any], resolution: str) -> None:
        dividend = _known(bar.get("dividend"), resolution) or 0.0
        ratio = _known(bar.get("split_ratio"), resolution) or 0.0
        if dividend <= 0 and ratio <= 0:
            return
        self.dividend += max(dividend, 0.0)
        if ratio > 0:
            self.split_ratio = (self.split_ratio or 1.0) * ratio
        self.since = self.since or bar["timestamp"]

    def give(self, bar: dict[str, Any]) -> dict[str, Any]:
        """``bar`` with what was waiting for it."""
        if self.since is None:
            return bar
        logger.info(
            "Listing %s: dividend %s and split %s of %s, a session without a price, kept on %s",
            self.listing_id,
            self.dividend,
            self.split_ratio,
            f"{self.since:%Y-%m-%d}",
            f"{bar['timestamp']:%Y-%m-%d}",
        )
        completed = dict(bar)
        if self.dividend:
            own = bar.get("dividend")
            completed["dividend"] = self.dividend + (0.0 if own is None or pd.isna(own) else own)
        if self.split_ratio:
            completed["split_ratio"] = self.split_ratio * (bar.get("split_ratio") or 1.0)
        self._clear()
        return completed

    def report(self) -> None:
        if self.since is not None:
            logger.warning(
                "Listing %s: dividend %s and split %s of %s not stored yet: no price since",
                self.listing_id,
                self.dividend,
                self.split_ratio,
                f"{self.since:%Y-%m-%d}",
            )


def _adjusted_close(bar: dict[str, Any]) -> float | None:
    value = bar.get("adj_close")
    if value is None or pd.isna(value):
        return None
    return value


def _known(value: Any, resolution: str) -> float | None:
    """A corporate action of a daily bar, or ``None`` when it is unknown.

    A weekly or monthly bar carries none: the dividends are kept on their session.
    """
    if resolution != "1D" or value is None or pd.isna(value):
        return None
    return float(value)


def _dividend(
    bar: dict[str, Any], close: float, listing_id: int | None, resolution: str
) -> float | None:
    """The dividend per share of the session; an impossible one is unknown, never kept.

    Yahoo sometimes gives a dividend in pounds on a listing in pence, or the reverse,
    about 100 times off. Above the close of its session, it cannot be right.
    """
    dividend = _known(bar.get("dividend"), resolution)
    if dividend is None or 0 <= dividend <= close:
        return dividend
    logger.warning(
        "Listing %s, %s: dividend of %s refused (close %s)",
        listing_id,
        f"{bar['timestamp']:%Y-%m-%d}",
        dividend,
        close,
    )
    return None


def _split_ratio(bar: dict[str, Any], listing_id: int | None, resolution: str) -> float | None:
    ratio = _known(bar.get("split_ratio"), resolution)
    if ratio is None or ratio >= 0:
        return ratio
    logger.warning(
        "Listing %s, %s: split ratio of %s refused",
        listing_id,
        f"{bar['timestamp']:%Y-%m-%d}",
        ratio,
    )
    return None
