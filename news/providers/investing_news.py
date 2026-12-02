#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
InvestingComNewsProvider — news from Investing.com.

Worldwide coverage, excellent quality.
The news of a share are on ``/equities/<slug>-news`` of the edition of its equity
page (``www`` in English, ``fr`` in French). The equity page comes from the
``Investing`` mapping (the one ``/fundamental`` reads), else from the search of
``InvestingProvider`` (ISIN first, the listing of the place the ticker names), in the
same session; a page found that way is handed to ``remember_mapping`` once its news
page answered.

Cloudflare refuses the connections of many addresses (HTTP 403) and the JSON
service of its news tabs sits behind it as well: the provider is used behind
``FONREX_PROXY_URL`` only (``requires_proxy_by_default``), unless it is named in
``NEWS_PROVIDERS``. It sends the fixed session headers of ``InvestingProvider``.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Callable, List, Optional
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from financials.providers.base import BaseFinancialProvider
from financials.providers.Investing_provider import (
    InvestingProvider,
    equity_page_url,
    session_headers,
)
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)


class InvestingComNewsProvider(BaseFinancialProvider):
    name = "investing_com"
    # The mapping of the site is the one of the fundamentals provider ("Investing").
    mapping_key = "investing"
    mapping_provider_name = "Investing"
    timeout = 12.0
    requires_proxy_by_default = True
    BASE_URL = "https://www.investing.com/equities"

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
        page = self._mapped_page(provider_url, provider_ticker)
        # The same browser fingerprint as InvestingProvider: no DNT, no Cache-Control.
        headers = session_headers()
        source: Optional[str] = None  # set when the page comes from a search
        async with self._session(headers=headers) as client:
            if page is None:
                page, source = await InvestingProvider().resolve_page_url(
                    client, ticker=ticker, isin=isin
                )
                page = self._equity_page(page)
                if page is None:
                    logger.debug("[investing_com] No equity page found for %s", ticker or isin)
                    return []

            url = self.news_url(page)
            try:
                response = await client.get(url)
            except httpx.HTTPError as exc:
                logger.warning("[investing_com] %s unreachable: %s", url, exc)
                return []
            if response.status_code != 200:
                logger.debug("[investing_com] HTTP %d for %s", response.status_code, url)
                return []
            html = response.text

        # Detect Cloudflare / access denied
        if "Just a moment" in html or "cf-browser-verification" in html:
            logger.warning("[investing_com] Cloudflare detected for %s", url)
            return []

        if remember_mapping is not None and source:
            # Stored once its news page answered: a refused page is searched again.
            remember_mapping(page, source)
        return self._parse(html, limit, url)

    # ── URL building ──────────────────────────────────────────────────────────

    @staticmethod
    def _equity_page(value: Optional[str]) -> Optional[str]:
        """The equity page of the company (``/equities/<slug>``), without sub-page or ``-news``."""
        page = equity_page_url(value) if value else None
        if not page:
            return None
        parts = urlsplit(page)
        slug = parts.path.split("/")[2].removesuffix("-news")
        if not slug:
            return None
        return f"https://{parts.hostname}/equities/{slug}"

    @classmethod
    def _mapped_page(
        cls, provider_url: Optional[str], provider_ticker: Optional[str]
    ) -> Optional[str]:
        """The equity page a mapping gives: its URL, else its ticker as a page slug."""
        # Only an equity page of investing.com is followed (same rule as InvestingProvider).
        page = cls._equity_page(provider_url)
        if page:
            return page
        slug = (provider_ticker or "").strip().lower().rstrip("/")
        if slug and "/" not in slug:
            return cls._equity_page(slug)
        return None

    @staticmethod
    def news_url(page: str) -> str:
        """The news of an equity page: ``.../equities/apple-computer-inc-news``."""
        return page.rstrip("/").removesuffix("-news") + "-news"

    def _build_url(
        self,
        provider_url: Optional[str],
        provider_ticker: Optional[str],
    ) -> Optional[str]:
        page = self._mapped_page(provider_url, provider_ticker)
        return self.news_url(page) if page else None

    # ── parsing ───────────────────────────────────────────────────────────────

    def _parse(self, html: str, limit: int, page_url: Optional[str] = None) -> List[RawNewsItem]:
        soup = BeautifulSoup(html, "html.parser")
        items: List[RawNewsItem] = []

        # A relative link belongs to the edition of the page read.
        host = urlsplit(page_url).hostname if page_url else None
        origin = f"https://{host}" if host else "https://www.investing.com"
        language = self._language(soup, host)

        # Investing.com news article selectors
        article_containers = (
            soup.select("[data-test='news-list'] article[data-test='article-item']")
            or soup.select("article[data-test='article-item']")
            or soup.select("div.articleItem")
            or soup.select("article.news-item")
            or soup.select("div[data-test='news-item']")
            or soup.select("li.js-article-item")
        )

        for container in article_containers[:limit]:
            title_link = container.find("a", attrs={"data-test": "article-title-link"}, href=True)
            link_tag = title_link or container.find("a", href=True)
            if not link_tag:
                continue

            url = link_tag["href"]
            if url.startswith("/"):
                url = origin + url

            # Title
            title_tag = (
                title_link or container.find(class_=re.compile(r"title|headline", re.I)) or link_tag
            )
            title = " ".join(title_tag.get_text(" ").split())
            if not title or len(title) < 5:
                continue

            # Date (UTC on the page: "2026-12-01 14:40:57")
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
                        pass

            # Source: a publisher, or a link to the page of a contributor
            source_tag = (
                container.find(attrs={"data-test": "news-provider-name"})
                or container.find(attrs={"data-test": "article-provider-link"})
                or container.find(class_=re.compile(r"source|publisher|provider|details", re.I))
            )
            source = source_tag.get_text(strip=True) if source_tag else "Investing.com"

            description = container.find(attrs={"data-test": "article-description"})
            summary = " ".join(description.get_text(" ").split()) if description else None

            # Thumbnail
            img_tag = container.find("img")
            image_url = img_tag.get("src") or img_tag.get("data-src") if img_tag else None

            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    summary=summary or None,
                    source=source,
                    published_at=published_at,
                    image_url=image_url,
                    language=language,
                    provider=self.name,
                )
            )

        return items

    @staticmethod
    def _language(soup: BeautifulSoup, host: Optional[str]) -> str:
        """``fr`` for the French edition (``<html lang="fr">`` or ``fr.investing.com``)."""
        root = soup.find("html")
        lang = (root.get("lang") or "") if root else ""
        if lang.lower().startswith("fr") or host == "fr.investing.com":
            return "fr"
        return "en"
