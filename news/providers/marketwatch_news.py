#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MarketWatchNewsProvider — news from MarketWatch.

URL pattern : https://www.marketwatch.com/investing/stock/{ticker}
(``/news`` redirects to it: the stories are in the page itself).

MarketWatch sits behind DataDome, which answers HTTP 401 to every direct
connection that does not run its script. The provider is therefore used behind
``FONREX_PROXY_URL`` only (``requires_proxy_by_default``), unless it is named in
``NEWS_PROVIDERS``.
"""

import logging
import re
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urlparse, urlunparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from financials.providers.base import BaseFinancialProvider
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)

# Mapping suffix Yahoo → countrycode MarketWatch
MW_COUNTRY_MAP: dict = {
    ".PA": "fr",
    ".AS": "nl",
    ".BR": "be",
    ".DE": "de",
    ".F": "de",
    ".L": "uk",
    ".MI": "it",
    ".MC": "es",
    ".ST": "se",
    ".HE": "fi",
    ".SW": "ch",
    ".TO": "ca",
}


_EASTERN = ZoneInfo("America/New_York")
_PAGE_PATH = re.compile(r"^(/investing/(?:stock|fund)/[^/]+)(?:/news)?/?$", re.I)


class MarketWatchNewsProvider(BaseFinancialProvider):
    name = "marketwatch"
    timeout = 10.0
    requires_proxy_by_default = True
    BASE_URL = "https://www.marketwatch.com/investing/stock"

    async def fetch(
        self,
        ticker: str = None,
        isin: str = None,
        provider_url: str = None,
        limit: int = 20,
        **kwargs,
    ) -> List[RawNewsItem]:
        symbol = ticker or isin
        if not symbol:
            return []

        url, params = self._build_url(symbol, provider_url)
        if not url:
            return []

        headers = self._get_headers(
            {
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.marketwatch.com/",
            }
        )

        html = await self._get(url, headers=headers, params=params)
        if not html:
            return []

        return self._parse(html, limit)

    # ── URL building ──────────────────────────────────────────────────────────

    def _build_url(self, ticker: str, provider_url: Optional[str] = None):
        """
        A mapped page of marketwatch.com : used as it is (https, no other host)
        US ticker (no suffix)            : /stock/{ticker.lower()}
        EU ticker with a suffix          : /stock/{base}?countrycode={cc}
        """
        page = self._mapped_page(provider_url)
        if page:
            return page, None
        params: Optional[dict] = None
        base_ticker = ticker
        for suffix, cc in MW_COUNTRY_MAP.items():
            if ticker.upper().endswith(suffix.upper()):
                base_ticker = ticker[: -len(suffix)]
                params = {"countrycode": cc}
                break

        url = f"{self.BASE_URL}/{base_ticker.lower()}"
        return url, params

    @staticmethod
    def _mapped_page(provider_url: Optional[str]) -> Optional[str]:
        """The stock or fund page of ``www.marketwatch.com``, or ``None`` for any other URL."""
        if not provider_url:
            return None
        try:
            parsed = urlparse(provider_url.strip())
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme not in ("http", "https")
            or (parsed.hostname or "").lower() != "www.marketwatch.com"
            or port not in (None, 80, 443)
            or parsed.username
        ):
            return None
        # /news redirects to the page itself: the stories are there.
        match = _PAGE_PATH.match(parsed.path)
        if not match:
            return None
        return urlunparse(("https", "www.marketwatch.com", match.group(1), "", parsed.query, ""))

    # ── parsing ───────────────────────────────────────────────────────────────

    def _parse(self, html: str, limit: int) -> List[RawNewsItem]:
        soup = BeautifulSoup(html, "html.parser")
        items: List[RawNewsItem] = []

        article_containers = (
            soup.select("div.element--article")
            or soup.select("div.article__content")
            or soup.select("article.article--story")
            or soup.select("div.collection__elements article")
            or soup.select("div[data-layout='article']")
        )

        for container in article_containers[:limit]:
            link_tag = container.find("a", href=True)
            if not link_tag:
                continue

            url = link_tag["href"]
            if url.startswith("/"):
                url = "https://www.marketwatch.com" + url

            title_tag = container.find(
                class_=re.compile(r"headline|title", re.I)
            ) or container.find(["h3", "h4"])
            if title_tag:
                inner_link = title_tag.find("a")
                if inner_link:
                    title = inner_link.get_text(strip=True)
                else:
                    for badge in title_tag.select(".article__label, .article__flashline"):
                        badge.decompose()
                    title = title_tag.get_text(strip=True)
            else:
                title = link_tag.get_text(strip=True)
            if not title or len(title) < 5:
                continue

            published_at = self._published_at(container)

            # Source (the agency of a story that is not MarketWatch's) and author
            provider_tag = container.find(class_=re.compile(r"article__provider", re.I))
            source = self._clean(provider_tag, "on ") or "MarketWatch"
            author_tag = container.find(class_=re.compile(r"author|byline", re.I))
            author = self._clean(author_tag, "by ")

            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    author=author,
                    source=source,
                    published_at=published_at,
                    language="en",
                    provider=self.name,
                )
            )

        return items

    # ── helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _clean(tag, prefix: str) -> Optional[str]:
        """The text of a tag without its leading ``on `` / ``by ``, or ``None``."""
        # A space between the pieces: "by <a>Jane Doe</a>" is "by Jane Doe", not "byJane Doe".
        text = tag.get_text(" ", strip=True) if tag else ""
        if text.lower().startswith(prefix.strip().lower() + " "):
            text = text[len(prefix) :].strip()
        return text or None

    @staticmethod
    def _published_at(container) -> Optional[datetime]:
        """The publication time in UTC.

        The container holds it in milliseconds since the epoch (``data-timestamp``),
        also for the stories of the last hour, whose ``<span>`` only says "38 minutes
        ago". ``datetime`` and ``data-est`` (US Eastern time, not UTC) are fallbacks.
        """
        millis = container.get("data-timestamp")
        if millis and str(millis).isdigit():
            try:
                return datetime.fromtimestamp(int(millis) / 1000, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
        time_tag = container.find("time") or container.find(
            class_=re.compile(r"timestamp|pubdate", re.I)
        )
        if not time_tag:
            return None
        if time_tag.get("datetime"):
            raw, zone = time_tag["datetime"], timezone.utc
        elif time_tag.get("data-est"):
            raw, zone = time_tag["data-est"], _EASTERN
        else:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return parsed.astimezone(timezone.utc)
