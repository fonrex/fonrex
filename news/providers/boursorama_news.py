#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
BoursoramaNewsProvider — French financial news from Boursorama.

Complements ZoneBourse, with a wide coverage of the French market.

The news of a share are on ``/cours/actualites/<symbol>/`` (``1rPMC`` for LVMH in
Paris, ``AAPL`` for Apple on the NASDAQ), rendered by the server in
``div.c-list-details-news``. The symbol comes from the mapping, else from the search
of ``BoursoramaProvider`` (ISIN first, the listing of the place the ticker names), in
the same session; a page found that way is handed to ``remember_mapping`` once its news page answered. Trackers
have no news tab on Boursorama.
"""

import copy
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup, Tag

from financials.providers.base import BaseFinancialProvider
from financials.providers.boursorama_provider import BoursoramaProvider
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)

PARIS = ZoneInfo("Europe/Paris")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-]*")
# "01.12.2026" and "10:10": the date and the time of an article, in the time of Paris.
_DOTTED_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")

_MONTHS_FR = {
    "janvier": 1,
    "février": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "août": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
}


class BoursoramaNewsProvider(BaseFinancialProvider):
    name = "boursorama"
    mapping_provider_name = "Boursorama"
    # The page of a share belongs to one place (1rPAIR in Paris, 1zAIR on XETRA):
    # the mapping of another listing is never read.
    mapping_scope = "listing"
    timeout = 8.0
    BASE_URL = "https://www.boursorama.com"

    async def fetch(
        self,
        ticker: str = None,
        isin: str = None,
        provider_url: str = None,
        provider_ticker: str = None,
        limit: int = 20,
        remember_mapping: Optional[Callable[[str, str], None]] = None,
        **kwargs,
    ) -> List[RawNewsItem]:
        """
        News from Boursorama: the news tab of the quote page of the share.
        """
        if provider_url and BoursoramaProvider.direct_url(provider_url) is None:
            if BoursoramaProvider.direct_url(provider_url, allow_trackers=True):
                logger.debug("[boursorama] %s is a tracker: no news tab", provider_url)
                return []
        symbol = self._mapped_symbol(provider_url, provider_ticker)
        headers = self._get_headers(
            {
                "Accept-Language": "fr-FR,fr;q=0.9",
                "Referer": self.BASE_URL + "/",
            }
        )
        source: Optional[str] = None  # set when the page comes from a search
        async with self._session(headers=headers) as client:
            if symbol is None:
                page, source = await BoursoramaProvider().resolve_page_url(
                    client, ticker=ticker, isin=isin, equities_only=True
                )
                symbol = BoursoramaProvider.equity_symbol(page)
                if symbol is None:
                    logger.debug("[boursorama] No share page found for %s", ticker or isin)
                    return []

            url = self.news_url(symbol)
            try:
                response = await client.get(url)
            except httpx.HTTPError as exc:
                logger.warning("[boursorama] %s unreachable: %s", url, exc)
                return []
            if response.status_code != 200:
                logger.warning("[boursorama] HTTP %d for %s", response.status_code, url)
                return []
            if remember_mapping is not None and source:
                # Stored once its news page answered: a refused page is searched again.
                remember_mapping(page, source)
            return self._parse(response.text, limit)

    # ── URL building ──────────────────────────────────────────────────────────

    @staticmethod
    def _mapped_symbol(
        provider_url: Optional[str], provider_ticker: Optional[str]
    ) -> Optional[str]:
        """The Boursorama symbol a mapping gives: from its share page, else its ticker."""
        symbol = BoursoramaProvider.equity_symbol(provider_url) if provider_url else None
        if symbol:
            return symbol
        candidate = (provider_ticker or "").strip()
        if candidate and _SYMBOL.fullmatch(candidate):
            return candidate
        return None

    @classmethod
    def news_url(cls, symbol: str) -> str:
        """The news tab of a share: ``https://www.boursorama.com/cours/actualites/1rPMC/``."""
        return f"{cls.BASE_URL}/cours/actualites/{symbol}/"

    # ── parsing ───────────────────────────────────────────────────────────────

    def _parse(self, html: str, limit: int) -> List[RawNewsItem]:
        soup = BeautifulSoup(html, "html.parser")
        lines = soup.select("div.c-list-details-news li.c-list-details-news__line") or soup.select(
            "li.c-list-details-news__line"
        )
        if lines:
            return self._parse_news_list(lines, limit)
        return self._parse_legacy(soup, limit)

    def _parse_news_list(self, lines: List[Tag], limit: int) -> List[RawNewsItem]:
        """The items of ``div.c-list-details-news``: no ``<time>``, the date in two spans."""
        items: List[RawNewsItem] = []
        for line in lines:
            if len(items) >= limit:
                break
            # The first link of an illustrated item wraps its picture: the title is
            # the subject link.
            link = line.select_one("a.c-list-details-news__subject[href]")
            if link is None:
                continue
            title = " ".join(link.get_text(" ").split()) or (link.get("title") or "").strip()
            if len(title) < 5:
                continue

            name = line.select_one(".c-source__name")
            source = " ".join(name.get_text(" ").split()) if name is not None else ""

            items.append(
                RawNewsItem(
                    title=title,
                    url=self._absolute(link["href"]),
                    summary=self._summary(line),
                    image_url=self._image(line),
                    source=source or "Boursorama",
                    published_at=self._published_at(line),
                    language="fr",
                    provider=self.name,
                )
            )
        return items

    def _absolute(self, href: str) -> str:
        return self.BASE_URL + href if href.startswith("/") else href

    def _published_at(self, line: Tag) -> Optional[datetime]:
        """``01.12.2026`` and ``10:10`` (time of Paris) in UTC; another text as a French date."""
        texts = [span.get_text(strip=True) for span in line.select(".c-source__time")]
        day = next((m for m in map(_DOTTED_DATE.fullmatch, texts) if m), None)
        if day is None:
            return self._parse_fr_date(texts[0]) if texts else None
        clock = next((m for m in map(_CLOCK.fullmatch, texts) if m), None)
        hour, minute = (int(clock.group(1)), int(clock.group(2))) if clock else (0, 0)
        try:
            local = datetime(
                int(day.group(3)),
                int(day.group(2)),
                int(day.group(1)),
                hour,
                minute,
                tzinfo=PARIS,
            )
        except ValueError:
            return None
        return local.astimezone(timezone.utc)

    @staticmethod
    def _summary(line: Tag) -> Optional[str]:
        """The summary without its "Lire la suite" link."""
        paragraph = line.select_one("p.c-list-details-news__content")
        if paragraph is None:
            return None
        paragraph = copy.copy(paragraph)
        for link in paragraph.find_all("a"):
            link.decompose()
        text = " ".join(paragraph.get_text(" ").split())
        return text or None

    def _image(self, line: Tag) -> Optional[str]:
        """The picture of the item (lazy-loaded: ``data-src`` first), as an absolute URL."""
        image = line.select_one("img.c-list-details-news__image")
        if image is None:
            return None
        source = (image.get("data-src") or image.get("src") or "").strip()
        if source.startswith("/static/"):
            return self.BASE_URL + source
        return source if source.startswith(("https://", "http://")) else None

    def _parse_legacy(self, soup: BeautifulSoup, limit: int) -> List[RawNewsItem]:
        """Layouts Boursorama used before ``div.c-list-details-news``."""
        items: List[RawNewsItem] = []

        # Boursorama news selectors
        article_containers = (
            soup.select("div.c-list-info-item")
            or soup.select("article.c-article-item")
            or soup.select("div.l-list-news__item")
            or soup.select("li.news-item")
            or soup.select("div.u-news-item")
        )

        for container in article_containers[:limit]:
            link_tag = container.find("a", href=True)
            if not link_tag:
                continue

            url = link_tag["href"]
            if url.startswith("/"):
                url = self.BASE_URL + url

            # Title
            title_tag = container.find(
                class_=re.compile(r"title|headline|link", re.I)
            ) or container.find(["h3", "h4", "h2"])
            title = title_tag.get_text(strip=True) if title_tag else link_tag.get_text(strip=True)
            if not title or len(title) < 5:
                continue

            # Date — the ISO datetime attribute first
            published_at: Optional[datetime] = None
            time_tag = container.find("time")
            if time_tag:
                dt_attr = time_tag.get("datetime")
                if dt_attr:
                    try:
                        published_at = datetime.fromisoformat(dt_attr.replace("Z", "+00:00"))
                        if published_at.tzinfo is None:
                            published_at = published_at.replace(tzinfo=timezone.utc)
                    except ValueError:
                        published_at = self._parse_fr_date(time_tag.get_text(strip=True))
                else:
                    published_at = self._parse_fr_date(time_tag.get_text(strip=True))

            # Source
            source_tag = container.find(class_=re.compile(r"source|provider|author", re.I))
            source = source_tag.get_text(strip=True) if source_tag else "Boursorama"

            # Summary (optional)
            summary_tag = container.find(class_=re.compile(r"summary|excerpt|intro", re.I))
            summary = summary_tag.get_text(strip=True) if summary_tag else None

            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    summary=summary,
                    source=source,
                    published_at=published_at,
                    language="fr",
                    provider=self.name,
                )
            )

        return items

    # ── date parsing ──────────────────────────────────────────────────────────

    def _parse_fr_date(self, date_str: str) -> Optional[datetime]:
        if not date_str:
            return None
        now = datetime.now(tz=timezone.utc)
        s = date_str.strip().lower()

        # ISO 8601
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError:
            pass

        # "il y a Xh"
        m = re.match(r"il y a (\d+)\s*h", s)
        if m:
            return now - timedelta(hours=int(m.group(1)))

        m = re.match(r"il y a (\d+)\s*min", s)
        if m:
            return now - timedelta(minutes=int(m.group(1)))

        # "hier"
        if "hier" in s:
            return (now - timedelta(days=1)).replace(hour=12, minute=0, second=0)

        # "15 mai 2026"
        for month_name, month_num in _MONTHS_FR.items():
            m = re.search(rf"(\d{{1,2}})\s+{re.escape(month_name)}\s+(\d{{4}})", s)
            if m:
                try:
                    return datetime(
                        int(m.group(2)), month_num, int(m.group(1)), tzinfo=timezone.utc
                    )
                except ValueError:
                    pass

        # "16/05/2026"
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
        if m:
            try:
                return datetime(
                    int(m.group(3)), int(m.group(2)), int(m.group(1)), tzinfo=timezone.utc
                )
            except ValueError:
                pass

        return None
