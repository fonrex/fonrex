#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
GoogleFinanceNewsProvider — News aggregated by Google Finance.

Google Finance (the "FinHubUi" application) renders the "News stories" of a quote
page on the server: the cards are in the HTML document itself, no data request
carries them. Each card is an external link (``target="_blank"``) next to a header
holding the favicon of the publisher, its name and a relative date.

The quote page is ``/finance/quote/SYMBOL:EXCHANGE``. The exchange is resolved,
in order, from the stored mapping (URL or ``SYMBOL:EXCHANGE`` ticker), the Yahoo
suffix of the ticker, the exchange of the listing, the ISIN (search service of the
site), and for a bare US ticker NASDAQ then the search service. The suffix comes
before the exchange: the exchange may be the one of the asset rather than of the
listing, and ``SAP.DE`` must stay in Frankfurt. A mapping Google does not know is
resolved again from the ticker; a listing on a non-US place the table does not
know is never read as a US ticker.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from urllib.parse import urlsplit

import httpx
from selectolax.parser import HTMLParser, Node

from database.ticker_suffix import PLACES
from financials.providers.base import BaseFinancialProvider, ProviderSession
from financials.providers.GoogleFinance_provider import GoogleFinanceProvider
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)

# Yahoo suffix -> Google Finance exchange code.
GOOGLE_EXCHANGE_MAP: dict = {
    "PA": "EPA",
    "AS": "AMS",
    "BR": "EBR",
    "LS": "ELI",
    "DE": "ETR",
    "F": "FRA",
    "L": "LON",
    "MI": "BIT",
    "MC": "BME",
    "ST": "STO",
    "HE": "HEL",
    "VI": "VIE",
    "CO": "CPH",
    "OL": "OSL",
    "SW": "SWX",
    "TO": "TSE",
    "AX": "ASX",
    "HK": "HKG",
    "T": "TYO",
}

# Exchange of a listing (MIC, Yahoo or Google code) -> Google Finance exchange code.
# The codes of each suffixed place come from database/ticker_suffix.py.
LISTING_EXCHANGE_TO_GOOGLE: dict = {
    code: GOOGLE_EXCHANGE_MAP[suffix]
    for suffix, place in PLACES.items()
    if suffix in GOOGLE_EXCHANGE_MAP
    for code in place.exchanges
}
LISTING_EXCHANGE_TO_GOOGLE.update(
    {
        **{code: "NYSE" for code in ("NYSE", "NYQ", "XNYS")},
        **{code: "NASDAQ" for code in ("NASDAQ", "NMS", "NGM", "NCM", "NAS", "XNAS")},
        **{code: "NYSEARCA" for code in ("NYSEARCA", "PCX", "ARCX", "ARCA")},
        **{code: "NYSEAMERICAN" for code in ("NYSEAMERICAN", "ASE", "XASE", "AMEX")},
        **{code: "BATS" for code in ("BATS", "BTS", "BZX")},
        **{code: "OTCMKTS" for code in ("OTCMKTS", "OTC", "PNK", "PINK")},
    }
)

# Hosts whose links are never news: Google itself (any country domain) and the
# reference sources of a page. A host matches a domain or one of its subdomains.
_INTERNAL_DOMAINS = ("gstatic.com", "googleapis.com", "youtube.com", "wikipedia.org")
_QUOTE_PATH = re.compile(r"^/finance/quote/([A-Za-z0-9.\-_^]+):([A-Za-z0-9]+)/?$")
_SYMBOL_EXCHANGE = re.compile(r"[A-Za-z0-9.\-_^]+:[A-Za-z0-9]+")
# A symbol put in the path of the quote page: no "/", "?", "#" or "%" can reach the URL.
_SYMBOL = re.compile(r"[A-Za-z0-9.\-_^]+")
# A mapping ticker in either order (IBM:NYSE, NYSE:BRK.B), checked again once ordered.
_EITHER_ORDER = re.compile(r"[A-Za-z0-9.\-_^]+:[A-Za-z0-9.\-_^]+")

# Only its ticker normalization is used: one instance, not one per call.
_QUOTES = GoogleFinanceProvider()

