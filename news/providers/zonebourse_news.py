#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ZoneBourseNewsProvider — EU/FR financial news from ZoneBourse.

ZoneBourse is the best source for French and European assets.
Clean HTML, no JavaScript needed.

The news of a share are on the "Actualités" tab of its quote page,
``/cours/action/<slug>/actualite/`` (singular: the plural redirects to the
synthesis page), rendered by the server in ``table#newsScreener``. The quote page
comes from the mapping, else from the search of ``ZoneBourseProvider`` (ISIN first),
in the same session; a page found that way is handed to ``remember_mapping`` once its news page answered.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup, Tag

from financials.providers.base import BaseFinancialProvider
from financials.providers.ZoneBourse_provider import ZoneBourseProvider, session_headers
from schemas.news import RawNewsItem

logger = logging.getLogger(__name__)

PARIS = ZoneInfo("Europe/Paris")
# Slug of a share page given as mapping ticker: "LVMH-4669".
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# "11:26:14 01/12/2026": the title of a date cell, in the time of Paris.
_TITLE_DATE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s+(\d{1,2})/(\d{1,2})/(\d{4})")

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
    "jan": 1,
    "fév": 2,
    "mar": 3,
    "avr": 4,
    "jun": 6,
    "jul": 7,
    "aoû": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "déc": 12,
}


