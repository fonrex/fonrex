#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MSNFinanceNewsProvider — the news of a share gathered by MSN Finance.

The stock page of msn.com is a JavaScript application: its server-rendered HTML
holds no article. In the browser, the news of a listing come from a JSON service,
which answers a script directly:

* the autosuggest of ``services.bingapis.com`` turns the symbol into the MSN
  identifier of the listing (``a1mou2`` for Apple on the Nasdaq), chosen with
  ``select_listing`` of ``Msn_provider`` (the place of the Yahoo suffix, never
  another company of the same symbol); a ``provider_url`` of msn.com holding
  ``/fi-<id>`` skips the search;
* ``assets.msn.com/service/MSN/Feed/me`` gives the feed of that listing.

When MSN has few stories on a listing, the feed is padded with general market
stories: only the cards tagged with the identifier (``financeMetadata.stocks``)
are kept. The ``apikey`` is the public key of the finance components, shared with
``MsnProvider`` and replaced by ``MSN_FINANCE_API_KEY``.
"""

import logging
from datetime import datetime, timezone
from typing import Any, List, Optional

from financials.providers.base import BaseFinancialProvider, ProviderSession
from financials.providers.Msn_provider import (
    MsnProvider,
    api_key,
    listing_query,
    sec_id_from_url,
    select_listing,
)
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)

FEED_URL = "https://assets.msn.com/service/MSN/Feed/me"
MARKET = "en-us"
# The feed answers at most this many cards a page.
MAX_CARDS = 30
_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://www.msn.com",
    "Referer": "https://www.msn.com/",
}


class MSNFinanceNewsProvider(BaseFinancialProvider):
    name = "msn_finance"
    timeout = 8.0

    async def fetch(
        self,
        ticker: str = None,
        isin: str = None,
        provider_url: str = None,
        limit: int = 20,
        **kwargs,
    ) -> List[RawNewsItem]:
        sec_id = sec_id_from_url(provider_url)
        if not sec_id and not ticker:
            # The autosuggest does not know ISINs: nothing to search.
            return []

        async with self._session(headers=self._get_headers(_HEADERS)) as client:
            if not sec_id:
                sec_id = await self._search_sec_id(client, ticker)
                if not sec_id:
                    return []
            cards = await self._feed(client, sec_id, limit)

        items: List[RawNewsItem] = []
        for card in cards:
            item = self._to_item(card, sec_id)
            if item is not None:
                items.append(item)
            if len(items) >= limit:
                break
        return items

    # ── MSN services ─────────────────────────────────────────────────────────

    async def _search_sec_id(self, client: ProviderSession, ticker: str) -> Optional[str]:
        symbol, _country = listing_query(ticker)
        response = await client.get(
            MsnProvider.SEARCH_API, params={"query": symbol, "count": 10, "market": MARKET}
        )
        if response.status_code != 200:
            logger.debug("[msn_finance] autosuggest: HTTP %s for %s", response.status_code, ticker)
            return None
        data = _object(_json(response))
        listing = select_listing(_object(data.get("data")).get("stocks"), ticker)
        if listing is None:
            logger.debug("[msn_finance] no listing of %s in the autosuggest", ticker)
            return None
        return str(listing["SecId"])

    async def _feed(self, client: ProviderSession, sec_id: str, limit: int) -> list:
        params = {
            "$top": str(min(max(limit, 10), MAX_CARDS)),
            "DisableTypeSerialization": "true",
            "apikey": api_key(),
            "cm": MARKET,
            "contentType": "article",
            "entityids": sec_id,
            "it": "web",
            "ocid": "finance-data-feeds",
            "query": "finance_stock",
            "queryType": "myfeed",
            "responseSchema": "cardview",
            "scn": "ANON",
            "timeOut": "3000",
            "wrapodata": "false",
        }
        response = await client.get(FEED_URL, params=params)
        if response.status_code != 200:
            logger.debug("[msn_finance] feed: HTTP %s for %s", response.status_code, sec_id)
            return []
        cards = _object(_json(response)).get("subCards")
        return cards if isinstance(cards, list) else []

    # ── Cards ────────────────────────────────────────────────────────────────

    def _to_item(self, card: Any, sec_id: str) -> Optional[RawNewsItem]:
        """A card of the feed, or ``None`` when it is not about the listing."""
        if not isinstance(card, dict) or not _tags(card, sec_id):
            return None
        title = _text(card.get("title"))
        url = _text(card.get("url"))
        if not title or not url:
            return None
        provider = card.get("provider")
        source = _text(provider.get("name")) if isinstance(provider, dict) else _text(provider)
        locale = _text(card.get("locale")) or MARKET
        return RawNewsItem(
            title=title,
            url=url,
            summary=_text(card.get("abstract")),
            source=source,
            published_at=self._parse_msn_date(card.get("publishedDateTime")),
            image_url=self._extract_image(card),
            language=locale.split("-")[0].lower(),
            provider=self.name,
        )

    def _parse_msn_date(self, date_str: Optional[str]) -> Optional[datetime]:
        if not date_str:
            return None
        try:
            parsed = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _extract_image(self, card: dict) -> Optional[str]:
        images = card.get("images")
        if isinstance(images, list):
            for image in images:
                if isinstance(image, dict) and _text(image.get("url")):
                    return _text(image.get("url"))
        # Older card shapes: imageUrl, image.url, thumbnail.url / thumbnail.imageUrl.
        for key in ("image", "thumbnail"):
            nested = _object(card.get(key))
            url = _text(nested.get("url")) or _text(nested.get("imageUrl"))
            if url:
                return url
        return _text(card.get("imageUrl"))


def _tags(card: dict, sec_id: str) -> bool:
    """Tell whether a card is tagged with the MSN identifier of the listing."""
    stocks = _object(card.get("financeMetadata")).get("stocks")
    return any(
        isinstance(stock, dict) and stock.get("stockId") == sec_id
        for stock in (stocks if isinstance(stocks, list) else [])
    )


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    return text or None