_MONTHS = {
    name: index
    for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_UNITS = {
    "minute": timedelta(minutes=1),
    "min": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "heure": timedelta(hours=1),
    "h": timedelta(hours=1),
    "day": timedelta(days=1),
    "jour": timedelta(days=1),
    "week": timedelta(weeks=1),
    "semaine": timedelta(weeks=1),
    "month": timedelta(days=30),
    "mois": timedelta(days=30),
    "year": timedelta(days=365),
    "an": timedelta(days=365),
}
_ENGLISH_AGO = re.compile(r"^(\d+|an?|one)\s+(minute|min|hour|day|week|month|year)s?\s+ago$")
_FRENCH_AGO = re.compile(r"^il y a\s+(\d+|une?)\s+(minute|min|heure|h|jour|semaine|mois|an)s?$")


def _is_internal_host(host: str) -> bool:
    """Google (www.google.com, news.google.fr…) or a reference domain, not a publisher.

    Read label by label: ``notgoogle.com`` is a publisher, ``google.fr`` is not.
    """
    labels = host.split(".")
    if "google" in labels[:-1]:
        return True
    return any(host == domain or host.endswith("." + domain) for domain in _INTERNAL_DOMAINS)


class GoogleFinanceNewsProvider(BaseFinancialProvider):
    name = "google_finance"
    # The stored mappings of this site are named "GoogleFinance" (import_assets.py).
    mapping_key = "googlefinance"
    timeout = 10.0
    QUOTE_URL = "https://www.google.com/finance/quote/{quote}?hl=en"

    async def fetch(
        self,
        ticker: str = None,
        isin: str = None,
        provider_url: str = None,
        provider_ticker: str = None,
        exchange: str = None,
        limit: int = 20,
        **kwargs,
    ) -> List[RawNewsItem]:
        async with self._session(headers=self._get_headers(self._english())) as client:
            mapped = self._mapped_quote(provider_url, provider_ticker)
            html = await self._quote_page(client, mapped) if mapped else None
            if mapped is None or (html and GoogleFinanceProvider.is_not_found_page(html)):
                if mapped is not None:
                    # A wrong or stale mapping (BRK:NYSE for BRK.B) must not hide the news.
                    logger.info(
                        "[%s] mapping %s unknown to Google, resolving %s", self.name, mapped, ticker
                    )
                html = await self._resolved_page(client, ticker, isin, exchange, tried=mapped)

        if not html or GoogleFinanceProvider.is_not_found_page(html):
            return []
        return self._parse_html(html)[:limit]

    async def _resolved_page(
        self,
        client: ProviderSession,
        ticker: Optional[str],
        isin: Optional[str],
        exchange: Optional[str],
        tried: Optional[str] = None,
    ) -> Optional[str]:
        """Quote page found from the ticker, the exchange of the listing and the ISIN.

        ``tried`` is a quote already requested (the mapping): it is not asked twice.
        """
        quote = self._ticker_quote(ticker, exchange)
        us_isin = bool(isin) and isin.strip().upper().startswith("US")
        if quote is None and isin and GoogleFinanceProvider._is_isin(isin):
            isin = isin.strip().upper()
            listings = await GoogleFinanceProvider.search_listings(client, isin)
            quote = GoogleFinanceProvider._pick_listing(listings or [], isin)
            if quote is None and not us_isin:
                # A bare ticker of a non-US instrument must not be read as a US one.
                return None
        if quote is None:
            if exchange and exchange.strip() and not us_isin:
                # A listing on a place this table does not know (Dublin, Warsaw…) is
                # not a US one: its bare ticker may name another company in New York.
                return None
            return await self._us_page(client, ticker, tried=tried)
        if quote == tried:
            return None
        return await self._quote_page(client, quote)

    @staticmethod
    def _english() -> dict:
        # English dates ("3 hours ago") whatever the market: the articles are the same.
        return {"Accept-Language": "en-US,en;q=0.9"}

    # ── symbol resolution ─────────────────────────────────────────────────────

    def _mapped_quote(
        self, provider_url: Optional[str], provider_ticker: Optional[str]
    ) -> Optional[str]:
        """SYMBOL:EXCHANGE of the stored mapping (URL, then ticker), or None."""
        return self._quote_from_url(provider_url) or self._quote_from_mapping_ticker(
            provider_ticker
        )

    def _ticker_quote(self, ticker: Optional[str], exchange: Optional[str]) -> Optional[str]:
        """SYMBOL:EXCHANGE from the Yahoo suffix, else the exchange of the listing, or None."""
        if not ticker or not _SYMBOL.fullmatch(ticker.strip()):
            return None
        symbol, google_exchange = self._resolve_suffix(ticker)
        if google_exchange is None and exchange:
            google_exchange = LISTING_EXCHANGE_TO_GOOGLE.get(exchange.strip().upper())
        return f"{symbol}:{google_exchange}" if google_exchange else None

    @staticmethod
    def _quote_from_mapping_ticker(provider_ticker: Optional[str]) -> Optional[str]:
        """SYMBOL:EXCHANGE of a mapping ticker written in either order, or None.

        ``IBM:NYSE`` and ``NYSE:IBM`` (the format of get_google_ticker) give
        ``IBM:NYSE``; ``NYSE:BRK.B`` gives ``BRK.B:NYSE``. A plain ticker is not one.
        """
        if not provider_ticker:
            return None
        candidate = provider_ticker.strip().upper()
        if not _EITHER_ORDER.fullmatch(candidate):
            return None
        quote = _QUOTES._normalize_ticker(candidate)
        return quote if _SYMBOL_EXCHANGE.fullmatch(quote) else None

    @staticmethod
    def _quote_from_url(provider_url: Optional[str]) -> Optional[str]:
        """SYMBOL:EXCHANGE of a Google Finance quote URL; any other URL is ignored."""
        if not provider_url:
            return None
        try:
            parts = urlsplit(provider_url.strip())
            # urlsplit reads the port only when asked: ":bad" or ":99999" raise here.
            port = parts.port
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or parts.hostname not in (
            "www.google.com",
            "google.com",
        ):
            return None
        if port is not None or parts.username or parts.password:
            return None
        match = _QUOTE_PATH.match(parts.path)
        return f"{match.group(1)}:{match.group(2)}" if match else None

    @staticmethod
    def _resolve_suffix(ticker: str) -> tuple[str, Optional[str]]:
        """(symbol, Google exchange) of a Yahoo ticker; the exchange is None without a known suffix.

        ``AIR.PA`` -> ("AIR", "EPA"). ``BRK.B`` keeps its share class: ("BRK.B", None).
        """
        normalized = ticker.strip().upper()
        symbol, dot, suffix = normalized.rpartition(".")
        if dot and symbol and suffix in GOOGLE_EXCHANGE_MAP:
            return symbol, GOOGLE_EXCHANGE_MAP[suffix]
        return normalized, None

    # ── requests ──────────────────────────────────────────────────────────────

    async def _quote_page(self, client: ProviderSession, quote: str) -> Optional[str]:
        try:
            response = await client.get(self.QUOTE_URL.format(quote=quote))
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            # Every retry failed: no news, like the providers reading through _get.
            logger.warning("[%s] %s → network error: %s", self.name, quote, exc)
            return None
        if response.status_code != 200:
            logger.warning("[%s] %s → HTTP %d", self.name, quote, response.status_code)
            return None
        return response.text

    async def _us_page(
        self, client: ProviderSession, ticker: Optional[str], tried: Optional[str] = None
    ) -> Optional[str]:
        """Page of a bare ticker without exchange: NASDAQ, else the search service.

        A real quote page without news stops here. Only Google's "no such quote"
        page leads to the search, which names the US exchange of the symbol (NYSE,
        NYSEARCA, BATS…); when the search does not answer, NYSE is tried. A quote
        already requested (``tried``, the mapping) is not asked again.
        """
        if not ticker or not _SYMBOL.fullmatch(ticker.strip()):
            return None
        symbol = ticker.strip().upper()
        nasdaq = f"{symbol}:NASDAQ"
        if nasdaq != tried:
            html = await self._quote_page(client, nasdaq)
            if not html or not GoogleFinanceProvider.is_not_found_page(html):
                return html
        listings = await GoogleFinanceProvider.search_listings(client, symbol)
        if listings is None:
            # The search did not answer: NYSE holds most of the other US stocks.
            quote: Optional[str] = f"{symbol}:NYSE"
        else:
            # No US listing of this exact symbol: an unknown ticker stops here.
            quote = GoogleFinanceProvider.pick_us_listing(listings, symbol)
        if quote is None or quote == tried:
            return None
        return await self._quote_page(client, quote)

    # ── parsing HTML ──────────────────────────────────────────────────────────

    def _parse_html(self, html: str) -> List[RawNewsItem]:
        """News cards of a quote page, in the order of the page, without duplicates.

        A card is anchored on its structure rather than on its obfuscated classes:
        an external article link whose parent also holds a header with the
        publisher (favicon ``img[alt]`` or name) and the date after a "·".
        """
        items: List[RawNewsItem] = []
        seen: set[str] = set()
        for link in HTMLParser(html).css('a[href][target="_blank"]'):
            url = (link.attributes.get("href") or "").strip()
            if url in seen or not self._is_article_url(url):
                continue
            header = self._card_header(link)
            title = " ".join(link.text(separator=" ").split())
            if header is None or len(title) < 5:
                continue
            seen.add(url)
            source, date_text = self._read_header(header)
            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    source=source,
                    published_at=self._parse_relative_date(date_text),
                    language="en",
                    provider=self.name,
                )
            )
        return items

    @staticmethod
    def _is_article_url(url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return False
        if _is_internal_host(host):
            return False
        return parts.path not in ("", "/")

    @staticmethod
    def _card_header(link: Node) -> Optional[Node]:
        """The header next to the link: the sibling holding a favicon or a "·"."""
        parent = link.parent
        for sibling in parent.iter() if parent is not None else ():
            if sibling.mem_id == link.mem_id:
                continue
            if sibling.css_first('img[src*="faviconV2"]') is not None or "·" in sibling.text():
                return sibling
        return None

    @staticmethod
    def _read_header(header: Node) -> tuple[Optional[str], str]:
        """(publisher, date text) of a card header: "Benzinga · 13 hours ago".

        The text nodes are read too: the name or the date may sit right in the
        header, next to a favicon or a ``<span>·</span>``. When the "·" is not a
        node of its own ("Reuters · 2 hours ago" in one node), the text is split
        around it.
        """
        texts = [
            text
            for text in (node.text(strip=True) for node in header.iter(include_text=True))
            if text
        ]
        if "·" in texts:
            dot = texts.index("·")
            before, after = texts[:dot], texts[dot + 1 :]
        elif "·" in " ".join(texts):
            pieces = [piece.strip() for piece in " ".join(texts).split("·")]
            before, after = [p for p in pieces[:1] if p], [p for p in pieces[1:] if p]
        else:
            before, after = texts, []
        source = before[0] if before else None
        if source is None:
            favicon = header.css_first("img[alt]")
            alt = (favicon.attributes.get("alt") or "").strip() if favicon is not None else ""
            source = alt or None
        return source, (after[-1] if after else "")

    # ── date parsing ──────────────────────────────────────────────────────────

    def _parse_relative_date(
        self, time_str: str, now: Optional[datetime] = None
    ) -> Optional[datetime]:
        """
        Parse the dates of Google Finance into UTC datetimes.

        "just now", "1 minute ago", "3 hours ago", "yesterday", "2 days ago",
        "1 week ago", "2 months ago", "May 16" (the last May 16), "Jan 15, 2025",
        and the French forms ("il y a 13 heures", "hier") should a page come in French.
        """
        if not time_str:
            return None
        now = now or datetime.now(tz=timezone.utc)
        s = " ".join(time_str.strip().lower().split())

        if s in ("just now", "now", "à l'instant"):
            return now
        if s in ("yesterday", "hier"):
            return now - timedelta(days=1)

        match = _ENGLISH_AGO.match(s) or _FRENCH_AGO.match(s)
        if match:
            count = int(match.group(1)) if match.group(1).isdigit() else 1
            return now - count * _UNITS[match.group(2)]

        match = re.match(r"([a-z]+)\.?\s+(\d{1,2}),?\s*(\d{4})?$", s)
        month = _MONTHS.get(match.group(1)[:3]) if match else None
        if not match or not month:
            return None
        year = int(match.group(3)) if match.group(3) else now.year
        try:
            date = datetime(year, month, int(match.group(2)), tzinfo=timezone.utc)
        except ValueError:
            return None
        if not match.group(3) and date > now:
            # "Dec 30" read on January 2 is last year's.
            try:
                date = date.replace(year=year - 1)
            except ValueError:
                return None
        return date