class ZoneBourseNewsProvider(BaseFinancialProvider):
    name = "zonebourse"
    mapping_provider_name = "ZoneBourse"
    timeout = 8.0
    BASE_URL = "https://www.zonebourse.com"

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
        News from ZoneBourse: the "Actualités" tab of the quote page of the share.
        """
        page = self._mapped_page(provider_url, provider_ticker)
        # A navigation typed in the address bar (``Sec-Fetch-Site: none``) carries no
        # Referer: sending both would be a combination no browser produces.
        source: Optional[str] = None  # set when the page comes from a search
        async with self._session(headers=self._get_headers(session_headers())) as client:
            if page is None:
                page, source = await ZoneBourseProvider().resolve_page_url(
                    client, ticker=ticker, isin=isin, equities_only=True
                )
                if page is None:
                    logger.debug("[zonebourse] No share page found for %s", ticker or isin)
                    return []

            url = self.news_url(page)
            try:
                response = await client.get(url)
            except httpx.HTTPError as exc:
                logger.warning("[zonebourse] %s unreachable: %s", url, exc)
                return []
            if response.status_code != 200:
                logger.warning("[zonebourse] HTTP %d for %s", response.status_code, url)
                return []
            if remember_mapping is not None and source:
                # Stored once its news page answered: a refused page is searched again.
                remember_mapping(page, source)
            return self._parse(response.text, limit)

    # ── URL building ──────────────────────────────────────────────────────────

    @staticmethod
    def _mapped_page(provider_url: Optional[str], provider_ticker: Optional[str]) -> Optional[str]:
        """The share page a mapping gives: a ZoneBourse URL, else a page slug."""
        # Only a share page of zonebourse.com is followed (same rule as ZoneBourseProvider).
        if provider_url:
            page = ZoneBourseProvider.quote_page_url(provider_url, equities_only=True)
            if page:
                return page
        slug = (provider_ticker or "").strip().strip("/")
        if slug and _SLUG.fullmatch(slug):
            return f"{ZoneBourseProvider.BASE_URL}/cours/action/{slug}/"
        return None

    @staticmethod
    def news_url(page: str) -> str:
        """The "Actualités" tab of a share page: ``.../cours/action/LVMH-4669/actualite/``."""
        return page.rstrip("/") + "/actualite/"

    # ── parsing ───────────────────────────────────────────────────────────────

    def _parse(self, html: str, limit: int) -> List[RawNewsItem]:
        soup = BeautifulSoup(html, "html.parser")
        rows = soup.select("table#newsScreener tr")
        if rows:
            return self._parse_news_screener(rows, limit)
        return self._parse_legacy(soup, limit)

    def _parse_news_screener(self, rows: List[Tag], limit: int) -> List[RawNewsItem]:
        """The rows of ``table#newsScreener``: date (UTC), title link, publisher badge."""
        items: List[RawNewsItem] = []
        for row in rows:
            if len(items) >= limit:
                break
            link = row.select_one('a[href*="/actualite-bourse/"]') or row.select_one(
                "td.w-100 a[href]"
            )
            if link is None:
                continue
            title = " ".join(link.get_text(" ").split())
            if len(title) < 5:
                continue
            url = link["href"]
            if url.startswith("/"):
                url = self.BASE_URL + url

            published_at = None
            date_tag = row.select_one("[data-utc-date]")
            if date_tag is not None:
                published_at = self._parse_zonebourse_date(date_tag.get("data-utc-date", ""))
                if published_at is None:
                    published_at = self._paris_title_date(date_tag.get("title", ""))

            badge = row.select_one(".badge[title]")
            source = (badge.get("title") or "").strip() if badge is not None else ""

            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    source=source or "ZoneBourse",
                    published_at=published_at,
                    language="fr",
                    provider=self.name,
                )
            )
        return items

    @staticmethod
    def _paris_title_date(text: str) -> Optional[datetime]:
        """``"11:26:14 01/12/2026"`` (time of Paris) in UTC, or ``None``."""
        match = _TITLE_DATE.search(text or "")
        if not match:
            return None
        hour, minute, second, day, month, year = match.groups()
        try:
            local = datetime(
                int(year),
                int(month),
                int(day),
                int(hour),
                int(minute),
                int(second or 0),
                tzinfo=PARIS,
            )
        except ValueError:
            return None
        return local.astimezone(timezone.utc)

    def _parse_legacy(self, soup: BeautifulSoup, limit: int) -> List[RawNewsItem]:
        """Layouts ZoneBourse used before ``table#newsScreener``."""
        items: List[RawNewsItem] = []

        # Possible ZoneBourse selectors
        article_containers = (
            soup.select("ul.liste-actus li")
            or soup.select("div.actu-item")
            or soup.select("article.news-item")
            or soup.select("div.article-item")
            or soup.select("li.list-news-item")
            or soup.select("#allNews table tr")
        )

        for container in article_containers[:limit]:
            link_tag = container.find("a", href=True)
            if not link_tag:
                continue

            url = link_tag["href"]
            if url.startswith("/"):
                url = self.BASE_URL + url

            # Title
            title_tag = container.find(["h3", "h4", "h2"])
            title = title_tag.get_text(strip=True) if title_tag else link_tag.get_text(strip=True)
            if not title or len(title) < 5:
                continue

            # Date
            date_tag = container.find(attrs={"data-utc-date": True}) or container.find(
                ["time", "span"], class_=re.compile(r"date|time|publi", re.I)
            )
            if date_tag is None:
                date_tag = container.find("span", class_=re.compile(r"source", re.I))
            published_at = None
            if date_tag:
                date_str = (
                    date_tag.get("data-utc-date")
                    or date_tag.get("datetime")
                    or date_tag.get_text(strip=True)
                )
                published_at = self._parse_zonebourse_date(date_str)

            # Source
            source_tag = container.find(class_=re.compile(r"source|provider", re.I))
            badge_tag = container.find(class_="badge", attrs={"title": True})
            source = (
                source_tag.get_text(strip=True)
                if source_tag
                else (badge_tag["title"].strip() if badge_tag else "ZoneBourse")
            )

            items.append(
                RawNewsItem(
                    title=title,
                    url=url,
                    source=source,
                    published_at=published_at,
                    language="fr",
                    provider=self.name,
                )
            )

        return items

    # ── date parsing ──────────────────────────────────────────────────────────

    def _parse_zonebourse_date(self, date_str: str) -> Optional[datetime]:
        """
        Parse the ZoneBourse date formats:
        "16/05/2026"     → 2026-05-16
        "il y a 2h"      → now - 2h
        "hier"           → yesterday
        "15 mai 2026"    → 2026-05-15
        ISO 8601         → parsed directly
        """
        if not date_str:
            return None

        now = datetime.now(tz=timezone.utc)
        s = date_str.strip().lower()

        # ISO 8601
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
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

        # "il y a Xh" or "il y a X heures"
        m = re.match(r"il y a (\d+)\s*h", s)
        if m:
            return now - timedelta(hours=int(m.group(1)))

        m = re.match(r"il y a (\d+)\s*min", s)
        if m:
            return now - timedelta(minutes=int(m.group(1)))

        m = re.match(r"il y a (\d+)\s*jour", s)
        if m:
            return now - timedelta(days=int(m.group(1)))

        # "hier"
        if "hier" in s:
            return (now - timedelta(days=1)).replace(hour=12, minute=0, second=0)

        # "15 mai 2026" or "15 mai" (current year)
        for month_name, month_num in _MONTHS_FR.items():
            pattern = rf"(\d{{1,2}})\s+{re.escape(month_name)}\s*(\d{{4}})?"
            m = re.search(pattern, s)
            if m:
                year = int(m.group(2)) if m.group(2) else now.year
                try:
                    return datetime(year, month_num, int(m.group(1)), tzinfo=timezone.utc)
                except ValueError:
                    pass

        return None
