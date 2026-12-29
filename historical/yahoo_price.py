"""The last price Yahoo gives a symbol, read in one request.

yfinance 1.9.0 deprecates ``Ticker.fast_info``. The daily history holds the same
figures: the closes, and the currency and market price of its metadata, which come
with the same answer. ``Ticker.info`` sends three requests for them.
"""

from __future__ import annotations

from dataclasses import dataclass

import yfinance as yf


@dataclass(frozen=True)
class YahooPrice:
    currency: str | None
    last_price: float | None
    previous_close: float | None


def read_yahoo_price(symbol: str) -> YahooPrice:
    """Last price and close of the session before (blocking: call it off the event loop).

    A year of sessions is asked, in one request: a line that trades rarely has no
    bar in the last days. Without any bar, the price is the one of the exchange
    (``regularMarketPrice``). A figure Yahoo does not give is ``None``.
    """
    ticker = yf.Ticker(symbol)
    history = ticker.history(period="1y", auto_adjust=False)
    metadata = ticker.get_history_metadata()
    closes = [] if history.empty else history["Close"].dropna().tolist()
    return YahooPrice(
        currency=metadata.get("currency"),
        last_price=closes[-1] if closes else metadata.get("regularMarketPrice"),
        previous_close=closes[-2] if len(closes) > 1 else None,
    )
