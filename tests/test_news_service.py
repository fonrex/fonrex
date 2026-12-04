#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Tests for NewsService and news providers.

Strategy:
- Mock httpx for HTTP providers
- Mock yfinance for YFinanceNewsProvider
- fakeredis for the cache
- SQLite in-memory + SAAsync for persistence
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from financials.providers.base import last_refusal_status, note_refusal
from schemas.news import RawNewsItem

# ── Data Fixtures ────────────────────────────────────────────────────────

SAMPLE_YF_NEWS = [
    {
        "uuid": "abc123",
        "title": "Airbus reçoit commande record",
        "publisher": "Reuters",
        "link": "https://reuters.com/article/abc123",
        "providerPublishTime": 1716800000,
        "type": "STORY",
        "thumbnail": {"resolutions": [{"url": "https://img.com/1.jpg"}]},
        "relatedTickers": ["AIR.PA"],
    }
]

SAMPLE_HTML_ZONEBOURSE = """
<ul class="liste-actus">
  <li>
    <h3><a href="/actualites/airbus-commande">Airbus commande record</a></h3>
    <span class="date">16/05/2026</span>
    <span class="source">Reuters</span>
  </li>
</ul>
"""

SAMPLE_HTML_BOURSORAMA = """
<div class="c-list-info-item">
  <a href="/cours/1rPAIR/actualites/airbus-order">
    <h3 class="c-link">Airbus annonce une commande record</h3>
  </a>
  <time datetime="2026-05-16T09:30:00Z">16 mai 2026</time>
  <span class="c-list-info-item__source">Reuters</span>
</div>
"""


# ── YFinanceNewsProvider ───────────────────────────────────────────────────────


class TestYFinanceNewsProvider:
    @pytest.mark.asyncio
    async def test_fetch_returns_raw_news_items(self):
        """ticker.news returned → list of normalized RawNewsItem."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=SAMPLE_YF_NEWS):
            items = await provider.fetch(ticker="AIR.PA")

        assert len(items) == 1
        assert items[0].title == "Airbus reçoit commande record"
        assert items[0].source == "Reuters"
        assert items[0].provider == "yfinance"
        assert items[0].url == "https://reuters.com/article/abc123"

    @pytest.mark.asyncio
    async def test_epoch_timestamp_converted_to_datetime(self):
        """providerPublishTime=1716800000 → published_at UTC datetime."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=SAMPLE_YF_NEWS):
            items = await provider.fetch(ticker="AIR.PA")

        assert items[0].published_at is not None
        assert items[0].published_at == datetime.fromtimestamp(1716800000, tz=timezone.utc)

    @pytest.mark.asyncio
    async def test_missing_thumbnail_handled(self):
        """No thumbnail → image_url=None, no error."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        news_no_thumb = [{**SAMPLE_YF_NEWS[0]}]
        news_no_thumb[0].pop("thumbnail", None)

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=news_no_thumb):
            items = await provider.fetch(ticker="AIR.PA")

        assert items[0].image_url is None

    @pytest.mark.asyncio
    async def test_empty_news_returns_empty_list(self):
        """ticker.news=[] → return [] without error."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=[]):
            items = await provider.fetch(ticker="AIR.PA")

        assert items == []

    @pytest.mark.asyncio
    async def test_yfinance_error_returns_empty_list(self):
        """yfinance exception → return [] with warning log."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", side_effect=Exception("YF crash")):
            items = await provider.fetch(ticker="AIR.PA")

        assert items == []

    @pytest.mark.asyncio
    async def test_no_ticker_returns_empty(self):
        """Neither ticker nor isin → return []."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        items = await provider.fetch()
        assert items == []

    @pytest.mark.asyncio
    async def test_flat_article_without_link_is_skipped(self):
        """Old flat shape without `link` → no item with an empty URL."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        no_link = [{**SAMPLE_YF_NEWS[0]}]
        no_link[0].pop("link")

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=no_link + SAMPLE_YF_NEWS):
            items = await provider.fetch(ticker="AIR.PA")

        assert [item.url for item in items] == ["https://reuters.com/article/abc123"]


def _yf_content_article(**overrides):
    """Article as yfinance >= 1.8.0 returns it (Yahoo GraphQL news)."""
    content = {
        "id": "f2a1c3d4",
        "contentType": "STORY",
        "title": "Insulet raises its full-year outlook",
        "description": "",
        "summary": "Insulet beat estimates and raised guidance.",
        "pubDate": "2026-11-12T13:35:01Z",
        "displayTime": "2026-11-12T13:40:00Z",
        "thumbnail": {
            "originalUrl": "https://s.yimg.com/original.jpg",
            "resolutions": [
                {"url": "https://s.yimg.com/original.jpg", "tag": "original"},
                {"url": "https://s.yimg.com/170x128.jpg", "tag": "170x128"},
            ],
        },
        "provider": {"displayName": "Reuters", "url": "https://www.reuters.com/"},
        "canonicalUrl": {"url": "https://finance.yahoo.com/news/insulet-raises-outlook.html"},
        "clickThroughUrl": {"url": "https://finance.yahoo.com/m/abc/insulet-raises-outlook.html"},
        "finance": {
            "premiumFinance": {"isPremiumNews": False},
            "stockTickers": [{"symbol": "PODD"}, {"symbol": "DXCM"}],
        },
    }
    content.update(overrides)
    return {"id": content["id"], "content": content}


class TestYFinanceNewsContentShape:
    """Articles of yfinance >= 1.8.0: {"id": ..., "content": {...}}."""

    @staticmethod
    async def _fetch(articles, **kwargs):
        from news.providers.yfinance_news import YFinanceNewsProvider

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=articles):
            return await provider.fetch(ticker="PODD", **kwargs)

    @pytest.mark.asyncio
    async def test_content_article_is_mapped(self):
        items = await self._fetch([_yf_content_article()])

        assert len(items) == 1
        item = items[0]
        assert item.title == "Insulet raises its full-year outlook"
        assert item.url == "https://finance.yahoo.com/news/insulet-raises-outlook.html"
        assert item.summary == "Insulet beat estimates and raised guidance."
        assert item.source == "Reuters"
        assert item.published_at == datetime(2026, 11, 12, 13, 35, 1, tzinfo=timezone.utc)
        assert item.image_url == "https://s.yimg.com/original.jpg"
        assert item.related_tickers == ["PODD", "DXCM"]
        assert item.provider == "yfinance"
        assert item.language == "en"

    @pytest.mark.asyncio
    async def test_pub_date_with_offset_is_converted_to_utc(self):
        items = await self._fetch([_yf_content_article(pubDate="2026-11-12T15:35:01+02:00")])

        assert items[0].published_at == datetime(2026, 11, 12, 13, 35, 1, tzinfo=timezone.utc)
        assert items[0].published_at.utcoffset() == timedelta(0)

    @pytest.mark.asyncio
    async def test_naive_pub_date_is_read_as_utc(self):
        items = await self._fetch([_yf_content_article(pubDate="2026-11-12T13:35:01")])

        assert items[0].published_at == datetime(2026, 11, 12, 13, 35, 1, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pub_date", [None, "", "yesterday"])
    async def test_missing_or_invalid_pub_date_gives_none(self, pub_date):
        items = await self._fetch([_yf_content_article(pubDate=pub_date)])

        assert len(items) == 1
        assert items[0].published_at is None

    @pytest.mark.asyncio
    async def test_none_provider_canonical_url_and_thumbnail(self):
        """provider, canonicalUrl and thumbnail are None → clickThroughUrl, no source, no image."""
        article = _yf_content_article(
            provider=None, canonicalUrl=None, thumbnail=None, finance=None
        )

        items = await self._fetch([article])

        assert len(items) == 1
        assert items[0].url == "https://finance.yahoo.com/m/abc/insulet-raises-outlook.html"
        assert items[0].source is None
        assert items[0].image_url is None
        assert items[0].related_tickers == []

    @pytest.mark.asyncio
    async def test_click_through_url_used_when_canonical_url_has_no_url(self):
        items = await self._fetch([_yf_content_article(canonicalUrl={"url": None})])

        assert items[0].url == "https://finance.yahoo.com/m/abc/insulet-raises-outlook.html"

    @pytest.mark.asyncio
    async def test_article_without_any_url_is_skipped(self):
        """No canonicalUrl nor clickThroughUrl → skipped, the others are kept."""
        no_url = _yf_content_article(id="no-url", canonicalUrl=None, clickThroughUrl=None)

        items = await self._fetch([no_url, _yf_content_article()])

        assert [item.url for item in items] == [
            "https://finance.yahoo.com/news/insulet-raises-outlook.html"
        ]

    @pytest.mark.asyncio
    async def test_video_article_is_kept(self):
        """contentType VIDEO is news about the ticker with a page: kept like a story."""
        video = _yf_content_article(
            contentType="VIDEO",
            title="Insulet CEO on the quarter",
            canonicalUrl={"url": "https://finance.yahoo.com/video/insulet-ceo.html"},
        )

        items = await self._fetch([video])

        assert len(items) == 1
        assert items[0].title == "Insulet CEO on the quarter"
        assert items[0].url == "https://finance.yahoo.com/video/insulet-ceo.html"

    @pytest.mark.asyncio
    async def test_description_used_when_summary_is_empty(self):
        items = await self._fetch(
            [_yf_content_article(summary=None, description="Short description.")]
        )

        assert items[0].summary == "Short description."

    @pytest.mark.asyncio
    async def test_both_shapes_in_one_answer(self):
        items = await self._fetch([_yf_content_article(), *SAMPLE_YF_NEWS])

        assert [item.url for item in items] == [
            "https://finance.yahoo.com/news/insulet-raises-outlook.html",
            "https://reuters.com/article/abc123",
        ]

    @pytest.mark.asyncio
    async def test_limit_is_passed_to_get_news(self):
        """fetch(limit=N) asks yfinance for N articles, not its default 10."""
        from news.providers.yfinance_news import YFinanceNewsProvider

        ticker = MagicMock()
        ticker.get_news.return_value = [_yf_content_article()]
        with patch("news.providers.yfinance_news.yf.Ticker", return_value=ticker) as ticker_cls:
            items = await YFinanceNewsProvider().fetch(ticker="PODD", limit=40)

        ticker_cls.assert_called_once_with("PODD")
        ticker.get_news.assert_called_once_with(count=40)
        assert len(items) == 1

    @pytest.mark.asyncio
    async def test_get_news_returning_none_gives_empty_list(self):
        from news.providers.yfinance_news import YFinanceNewsProvider

        ticker = MagicMock()
        ticker.get_news.return_value = None
        with patch("news.providers.yfinance_news.yf.Ticker", return_value=ticker):
            assert await YFinanceNewsProvider().fetch(ticker="PODD", limit=5) == []

    @pytest.mark.asyncio
    async def test_service_keeps_distinct_content_articles(self):
        """Mapped articles keep their URL, so deduplication no longer collapses them into one."""
        from news.news_service import NewsService
        from news.providers.yfinance_news import YFinanceNewsProvider

        first = _yf_content_article()
        second = _yf_content_article(
            id="b2",
            title="Insulet names a new chief financial officer",
            canonicalUrl={"url": "https://finance.yahoo.com/news/insulet-new-cfo.html"},
        )

        provider = YFinanceNewsProvider()
        with patch.object(provider, "_fetch_sync", return_value=[first, second]):
            items = await provider.fetch(ticker="PODD")

        service = NewsService(db_session=MagicMock(), redis_client=None)
        deduped = service._deduplicate(items)
        assert {item.url for item in deduped} == {
            "https://finance.yahoo.com/news/insulet-raises-outlook.html",
            "https://finance.yahoo.com/news/insulet-new-cfo.html",
        }


# ── GoogleFinanceNewsProvider ──────────────────────────────────────────────────

GF_FIXTURES = Path(__file__).parent / "fixtures" / "providers"
GF_QUOTE = "google.com/finance/quote/"
GF_SEARCH = "google.com/finance/_/FinHubUi/data/batchexecute"
# Google answers an unknown SYMBOL:EXCHANGE with HTTP 200 and its generic page.
GF_GENERIC_PAGE = (
    "<html><head><title>Google Finance</title></head><body><h1>Finance</h1></body></html>"
)
# A real quote page of a market Google gives no news for today (AIR:EPA, 2026-12-01).
GF_PAGE_WITHOUT_NEWS = (
    "<html><head><title>Airbus SE (AIR) Stock Price &amp; News - Google Finance</title></head>"
    "<body><div role='heading'>Profile</div>"
    "<a target='_blank' href='https://en.wikipedia.org/wiki/Airbus'>Wikipedia</a></body></html>"
)
GF_EMPTY_SEARCH = ")]}'\n\n" + json.dumps(
    [["wrb.fr", "XB3kn", "[[]]", None, None, None, "generic"]]
)


def _gf_fixture(name: str) -> str:
    return (GF_FIXTURES / name).read_text(encoding="utf-8")


def _gf_ok(text: str) -> httpx.Response:
    return httpx.Response(200, text=text)


def _gf_quotes(network) -> list:
    """SYMBOL:EXCHANGE of the quote pages requested, in order."""
    return [url.split("/quote/")[1].split("?")[0] for url in network.urls(GF_QUOTE)]


def _gf_provider():
    from news.providers.google_finance_news import GoogleFinanceNewsProvider

    return GoogleFinanceNewsProvider()


class TestGoogleFinanceNewsParsing:
    """The news cards of a real quote page (AAPL:NASDAQ, captured on 2026-12-01)."""

    NOW = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)

    def _items(self, html=None):
        provider = _gf_provider()
        real = provider._parse_relative_date
        with patch.object(
            provider, "_parse_relative_date", side_effect=lambda text: real(text, now=self.NOW)
        ):
            return provider._parse_html(html or _gf_fixture("googlefinance_aapl_news.html"))

    def test_every_card_is_read_in_the_order_of_the_page(self):
        items = self._items()

        assert [item.source for item in items] == [
            "Benzinga",
            "News Corp",
            "Benzinga",
            "Benzinga",
            "Benzinga",
            "Zacks",
        ]
        assert items[0].title == (
            "Here's Why Michael Burry Bet Against Apple, Costco and 8 Other Stocks"
        )
        assert items[5].title == (
            "Apple Inc. (AAPL) is Attracting Investor Attention: Here is What You Should Know"
        )
        assert {item.provider for item in items} == {"google_finance"}
        assert {item.language for item in items} == {"en"}

    def test_links_of_every_publisher_are_kept(self):
        """Barron's and Zacks do not tag their links with utm_source=googlefinance."""
        urls = [item.url for item in self._items()]

        assert urls[1] == (
            "https://www.barrons.com/articles/"
            "black-friday-dicks-sporting-goods-urban-outfitters-stock-e1cacaf8?mod=goog_fin_scbar"
        )
        assert urls[5].startswith("https://www.zacks.com/stock/news/3037145/")
        assert "?cid=CS-SYND-FT-" in urls[5]
        assert sum("utm_source=googlefinance" in url for url in urls) == 4

    def test_relative_dates_are_converted_to_utc(self):
        dates = [item.published_at for item in self._items()]

        assert dates[0] == self.NOW - timedelta(hours=13)
        assert dates[5] == self.NOW - timedelta(hours=23)
        assert all(date.tzinfo == timezone.utc for date in dates)

    def test_links_outside_the_news_are_not_articles(self):
        urls = " ".join(item.url for item in self._items())

        assert "wikipedia.org" not in urls
        assert "google.com" not in urls

    def test_cards_are_found_when_google_renames_its_classes(self):
        html = _gf_fixture("googlefinance_aapl_news.html")
        for obfuscated in ("LIT7If", "jDwR9c", "Dilfab", "WrUjhf", "JQ8Czd", "TQWIEd", "kZpBTc"):
            html = html.replace(obfuscated, obfuscated[::-1] + "x")

        assert self._items(html) == self._items()

    def test_a_link_shown_twice_is_kept_once(self):
        card = (
            '<div><div><img src="https://t.gstatic.com/faviconV2?url=x" alt="Reuters">'
            "<div>Reuters</div><div>·</div><div>2 days ago</div></div>"
            '<a href="https://www.reuters.com/markets/a" target="_blank">A long enough title</a>'
            "</div>"
        )

        items = self._items(f"<html><body>{card}{card}</body></html>")

        assert [(item.source, item.published_at) for item in items] == [
            ("Reuters", self.NOW - timedelta(days=2))
        ]

    def test_publisher_falls_back_to_the_favicon_name(self):
        html = (
            '<div><div><img src="https://t.gstatic.com/faviconV2?url=x" alt="Reuters"></div>'
            '<a href="https://www.reuters.com/markets/a" target="_blank">A long enough title</a>'
            "</div>"
        )

        items = self._items(html)

        assert [(item.source, item.published_at) for item in items] == [("Reuters", None)]

    @pytest.mark.parametrize(
        "header",
        [
            # The whole header in one text node.
            "<div>Reuters · 2 hours ago</div>",
            # The whole header in one child element.
            "<div><span>Reuters · 2 hours ago</span></div>",
            # Name and date as text nodes around the favicon and the "·".
            '<div><img src="https://t.gstatic.com/faviconV2?url=x" alt="Reuters">'
            "Reuters<span>·</span>2 hours ago</div>",
        ],
    )
    def test_publisher_and_date_survive_a_merged_header(self, header):
        html = (
            f"<div>{header}"
            '<a href="https://www.reuters.com/markets/a" target="_blank">A long enough title</a>'
            "</div>"
        )

        items = self._items(html)

        assert [(item.source, item.published_at) for item in items] == [
            ("Reuters", self.NOW - timedelta(hours=2))
        ]

    @pytest.mark.parametrize(
        "card",
        [
            # No header next to the link: an external link of another section.
            '<div><a href="https://www.apple.com/iphone" target="_blank">Apple iPhone</a></div>',
            # The root of a site is not an article.
            '<div><div>X · 1 hour ago</div><a href="https://www.apple.com/" target="_blank">'
            "Apple home page</a></div>",
            # Not a web link.
            '<div><div>X · 1 hour ago</div><a href="mailto:a@b.c" target="_blank">'
            "Write to us now</a></div>",
            # A link that is not a valid URL.
            '<div><div>X · 1 hour ago</div><a href="https://[::1/a" target="_blank">'
            "A long enough title</a></div>",
            # A title too short to be one.
            '<div><div>X · 1 hour ago</div><a href="https://www.x.com/a" target="_blank">'
            "Go</a></div>",
        ],
    )
    def test_links_that_are_not_news_cards_are_ignored(self, card):
        assert self._items(f"<html><body>{card}</body></html>") == []


@pytest.mark.parametrize(
    "host, internal",
    [
        ("www.google.com", True),
        ("news.google.fr", True),
        ("google.co.uk", True),
        ("encrypted-tbn3.gstatic.com", True),
        ("en.wikipedia.org", True),
        ("www.notgoogle.com", False),
        ("www.googlewatchblog.de", False),
        ("www.reuters.com", False),
    ],
)
def test_google_and_reference_hosts_are_not_publishers(host, internal):
    from news.providers.google_finance_news import _is_internal_host

    assert _is_internal_host(host) is internal


class TestGoogleFinanceNewsDates:
    NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("just now", NOW),
            ("1 minute ago", NOW - timedelta(minutes=1)),
            ("5 mins ago", NOW - timedelta(minutes=5)),
            ("an hour ago", NOW - timedelta(hours=1)),
            ("3 hours ago", NOW - timedelta(hours=3)),
            ("yesterday", NOW - timedelta(days=1)),
            ("2 days ago", NOW - timedelta(days=2)),
            ("1 week ago", NOW - timedelta(weeks=1)),
            ("2 months ago", NOW - timedelta(days=60)),
            ("a year ago", NOW - timedelta(days=365)),
            ("2 years ago", NOW - timedelta(days=730)),
            ("il y a 2 ans", NOW - timedelta(days=730)),
            ("il y a 13 heures", NOW - timedelta(hours=13)),
            ("il y a 2 jours", NOW - timedelta(days=2)),
            ("il y a une semaine", NOW - timedelta(weeks=1)),
            ("hier", NOW - timedelta(days=1)),
            ("Jan 1", datetime(2026, 1, 1, tzinfo=timezone.utc)),
            # A day after today is last year's.
            ("Dec 30", datetime(2025, 12, 30, tzinfo=timezone.utc)),
            ("Jan 15, 2025", datetime(2025, 1, 15, tzinfo=timezone.utc)),
            ("Sept. 3, 2025", datetime(2025, 9, 3, tzinfo=timezone.utc)),
        ],
    )
    def test_dates_shown_by_google(self, text, expected):
        assert _gf_provider()._parse_relative_date(text, now=self.NOW) == expected

    @pytest.mark.parametrize("text", ["", "soon", "Foo 3", "Feb 30, 2025", "Feb 29"])
    def test_unreadable_dates_give_none(self, text):
        # 2026 is not a leap year: "Feb 29" is no date.
        assert _gf_provider()._parse_relative_date(text, now=self.NOW) is None

    def test_feb_29_of_a_leap_year_read_before_it_gives_none(self):
        now = datetime(2028, 1, 2, tzinfo=timezone.utc)
        assert _gf_provider()._parse_relative_date("Feb 29", now=now) is None

    def test_now_defaults_to_the_clock(self):
        result = _gf_provider()._parse_relative_date("1 hour ago")
        expected = datetime.now(tz=timezone.utc) - timedelta(hours=1)
        assert abs((result - expected).total_seconds()) < 60


class TestGoogleFinanceNewsSymbols:
    @pytest.mark.parametrize(
        "ticker, expected",
        [
            ("AIR.PA", ("AIR", "EPA")),
            ("BMW.DE", ("BMW", "ETR")),
            ("SHOP.TO", ("SHOP", "TSE")),
            ("0700.HK", ("0700", "HKG")),
            ("EDP.LS", ("EDP", "ELI")),
            ("NOVN.SW", ("NOVN", "SWX")),
            ("aapl", ("AAPL", None)),
            # A share class is not an exchange suffix.
            ("BRK.B", ("BRK.B", None)),
        ],
    )
    def test_yahoo_suffix(self, ticker, expected):
        assert _gf_provider()._resolve_suffix(ticker) == expected

    @pytest.mark.parametrize(
        "listing_exchange, google",
        [
            ("NYQ", "NYSE"),
            ("XNYS", "NYSE"),
            ("NMS", "NASDAQ"),
            ("NGM", "NASDAQ"),
            ("PCX", "NYSEARCA"),
            ("ASE", "NYSEAMERICAN"),
            ("BATS", "BATS"),
            ("XPAR", "EPA"),
            ("XETR", "ETR"),
            ("XTSE", "TSE"),
            ("XHKG", "HKG"),
            ("XSWX", "SWX"),
        ],
    )
    def test_listing_exchange(self, listing_exchange, google):
        from news.providers.google_finance_news import LISTING_EXCHANGE_TO_GOOGLE

        assert LISTING_EXCHANGE_TO_GOOGLE[listing_exchange] == google

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.google.com/finance/quote/AIR:EPA",
            "http://google.com/finance/quote/AIR:EPA?hl=fr",
            "https://www.google.com/finance/quote/AIR:EPA/",
        ],
    )
    def test_quote_url_of_a_mapping(self, url):
        assert _gf_provider()._quote_from_url(url) == "AIR:EPA"

    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/finance/quote/AAPL:NASDAQ",
            "https://www.google.com.evil.test/finance/quote/AAPL:NASDAQ",
            "https://user@www.google.com/finance/quote/AAPL:NASDAQ",
            "https://www.google.com:8443/finance/quote/AAPL:NASDAQ",
            # urlsplit accepts them and fails only when the port is read.
            "https://www.google.com:bad/finance/quote/IBM:NYSE",
            "https://www.google.com:99999/finance/quote/IBM:NYSE",
            "ftp://www.google.com/finance/quote/AAPL:NASDAQ",
            "https://www.google.com/finance/markets/indexes",
            "https://www.google.com/finance/quote/../../search?q=AAPL:NASDAQ",
            "https://[::1/finance/quote/AAPL:NASDAQ",
        ],
    )
    def test_other_urls_are_ignored(self, url):
        assert _gf_provider()._quote_from_url(url) is None


class TestGoogleFinanceNewsNetwork:
    """Resolution of the quote page against a simulated Google Finance."""

    async def test_mapping_url_gives_one_english_request(self, fake_network):
        fake_network.get(
            GF_QUOTE + "AAPL:NASDAQ", _gf_ok(_gf_fixture("googlefinance_aapl_news.html"))
        )

        items = await _gf_provider().fetch(
            ticker="AAPL", provider_url="https://www.google.com/finance/quote/AAPL:NASDAQ"
        )

        assert len(items) == 6
        assert fake_network.urls() == ["https://www.google.com/finance/quote/AAPL:NASDAQ?hl=en"]
        assert fake_network.requests[0].headers["Accept-Language"].startswith("en-US")

    async def test_limit_is_applied(self, fake_network):
        fake_network.get(
            GF_QUOTE + "AAPL:NASDAQ", _gf_ok(_gf_fixture("googlefinance_aapl_news.html"))
        )

        assert len(await _gf_provider().fetch(ticker="AAPL", limit=2)) == 2

    @pytest.mark.parametrize("provider_ticker", ["IBM:NYSE", "NYSE:IBM", " nyse:ibm "])
    async def test_mapping_ticker_in_both_orders(self, fake_network, provider_ticker):
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        await _gf_provider().fetch(ticker="IBM", provider_ticker=provider_ticker)

        assert _gf_quotes(fake_network) == ["IBM:NYSE"]

    @pytest.mark.parametrize("provider_ticker", ["BRK.B:NYSE", "NYSE:BRK.B", "nyse:brk.b"])
    async def test_mapping_ticker_of_a_share_class_in_both_orders(
        self, fake_network, provider_ticker
    ):
        fake_network.get(GF_QUOTE + "BRK.B:NYSE", _gf_ok(GF_PAGE_WITHOUT_NEWS))

        await _gf_provider().fetch(ticker="BRK-B", provider_ticker=provider_ticker)

        assert _gf_quotes(fake_network) == ["BRK.B:NYSE"]

    @pytest.mark.parametrize("ticker", ["AAPL?hl=fr&x=", "AAPL#top", "../../search.PA", "A/B"])
    async def test_ticker_that_would_change_the_url_is_never_requested(self, fake_network, ticker):
        assert await _gf_provider().fetch(ticker=ticker, exchange="NMS") == []
        assert fake_network.requests == []

    @pytest.mark.parametrize("provider_ticker", ["IBM", "IBM?x=1:NYSE", "../IBM:NYSE"])
    async def test_mapping_ticker_that_is_not_a_quote_falls_back_to_the_ticker(
        self, fake_network, provider_ticker
    ):
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(GF_PAGE_WITHOUT_NEWS))

        await _gf_provider().fetch(ticker="IBM", exchange="NYQ", provider_ticker=provider_ticker)

        assert _gf_quotes(fake_network) == ["IBM:NYSE"]

    async def test_network_failure_gives_no_news(self, fake_network):
        fake_network.get(GF_QUOTE, httpx.ConnectError("connection refused"))

        assert await _gf_provider().fetch(ticker="AIR.PA") == []
        assert _gf_quotes(fake_network)

    async def test_unknown_mapping_falls_back_to_the_ticker(self, fake_network):
        """The import writes BRK:NYSE for BRK.B: Google does not know it."""
        fake_network.get(GF_QUOTE + "BRK:NYSE", _gf_ok(GF_GENERIC_PAGE))
        fake_network.get(
            GF_QUOTE + "BRK.B:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html"))
        )

        items = await _gf_provider().fetch(
            ticker="BRK.B",
            exchange="NYQ",
            provider_url="https://www.google.com/finance/quote/BRK:NYSE",
        )

        assert len(items) == 6
        assert _gf_quotes(fake_network) == ["BRK:NYSE", "BRK.B:NYSE"]

    async def test_unknown_mapping_is_not_requested_twice(self, fake_network):
        fake_network.get(GF_QUOTE, _gf_ok(GF_GENERIC_PAGE))

        items = await _gf_provider().fetch(
            ticker="ZZZZ.PA", provider_url="https://www.google.com/finance/quote/ZZZZ:EPA"
        )

        assert items == []
        assert _gf_quotes(fake_network) == ["ZZZZ:EPA"]

    async def test_unknown_mapping_on_nasdaq_goes_to_the_search(self, fake_network):
        fake_network.get(GF_QUOTE + "IBM:NASDAQ", _gf_ok(GF_GENERIC_PAGE))
        fake_network.post(GF_SEARCH, _gf_ok(_gf_fixture("search/googlefinance_ticker.txt")))
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        items = await _gf_provider().fetch(ticker="IBM", provider_ticker="NASDAQ:IBM")

        assert len(items) == 6
        assert _gf_quotes(fake_network) == ["IBM:NASDAQ", "IBM:NYSE"]

    async def test_refused_mapping_page_is_not_resolved_again(self, fake_network):
        fake_network.get(GF_QUOTE, httpx.Response(403, text="Forbidden"))

        items = await _gf_provider().fetch(
            ticker="AIR.DE", provider_url="https://www.google.com/finance/quote/AIR:EPA"
        )

        assert items == []
        assert _gf_quotes(fake_network) == ["AIR:EPA"]

    @pytest.mark.parametrize("exchange", ["XDUB", "XWAR"])
    async def test_listing_on_an_unknown_place_is_not_read_as_a_us_ticker(
        self, fake_network, exchange
    ):
        """RYA in Dublin is not the RYA of New York."""
        assert await _gf_provider().fetch(ticker="RYA", exchange=exchange) == []
        assert fake_network.requests == []

    async def test_unknown_place_with_a_us_isin_may_still_be_a_us_ticker(self, fake_network):
        fake_network.post(GF_SEARCH, _gf_ok(GF_EMPTY_SEARCH))
        fake_network.get(GF_QUOTE + "IBM:NASDAQ", _gf_ok(GF_PAGE_WITHOUT_NEWS))

        await _gf_provider().fetch(ticker="IBM", exchange="NYSE MKT", isin="US4592001014")

        assert _gf_quotes(fake_network) == ["IBM:NASDAQ"]

    async def test_url_of_another_host_is_never_requested(self, fake_network):
        items = await _gf_provider().fetch(
            provider_url="http://169.254.169.254/finance/quote/AAPL:NASDAQ"
        )

        assert items == []
        assert fake_network.requests == []

    async def test_listing_exchange_gives_the_page_at_once(self, fake_network):
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        items = await _gf_provider().fetch(ticker="IBM", exchange="NYQ")

        assert len(items) == 6
        assert _gf_quotes(fake_network) == ["IBM:NYSE"]

    @pytest.mark.parametrize("ticker, quote", [("SHOP.TO", "SHOP:TSE"), ("0700.HK", "0700:HKG")])
    async def test_suffix_gives_the_page_at_once(self, fake_network, ticker, quote):
        fake_network.get(GF_QUOTE, _gf_ok(GF_PAGE_WITHOUT_NEWS))

        await _gf_provider().fetch(ticker=ticker)

        assert _gf_quotes(fake_network) == [quote]

    async def test_isin_is_resolved_by_the_search(self, fake_network):
        fake_network.post(GF_SEARCH, _gf_ok(_gf_fixture("search/googlefinance_ticker.txt")))
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        items = await _gf_provider().fetch(ticker="IBM", isin="US4592001014")

        assert len(items) == 6
        assert _gf_quotes(fake_network) == ["IBM:NYSE"]
        form = dict(httpx.QueryParams(fake_network.requests[0].content.decode()))
        assert json.loads(form["f.req"]) == [
            [["XB3kn", json.dumps(["US4592001014", None, 1]), None, "generic"]]
        ]

    async def test_non_us_isin_without_listing_is_not_read_as_a_us_ticker(self, fake_network):
        fake_network.post(GF_SEARCH, _gf_ok(GF_EMPTY_SEARCH))

        assert await _gf_provider().fetch(ticker="AIR", isin="NL0000235190") == []
        assert _gf_quotes(fake_network) == []

    async def test_us_ticker_on_nasdaq_takes_one_request(self, fake_network):
        fake_network.get(
            GF_QUOTE + "AAPL:NASDAQ", _gf_ok(_gf_fixture("googlefinance_aapl_news.html"))
        )

        assert len(await _gf_provider().fetch(ticker="AAPL")) == 6
        assert fake_network.calls(GF_SEARCH) == 0

    async def test_us_ticker_elsewhere_is_found_by_the_search(self, fake_network):
        fake_network.get(GF_QUOTE + "IBM:NASDAQ", _gf_ok(GF_GENERIC_PAGE))
        fake_network.post(GF_SEARCH, _gf_ok(_gf_fixture("search/googlefinance_ticker.txt")))
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        items = await _gf_provider().fetch(ticker="IBM")

        assert len(items) == 6
        # Neither IBM06:BKK, IBM:FRA nor the IBMO:BATS fund.
        assert _gf_quotes(fake_network) == ["IBM:NASDAQ", "IBM:NYSE"]

    async def test_search_without_answer_falls_back_to_nyse(self, fake_network):
        fake_network.get(GF_QUOTE + "IBM:NASDAQ", _gf_ok(GF_GENERIC_PAGE))
        fake_network.post(GF_SEARCH, httpx.Response(400, text=""))
        fake_network.get(GF_QUOTE + "IBM:NYSE", _gf_ok(_gf_fixture("googlefinance_aapl_news.html")))

        assert len(await _gf_provider().fetch(ticker="IBM")) == 6
        assert _gf_quotes(fake_network) == ["IBM:NASDAQ", "IBM:NYSE"]

    async def test_unknown_ticker_stops_after_the_search(self, fake_network):
        fake_network.get(GF_QUOTE, _gf_ok(GF_GENERIC_PAGE))
        fake_network.post(GF_SEARCH, _gf_ok(GF_EMPTY_SEARCH))

        assert await _gf_provider().fetch(ticker="ZZZZQQ") == []
        assert _gf_quotes(fake_network) == ["ZZZZQQ:NASDAQ"]

    async def test_known_page_without_news_stops_at_once(self, fake_network):
        fake_network.get(GF_QUOTE, _gf_ok(GF_PAGE_WITHOUT_NEWS))

        assert await _gf_provider().fetch(ticker="AIR.PA") == []
        assert len(fake_network.requests) == 1

    async def test_known_exchange_answered_by_the_generic_page_gives_nothing(self, fake_network):
        fake_network.get(GF_QUOTE, _gf_ok(GF_GENERIC_PAGE))

        assert await _gf_provider().fetch(ticker="ZZZZ.PA") == []
        assert len(fake_network.requests) == 1

    async def test_refused_page_gives_nothing(self, fake_network):
        fake_network.get(GF_QUOTE, httpx.Response(403, text="Forbidden"))

        assert await _gf_provider().fetch(ticker="AAPL") == []

    async def test_nothing_to_look_up(self, fake_network):
        assert await _gf_provider().fetch() == []
        assert fake_network.requests == []


class TestNewsServiceGoogleFinanceMapping:
    async def test_mapping_listing_and_isin_reach_the_provider(self, fake_network):
        """The "GoogleFinance" mapping of import_assets.py is the one of google_finance."""
        from news.news_service import NewsService

        fake_network.get(
            GF_QUOTE + "AAPL:NASDAQ", _gf_ok(_gf_fixture("googlefinance_aapl_news.html"))
        )
        svc = NewsService(db_session=MagicMock(), redis_client=None)
        svc._resolve_asset = AsyncMock(return_value=MagicMock(id=7, isin="US0378331005"))
        svc._resolve_listing = AsyncMock(return_value=MagicMock(id=3, exchange="NMS"))
        svc._get_provider_mappings = AsyncMock(
            return_value={
                "googlefinance": {
                    "url": "https://www.google.com/finance/quote/AAPL:NASDAQ",
                    "ticker": "AAPL",
                }
            }
        )
        svc._upsert_articles = AsyncMock(return_value=0)
        others = [p for p in svc._providers if p.name != "google_finance"]
        for provider in others:
            provider.fetch = AsyncMock(return_value=[])

        result = await svc.get_news("AAPL")

        assert result.count == 6
        assert result.providers == ["google_finance"]
        assert _gf_quotes(fake_network) == ["AAPL:NASDAQ"]
        others[0].fetch.assert_awaited_once()
        assert others[0].fetch.await_args.kwargs["isin"] == "US0378331005"
        assert others[0].fetch.await_args.kwargs["exchange"] == "NMS"
        # The mappings are read for the listing the ticker names.
        svc._get_provider_mappings.assert_awaited_once_with(7, 3)


class _AsyncSession:
    """The async face NewsService expects, over a real synchronous SQLite session."""

    def __init__(self, session):
        self._session = session

    async def execute(self, statement):
        return self._session.execute(statement)


class TestNewsServiceListingMappings:
    """Mapping and exchange of the listing the ticker names, on a real SQLite database.

    Airbus is listed in Paris (primary) and on Xetra, each listing with its own
    GoogleFinance mapping, and one bound to the whole asset. The ZoneBourse mapping
    is bound to the Paris listing, as the import stores every mapping. Boursorama
    has a mapping on each listing (Xetra's is the oldest) and none on the asset.
    """

    @pytest.fixture
    def svc(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from models import Asset, AssetListing, AssetMapping
        from news.news_service import NewsService

        engine = create_engine("sqlite://")
        tables = [Asset.__table__, AssetListing.__table__, AssetMapping.__table__]
        Asset.metadata.create_all(engine, tables=tables)
        with Session(engine) as session:
            airbus = Asset(id=1, ticker="AIR", exchange="PAR", isin="NL0000235190")
            session.add(airbus)
            session.flush()
            # Xetra is inserted first: the primary listing must win by is_primary, not by id.
            xetra = AssetListing(id=10, asset_id=1, ticker="AIR", exchange="XETR", currency="EUR")
            paris = AssetListing(
                id=11, asset_id=1, ticker="AIR", exchange="XPAR", currency="EUR", is_primary=True
            )
            session.add_all([xetra, paris])
            session.flush()
            session.add_all(
                [
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=10,
                        provider_name="GoogleFinance",
                        provider_ticker="ETR:AIR",
                    ),
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=11,
                        provider_name="GoogleFinance",
                        provider_ticker="EPA:AIR",
                    ),
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=None,
                        provider_name="GoogleFinance",
                        provider_ticker="AIR:EPA",
                    ),
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=11,
                        provider_name="zonebourse",
                        provider_url="https://www.zonebourse.com/cours/action/AIRBUS-4637/",
                    ),
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=10,
                        provider_name="boursorama",
                        provider_url="https://www.boursorama.com/cours/1zAIR/",
                    ),
                    AssetMapping(
                        asset_id=1,
                        asset_listing_id=11,
                        provider_name="boursorama",
                        provider_url="https://www.boursorama.com/cours/1rPAIR/",
                    ),
                ]
            )
            session.commit()
            yield NewsService(db_session=_AsyncSession(session))
        engine.dispose()

    async def _context(self, svc, ticker):
        asset = await svc._resolve_asset(ticker)
        listing = await svc._resolve_listing(asset, ticker)
        mappings = await svc._get_provider_mappings(asset.id, getattr(listing, "id", None))
        return listing.id, svc._listing_exchange(asset, listing), mappings

    @pytest.mark.parametrize(
        "ticker, listing_id, exchange, google",
        [
            ("AIR.DE", 10, "XETR", "ETR:AIR"),
            ("AIR.PA", 11, "XPAR", "EPA:AIR"),
            # The bare ticker names both listings: the primary one wins.
            ("AIR", 11, "XPAR", "EPA:AIR"),
        ],
    )
    async def test_mapping_of_the_listing_wins(self, svc, ticker, listing_id, exchange, google):
        found_listing, found_exchange, mappings = await self._context(svc, ticker)

        assert (found_listing, found_exchange) == (listing_id, exchange)
        assert mappings["googlefinance"]["ticker"] == google
        # The ZoneBourse page of the Paris listing gives the news of every listing.
        assert mappings["zonebourse"]["url"].endswith("AIRBUS-4637/")

    async def test_without_listing_the_mapping_of_the_asset_wins(self, svc):
        mappings = await svc._get_provider_mappings(1)

        assert mappings["googlefinance"]["ticker"] == "AIR:EPA"

    @pytest.mark.parametrize(
        "listing_id, boursorama",
        [
            # Each listing reads its own mapping.
            (10, "1zAIR/"),
            (11, "1rPAIR/"),
            # Without a listing, the primary one wins over the oldest mapping.
            (None, "1rPAIR/"),
        ],
    )
    async def test_mapping_of_another_listing_is_a_fallback(self, svc, listing_id, boursorama):
        mappings = await svc._get_provider_mappings(1, listing_id)

        assert mappings["boursorama"]["url"].endswith(boursorama)
        assert mappings["zonebourse"]["url"].endswith("AIRBUS-4637/")

    async def test_without_listing_the_exchange_of_the_asset_is_kept(self, svc):
        from models import Asset

        assert svc._listing_exchange(Asset(exchange=" PAR "), None) == "PAR"
        assert svc._listing_exchange(Asset(exchange=""), None) is None


# ── ZoneBourseNewsProvider ────────────────────────────────────────────────────


ZB_SEARCH = "zonebourse.com/async/search/quick"
ZB_LVMH = "https://www.zonebourse.com/cours/action/LVMH-4669/"
ZB_AIRBUS = "https://www.zonebourse.com/cours/action/AIRBUS-SE-4637/"


def _zb_search(page_href: str) -> httpx.Response:
    row = (
        f'<tr data-href="{page_href}"><td><i class="flag flag--16 flag__fr"></i></td>'
        '<td><a>X <span class="txt-muted">EUR</span></a></td>'
        '<td class="table-child--w80">MC</td></tr>'
    )
    return httpx.Response(200, json={"error": False, "data": f"<table>{row}</table>"})


class TestZoneBourseNewsProvider:
    def _provider(self):
        from news.providers.zonebourse_news import ZoneBourseNewsProvider

        return ZoneBourseNewsProvider()

    def _items(self, limit=20):
        return self._provider()._parse(_gf_fixture("zonebourse_lvmh_news.html"), limit)

    def test_rows_of_the_news_screener_are_read(self):
        items = self._items()

        assert len(items) == 8
        first = items[0]
        assert (
            first.title == "LVMH prépare la succession à la tête de sa marque phare Louis Vuitton"
        )
        assert first.url == (
            "https://www.zonebourse.com/actualite-bourse/"
            "lvmh-prepare-la-succession-a-la-tete-de-sa-marque-phare-louis-vuitton-ce7851dfda81f724"
        )
        assert first.published_at == datetime(2026, 12, 1, 10, 26, 14, tzinfo=timezone.utc)
        assert first.source == "MT Newswires"
        assert first.language == "fr" and first.provider == "zonebourse"

    def test_publishers_and_non_breaking_spaces(self):
        items = self._items()

        assert [i.source for i in items] == [
            "MT Newswires",
            "AWP",
            "Reuters",
            "Zonebourse.com",
            "Dow Jones",
            "Zonebourse.com",
            "Publicnow",
            "Reuters",
        ]
        assert items[3].title == (
            "LVMH : HSBC reste à conserver avec un objectif de cours réduit de 440 à 430 EUR."
        )
        assert items[4].published_at == datetime(2026, 11, 30, 17, 49, 14, tzinfo=timezone.utc)

    def test_limit_is_applied(self):
        assert len(self._items(limit=3)) == 3

    def test_the_title_of_the_date_is_read_in_the_time_of_paris(self):
        html = """
        <table id="newsScreener"><tr>
          <td><span class="js-date-relative" data-utc-date="soon" title="11:26:14 01/12/2026">4h</span></td>
          <td class="w-100"><a href="/actualite-bourse/x-1">Un titre assez long</a></td>
        </tr><tr>
          <td><span data-utc-date="" title="10:00:00 01/07/2026">x</span></td>
          <td class="w-100"><a href="/actualite-bourse/x-2">Un autre titre long</a></td>
        </tr><tr>
          <td><span data-utc-date="" title="99:00:00 41/07/2026">x</span></td>
          <td class="w-100"><a href="/actualite-bourse/x-3">Un troisième titre</a></td>
        </tr></table>
        """
        items = self._provider()._parse(html, 20)

        assert items[0].published_at == datetime(2026, 12, 1, 10, 26, 14, tzinfo=timezone.utc)
        assert items[1].published_at == datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
        assert items[2].published_at is None
        assert items[0].source == "ZoneBourse"

    def test_rows_without_an_article_link_are_skipped(self):
        html = """
        <table id="newsScreener">
          <tr><td>Pas de lien</td></tr>
          <tr><td class="w-100"><a href="/actualite-bourse/x">Bref</a></td></tr>
          <tr><td class="w-100"><a href="https://www.zonebourse.com/x">Un lien sans chemin</a></td></tr>
        </table>
        """
        items = self._provider()._parse(html, 20)

        assert [i.url for i in items] == ["https://www.zonebourse.com/x"]

    def test_former_layouts_are_still_read(self):
        items = self._provider()._parse(SAMPLE_HTML_ZONEBOURSE, 20)

        assert len(items) == 1
        assert "airbus" in items[0].title.lower()
        assert items[0].source == "Reuters"

    def test_former_layouts_without_date_or_with_a_source_span(self):
        html = """
        <div class="actu-item"><a href="https://www.zonebourse.com/a-1">Titre sans date ici</a></div>
        <div class="actu-item"><a href="/a-2">Titre avec source</a>
          <span class="source">il y a 3 min</span></div>
        <div class="actu-item"><span>pas de lien</span></div>
        <div class="actu-item"><a href="/a-3">Bref</a></div>
        """
        items = self._provider()._parse(html, 20)

        assert [i.url for i in items] == [
            "https://www.zonebourse.com/a-1",
            "https://www.zonebourse.com/a-2",
        ]
        assert items[0].published_at is None
        assert items[1].published_at is not None

    @pytest.mark.parametrize(
        "text", ["", "31/02/2026", "il y a 5 jours", "il y a 10 min", "30 février 2026", "xyz"]
    )
    def test_dates_that_are_relative_or_invalid(self, text):
        result = self._provider()._parse_zonebourse_date(text)
        if text.startswith("il y a"):
            assert result is not None and result < datetime.now(tz=timezone.utc)
        else:
            assert result is None

    def test_parse_date_slash(self):
        """16/05/2026 → 2026-05-16"""
        p = self._provider()
        result = p._parse_zonebourse_date("16/05/2026")
        assert result is not None
        assert result.year == 2026
        assert result.month == 5
        assert result.day == 16

    def test_parse_date_relative_hours(self):
        """ "il y a 2h" (2h ago) → now - 2h"""
        p = self._provider()
        result = p._parse_zonebourse_date("il y a 2h")
        now = datetime.now(tz=timezone.utc)
        assert result is not None
        diff = abs((result - (now - timedelta(hours=2))).total_seconds())
        assert diff < 60

    def test_parse_date_hier(self):
        """ "hier" (yesterday) → yesterday"""
        p = self._provider()
        result = p._parse_zonebourse_date("hier")
        now = datetime.now(tz=timezone.utc)
        expected_day = (now - timedelta(days=1)).date()
        assert result is not None
        assert result.date() == expected_day

    def test_parse_date_french_month(self):
        """ "15 mai 2026" (May 15, 2026) → 2026-05-15"""
        p = self._provider()
        result = p._parse_zonebourse_date("15 mai 2026")
        assert result is not None
        assert result.year == 2026
        assert result.month == 5
        assert result.day == 15

    @pytest.mark.parametrize(
        "provider_url",
        [
            ZB_LVMH,
            "http://zonebourse.com/cours/action/LVMH-4669/",
            "https://www.zonebourse.com/cours/action/LVMH-4669/actualites/",
            "https://www.zonebourse.com/cours/action/LVMH-4669/cotations/437426",
            "/cours/action/LVMH-4669",
        ],
    )
    def test_a_mapping_gives_the_share_page(self, provider_url):
        assert self._provider()._mapped_page(provider_url, None) == ZB_LVMH

    @pytest.mark.parametrize(
        "provider_url",
        [
            "http://169.254.169.254/cours/action/X-1/",
            "https://www.zonebourse.com/recherche/?q=MC",
            "https://www.zonebourse.com/cours/etf/ISHARES-CORE-MSCI-WORLD-U-37506791/",
            "https://www.zonebourse.com:8443/cours/action/LVMH-4669/",
        ],
    )
    def test_other_mappings_give_no_page(self, provider_url):
        assert self._provider()._mapped_page(provider_url, None) is None

    def test_a_mapping_ticker_is_a_page_slug(self):
        provider = self._provider()

        assert provider._mapped_page(None, "LVMH-4669") == ZB_LVMH
        assert provider._mapped_page(None, "../x") is None
        assert provider._mapped_page(None, "") is None

    async def test_mapping_page_gives_one_request_with_the_session_headers(
        self, fake_network, monkeypatch
    ):
        from financials.providers.ZoneBourse_provider import USER_AGENT_ENV_VAR

        monkeypatch.setenv(USER_AGENT_ENV_VAR, "ZoneBourseCustomUA/2.0")
        fake_network.get(ZB_LVMH + "actualite/", _gf_ok(_gf_fixture("zonebourse_lvmh_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA",
            provider_url=ZB_LVMH,
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert len(items) == 8
        assert fake_network.urls() == [ZB_LVMH + "actualite/"]
        sent = fake_network.requests[0].headers
        assert sent["User-Agent"] == "ZoneBourseCustomUA/2.0"
        assert sent["Sec-Fetch-Site"] == "none"
        # A typed navigation carries no Referer.
        assert "Referer" not in sent
        assert remembered == []

    async def test_isin_is_searched_then_the_page_is_remembered(self, fake_network):
        fake_network.post(ZB_SEARCH, _zb_search("/cours/action/LVMH-4669/cotations/437426"))
        fake_network.get(ZB_LVMH + "actualite/", _gf_ok(_gf_fixture("zonebourse_lvmh_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA",
            isin="FR0000121014",
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert len(items) == 8
        assert remembered == [(ZB_LVMH, "isin_search")]
        assert fake_network.urls() == [
            "https://www.zonebourse.com/async/search/quick",
            ZB_LVMH + "actualite/",
        ]
        assert b"search=FR0000121014" in fake_network.requests[0].content

    async def test_a_page_found_without_callback_is_read_all_the_same(self, fake_network):
        fake_network.post(ZB_SEARCH, _zb_search("/cours/action/LVMH-4669/"))
        fake_network.get(ZB_LVMH + "actualite/", _gf_ok(_gf_fixture("zonebourse_lvmh_news.html")))

        assert len(await self._provider().fetch(isin="FR0000121014")) == 8

    @pytest.mark.parametrize("answer", [httpx.Response(404, text=""), httpx.ConnectError("x")])
    async def test_a_page_whose_news_tab_fails_is_not_remembered(self, fake_network, answer):
        fake_network.post(ZB_SEARCH, _zb_search("/cours/action/LVMH-4669/"))
        fake_network.get(ZB_LVMH + "actualite/", answer)
        remembered = []

        items = await self._provider().fetch(
            isin="FR0000121014", remember_mapping=lambda *args: remembered.append(args)
        )

        assert items == [] and remembered == []

    async def test_ticker_is_searched_without_isin(self, fake_network):
        fake_network.post(ZB_SEARCH, _gf_ok(_gf_fixture("search/zonebourse_isin.json")))
        fake_network.get(ZB_AIRBUS + "actualite/", _gf_ok(_gf_fixture("zonebourse_lvmh_news.html")))
        remembered = []

        await self._provider().fetch(
            ticker="AIR.PA", remember_mapping=lambda *args: remembered.append(args)
        )

        assert remembered == [(ZB_AIRBUS, "ticker_search")]

    async def test_an_etf_found_by_the_search_has_no_news_page(self, fake_network):
        fake_network.post(
            ZB_SEARCH,
            httpx.Response(200, json={"error": False, "data": ""}),
            _gf_ok(_gf_fixture("search/zonebourse_etf_isin.json")),
        )
        remembered = []

        items = await self._provider().fetch(
            isin="IE00B4L5Y983", remember_mapping=lambda *args: remembered.append(args)
        )

        assert items == [] and remembered == []
        assert fake_network.calls("/cours/") == 0

    async def test_nothing_found_makes_no_page_request(self, fake_network):
        fake_network.post(ZB_SEARCH, httpx.Response(200, json={"error": False, "data": ""}))

        assert await self._provider().fetch(ticker="ZZZZ", isin="FR0000000000") == []
        assert fake_network.calls("/cours/") == 0
        # The ISIN among the companies, then among every instrument, then the ticker.
        assert fake_network.calls(ZB_SEARCH) == 3

    async def test_a_url_of_another_host_is_never_requested(self, fake_network):
        items = await self._provider().fetch(
            provider_url="http://169.254.169.254/cours/action/X-1/"
        )

        assert items == []
        assert fake_network.requests == []

    @pytest.mark.parametrize("answer", [httpx.Response(403, text=""), httpx.Response(404, text="")])
    async def test_a_refused_page_gives_nothing(self, fake_network, answer):
        fake_network.get(ZB_LVMH + "actualite/", answer)

        assert await self._provider().fetch(provider_url=ZB_LVMH) == []

    async def test_an_unreachable_page_gives_nothing(self, fake_network):
        fake_network.get(ZB_LVMH + "actualite/", httpx.ConnectError("reset"))

        assert await self._provider().fetch(provider_url=ZB_LVMH) == []


# ── BoursoramaNewsProvider ────────────────────────────────────────────────────

BO_SEARCH = "boursorama.com/recherche/ajax"
BO_NEWS = "https://www.boursorama.com/cours/actualites/"


class TestBoursoramaNewsProvider:
    def _provider(self):
        from news.providers.boursorama_news import BoursoramaNewsProvider

        return BoursoramaNewsProvider()

    def _items(self, limit=20):
        return self._provider()._parse(_gf_fixture("boursorama_lvmh_news.html"), limit)

    def test_items_of_the_news_list_are_read(self):
        items = self._items()

        assert [i.title for i in items] == [
            "La Bourse de Paris dans le vert avant l'audition de Jensen Huang",
            "LVMH remanie la direction de Louis Vuitton, dans un marché du luxe qui ralentit",
            "LVMH : Damien Bertrand nommé directeur général de Louis Vuitton",
            "LVMH nomme Yann Musquin DG de marque LVMH Fragrance Brands",
        ]
        assert items[0].url == (
            "https://www.boursorama.com/bourse/actualites/"
            "la-bourse-de-paris-dans-le-vert-avant-l-audition-de-jensen-huang-"
            "f5ca249bb7cb760f98ff8293d17a81d4"
        )
        assert [i.source for i in items] == ["AFP", "AFP", "Zonebourse", "Reuters"]
        assert all(i.language == "fr" and i.provider == "boursorama" for i in items)

    def test_dates_are_read_in_the_time_of_paris(self):
        items = self._items()

        # Winter (UTC+1), then summer (UTC+2).
        assert items[0].published_at == datetime(2026, 12, 1, 9, 10, tzinfo=timezone.utc)
        assert items[2].published_at == datetime(2026, 11, 30, 17, 24, tzinfo=timezone.utc)
        assert items[3].published_at == datetime(2026, 7, 23, 14, 8, tzinfo=timezone.utc)

    def test_summary_without_the_read_more_link_and_lazy_picture(self):
        items = self._items()

        assert items[0].summary.startswith("La Bourse de Paris évolue en hausse mardi")
        assert items[0].summary.endswith("Le CAC 40 prenait vers 09H50 ...")
        assert "Lire la suite" not in items[0].summary
        assert items[0].image_url == (
            "https://www.boursorama.com/static/i/content/images/a/b/c/"
            "abc91c03bd01645c9ceea4db0e6d89d6-235x140.jpg"
        )
        assert items[2].image_url is None

    def test_limit_is_applied(self):
        assert len(self._items(limit=2)) == 2

    def test_items_with_partial_markup(self):
        html = """
        <ul>
          <li class="c-list-details-news__line"><a href="/bourse/actualites/x">Pas de sujet</a></li>
          <li class="c-list-details-news__line">
            <a class="c-list-details-news__subject" href="/bourse/actualites/y" title="Bref"></a></li>
          <li class="c-list-details-news__line">
            <span class="c-source__time">31.02.2026</span>
            <img class="c-list-details-news__image" src="/static/i/a.jpg">
            <a class="c-list-details-news__subject" href="https://www.boursorama.com/z">Un titre long</a>
            <p class="c-list-details-news__content"><a href="/z">Lire la suite</a></p></li>
          <li class="c-list-details-news__line">
            <span class="c-source__time">hier</span>
            <img class="c-list-details-news__image" data-src="data:image/gif;base64,AAAA">
            <a class="c-list-details-news__subject" href="/bourse/actualites/w">Un autre titre</a></li>
          <li class="c-list-details-news__line">
            <span class="c-source__time">02.12.2026</span>
            <a class="c-list-details-news__subject" href="/bourse/actualites/v">Sans heure ici</a></li>
        </ul>
        """
        items = self._provider()._parse(html, 20)

        assert [i.title for i in items] == ["Un titre long", "Un autre titre", "Sans heure ici"]
        assert items[0].published_at is None
        assert items[0].summary is None
        assert items[0].image_url == "https://www.boursorama.com/static/i/a.jpg"
        assert items[0].source == "Boursorama"
        assert items[1].published_at is not None and items[1].image_url is None
        assert items[2].published_at == datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)

    def test_former_layouts_are_still_read(self):
        items = self._provider()._parse(SAMPLE_HTML_BOURSORAMA, 20)

        assert len(items) == 1
        assert items[0].published_at == datetime(2026, 5, 16, 9, 30, tzinfo=timezone.utc)

    def test_former_layouts_with_other_dates(self):
        html = """
        <div class="c-list-info-item"><span>pas de lien</span></div>
        <div class="c-list-info-item"><a href="https://www.boursorama.com/a">Bref</a></div>
        <div class="c-list-info-item"><a href="/a-1"><h3>Un titre sans date</h3></a>
          <span class="summary">Résumé</span></div>
        <div class="c-list-info-item"><a href="/a-2"><h3>Une date naive ISO</h3></a>
          <time datetime="2026-05-16T09:30:00">x</time></div>
        <div class="c-list-info-item"><a href="/a-3"><h3>Une date invalide</h3></a>
          <time datetime="demain">15 mai 2026</time></div>
        <div class="c-list-info-item"><a href="/a-4"><h3>Une date en texte</h3></a>
          <time>il y a 2h</time></div>
        """
        items = self._provider()._parse(html, 20)

        assert [i.url for i in items] == [
            "https://www.boursorama.com/a-1",
            "https://www.boursorama.com/a-2",
            "https://www.boursorama.com/a-3",
            "https://www.boursorama.com/a-4",
        ]
        assert items[0].published_at is None and items[0].summary == "Résumé"
        assert items[1].published_at == datetime(2026, 5, 16, 9, 30, tzinfo=timezone.utc)
        assert items[2].published_at == datetime(2026, 5, 15, tzinfo=timezone.utc)
        assert items[3].published_at is not None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", None),
            ("2026-05-16T09:30:00+00:00", datetime(2026, 5, 16, 9, 30, tzinfo=timezone.utc)),
            ("16/05/2026", datetime(2026, 5, 16, tzinfo=timezone.utc)),
            ("31/02/2026", None),
            ("31 février 2026", None),
            ("plus tard", None),
        ],
    )
    def test_french_dates(self, text, expected):
        assert self._provider()._parse_fr_date(text) == expected

    @pytest.mark.parametrize("text", ["il y a 5 min", "hier"])
    def test_relative_french_dates(self, text):
        result = self._provider()._parse_fr_date(text)

        assert result is not None and result < datetime.now(tz=timezone.utc)

    @pytest.mark.parametrize(
        ("provider_url", "provider_ticker", "symbol"),
        [
            ("https://www.boursorama.com/cours/1rPMC/", None, "1rPMC"),
            ("https://www.boursorama.com/cours/actualites/1zMOH/", None, "1zMOH"),
            (None, "1rPAIR", "1rPAIR"),
            ("https://evil.example/cours/1rPMC/", "FF55-AIR", "FF55-AIR"),
            (None, "../x", None),
            (None, None, None),
        ],
    )
    def test_the_symbol_of_a_mapping(self, provider_url, provider_ticker, symbol):
        assert self._provider()._mapped_symbol(provider_url, provider_ticker) == symbol

    async def test_mapping_page_gives_one_request(self, fake_network):
        fake_network.get(BO_NEWS + "1rPMC/", _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA",
            provider_url="https://www.boursorama.com/cours/1rPMC/",
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert len(items) == 4
        assert fake_network.urls() == [BO_NEWS + "1rPMC/"]
        assert remembered == []

    async def test_isin_and_place_are_searched_then_the_page_is_remembered(self, fake_network):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS + "1zMOH/", _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="MOH.DE",
            isin="FR0000121014",
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert len(items) == 4
        assert remembered == [("https://www.boursorama.com/cours/1zMOH/", "isin_search")]
        assert fake_network.requests[0].headers["X-Requested-With"] == "XMLHttpRequest"

    @pytest.mark.parametrize("answer", [httpx.Response(404, text=""), httpx.ConnectError("x")])
    async def test_a_page_whose_news_tab_fails_is_not_remembered(self, fake_network, answer):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS + "1rPMC/", answer)
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA",
            isin="FR0000121014",
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert items == [] and remembered == []

    async def test_a_us_ticker_never_reads_the_page_of_another_place(self, fake_network):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_ticker.html")))
        fake_network.get(BO_NEWS + "AIR/", _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))
        remembered = []

        await self._provider().fetch(
            ticker="AIR", remember_mapping=lambda *args: remembered.append(args)
        )

        assert remembered == [("https://www.boursorama.com/cours/AIR/", "ticker_search")]
        assert fake_network.calls(BO_NEWS) == 1

    async def test_a_refused_mapping_url_falls_back_to_the_search(self, fake_network):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS + "1rPMC/", _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))

        items = await self._provider().fetch(
            ticker="MC.PA", isin="FR0000121014", provider_url="https://evil.example/cours/X/"
        )

        assert len(items) == 4
        assert not fake_network.urls("evil.example")

    async def test_a_tracker_mapping_has_no_news(self, fake_network):
        items = await self._provider().fetch(
            ticker="IWDA.AS",
            provider_url="https://www.boursorama.com/bourse/trackers/cours/1rAIWDA/",
        )

        assert items == []
        assert fake_network.requests == []

    async def test_nothing_found_makes_no_news_request(self, fake_network):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_ticker.html")))

        assert await self._provider().fetch(ticker="ZZZ") == []
        assert fake_network.calls(BO_NEWS) == 0

    async def test_a_page_found_without_callback_is_read_all_the_same(self, fake_network):
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS + "1rPMC/", _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))

        assert len(await self._provider().fetch(isin="FR0000121014")) == 4

    @pytest.mark.parametrize("answer", [httpx.Response(404, text=""), httpx.ConnectError("reset")])
    async def test_a_missing_or_unreachable_page_gives_nothing(self, fake_network, answer):
        fake_network.get(BO_NEWS + "1rPMC/", answer)

        assert await self._provider().fetch(provider_ticker="1rPMC") == []


# ── InvestingComNewsProvider ──────────────────────────────────────────────────

IN_INNER = "investing.com/search/service/SearchInnerPage"
IN_V2 = "api.investing.com/api/search/v2/search"
IN_PD = "endpoints.investing.com/pd-instruments/v1/instruments/search"
IN_LVMH = "https://www.investing.com/equities/l.v.m.h."
IN_AAPL_NEWS = "https://www.investing.com/equities/apple-computer-inc-news"


def _in_search_misses_then(network, pd_fixture):
    network.post(IN_INNER, httpx.Response(404, text=""))
    network.get(IN_V2, httpx.Response(200, json={"quotes": []}))
    network.get(IN_PD, _gf_ok(_gf_fixture(pd_fixture)))


class TestInvestingComNewsProvider:
    def _provider(self):
        from news.providers.investing_news import InvestingComNewsProvider

        return InvestingComNewsProvider()

    def test_articles_of_the_english_edition(self):
        items = self._provider()._parse(_gf_fixture("investing_aapl_news.html"), 20, IN_AAPL_NEWS)

        assert [i.source for i in items] == ["Investing.com"] * 3
        assert items[0].title == (
            "People Inc. stock rating reiterated by StoneX on Apple AI partnership"
        )
        assert items[0].published_at == datetime(2026, 12, 1, 14, 40, 57, tzinfo=timezone.utc)
        assert items[2].published_at == datetime(2026, 11, 30, 15, 2, 3, tzinfo=timezone.utc)
        assert items[1].summary.startswith("Investing.com — The Cyber Monday sale")
        assert items[0].image_url == "https://content-media.investing.com/news/LYNXMPEB3M0XB_L.jpg"
        assert all(i.language == "en" for i in items)

    def test_articles_of_the_french_edition(self):
        [item] = self._provider()._parse(
            _gf_fixture("investing_lvmh_fr_news.html"),
            20,
            "https://fr.investing.com/equities/l.v.m.h.-news",
        )

        assert item.language == "fr"
        assert item.source == "Investing.com"
        assert item.url.startswith("https://fr.investing.com/news/stock-market-news/")

    def test_a_relative_link_belongs_to_the_edition_read(self):
        html = """
        <article data-test="article-item">
          <a data-test="article-title-link" href="/news/pro/un-article-123">Un article en français</a>
        </article>
        """
        [item] = self._provider()._parse(html, 20, "https://fr.investing.com/equities/eads-news")

        assert item.url == "https://fr.investing.com/news/pro/un-article-123"
        assert item.language == "fr"

    @pytest.mark.parametrize(
        ("provider_url", "page"),
        [
            ("https://www.investing.com/equities/eads", "https://www.investing.com/equities/eads"),
            (
                "https://www.investing.com/equities/eads-news",
                "https://www.investing.com/equities/eads",
            ),
            (
                "https://fr.investing.com/equities/eads/ratios",
                "https://fr.investing.com/equities/eads",
            ),
            ("https://www.investing.com/equities/l.v.m.h.?cid=29450", IN_LVMH),
            ("https://evil.example/equities/eads", None),
        ],
    )
    def test_the_equity_page_of_a_mapping(self, provider_url, page):
        assert self._provider()._mapped_page(provider_url, None) == page

    async def test_mapping_page_gives_one_request(self, fake_network):
        fake_network.get(IN_AAPL_NEWS, _gf_ok(_gf_fixture("investing_aapl_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="AAPL",
            provider_url="https://www.investing.com/equities/apple-computer-inc",
            remember_mapping=lambda *args: remembered.append(args),
        )

        assert len(items) == 3
        assert fake_network.urls() == [IN_AAPL_NEWS]
        assert remembered == []

    async def test_isin_is_resolved_by_the_search_of_the_site(self, fake_network):
        _in_search_misses_then(fake_network, "search/investing_lvmh_isin.json")
        fake_network.get(IN_LVMH + "-news", _gf_ok(_gf_fixture("investing_aapl_news.html")))
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA", isin="FR0000121014", remember_mapping=lambda *a: remembered.append(a)
        )

        assert len(items) == 3
        assert remembered == [(IN_LVMH, "isin_search")]
        assert fake_network.urls()[-1] == IN_LVMH + "-news"

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(403, text="<title>Just a moment...</title>"),
            httpx.Response(200, text="<title>Just a moment...</title>"),
        ],
        ids=["refused", "challenge"],
    )
    async def test_a_page_whose_news_are_refused_is_not_remembered(self, fake_network, answer):
        _in_search_misses_then(fake_network, "search/investing_lvmh_isin.json")
        fake_network.get(IN_LVMH + "-news", answer)
        remembered = []

        items = await self._provider().fetch(
            ticker="MC.PA", isin="FR0000121014", remember_mapping=lambda *a: remembered.append(a)
        )

        assert items == [] and remembered == []

    async def test_nothing_found_makes_no_news_request(self, fake_network):
        fake_network.post(IN_INNER, httpx.Response(200, json={"quotes": []}))
        fake_network.get(IN_V2, httpx.Response(200, json={"quotes": []}))
        fake_network.get(IN_PD, httpx.Response(200, json={"instruments": []}))

        assert await self._provider().fetch(ticker="ZZZZ") == []
        assert fake_network.calls("-news") == 0

    async def test_a_page_found_without_callback_is_read_all_the_same(self, fake_network):
        _in_search_misses_then(fake_network, "search/investing_lvmh_isin.json")
        fake_network.get(IN_LVMH + "-news", _gf_ok(_gf_fixture("investing_aapl_news.html")))

        assert len(await self._provider().fetch(isin="FR0000121014")) == 3

    @pytest.mark.parametrize(
        ("answer", "attempts"),
        [
            # Cloudflare's refusal is answered at once, never retried.
            (httpx.Response(403, text="<title>Just a moment...</title>"), 1),
            (httpx.ConnectError("reset"), 3),
        ],
        ids=["cloudflare-403", "unreachable"],
    )
    async def test_a_refused_or_unreachable_page_gives_nothing(
        self, fake_network, answer, attempts
    ):
        fake_network.get(IN_AAPL_NEWS, answer)

        assert await self._provider().fetch(provider_ticker="apple-computer-inc") == []
        assert fake_network.calls(IN_AAPL_NEWS) == attempts

    def test_items_without_link_or_title_and_unreadable_dates(self):
        html = """
        <html lang="en-US"><body>
        <article data-test="article-item"><span>No link</span></article>
        <article data-test="article-item"><a href="/news/x">Bad</a></article>
        <article data-test="article-item">
          <a data-test="article-title-link" href="/news/y-1">A title long enough</a>
          <time datetime="yesterday">Yesterday</time>
        </article>
        </body></html>
        """
        [item] = self._provider()._parse(html, 20)

        assert item.url == "https://www.investing.com/news/y-1"
        assert item.published_at is None and item.language == "en"

    def test_a_mapping_ticker_with_a_path_is_refused(self):
        assert self._provider()._mapped_page(None, "eads/../admin") is None
        assert (
            self._provider()._mapped_page(None, "eads") == "https://www.investing.com/equities/eads"
        )


# ── NewsService ───────────────────────────────────────────────────────────────


def _make_raw_item(
    title: str = "Test Article",
    url: str = "https://example.com/article",
    provider: str = "test",
    published_at: datetime = None,
    language: str = "en",
) -> RawNewsItem:
    return RawNewsItem(
        title=title,
        url=url,
        provider=provider,
        published_at=published_at or datetime.now(tz=timezone.utc),
        language=language,
    )


class TestNewsServiceDeduplicate:
    """Tests on deduplication logic (no DB required)."""

    def _service(self):
        from news.news_service import NewsService

        db_mock = MagicMock()
        return NewsService(db_session=db_mock, redis_client=None)

    def test_deduplicate_by_exact_url(self):
        """2 articles with the same URL → only 1 kept."""
        svc = self._service()
        items = [
            _make_raw_item(url="https://example.com/article", title="Article A"),
            _make_raw_item(url="https://example.com/article", title="Article B"),
        ]
        result = svc._deduplicate(items)
        assert len(result) == 1

    def test_deduplicate_url_with_utm_params(self):
        """Same URL with/without UTM → only 1 kept."""
        svc = self._service()
        items = [
            _make_raw_item(url="https://example.com/article?utm_source=twitter"),
            _make_raw_item(url="https://example.com/article?utm_source=facebook"),
        ]
        result = svc._deduplicate(items)
        assert len(result) == 1

    def test_deduplicate_url_trailing_slash(self):
        """URL with/without trailing slash → only 1 kept."""
        svc = self._service()
        items = [
            _make_raw_item(url="https://example.com/article/"),
            _make_raw_item(url="https://example.com/article"),
        ]
        result = svc._deduplicate(items)
        assert len(result) == 1

    def test_deduplicate_by_similar_title(self):
        """2 articles with titles >85% similar → only 1 kept (the newest)."""
        svc = self._service()
        older = _make_raw_item(
            url="https://example.com/1",
            title="Airbus receives record order for 500 aircraft",
            published_at=datetime(2026, 5, 16, 9, 0, tzinfo=timezone.utc),
        )
        newer = _make_raw_item(
            url="https://example.com/2",
            title="Airbus receives record order for 500 aircrafts",  # very similar
            published_at=datetime(2026, 5, 16, 10, 0, tzinfo=timezone.utc),
        )
        result = svc._deduplicate([older, newer])
        assert len(result) == 1
        # The most recent is kept
        assert result[0].url == "https://example.com/2"

    def test_different_articles_not_deduplicated(self):
        """2 different articles → both are kept."""
        svc = self._service()
        items = [
            _make_raw_item(
                url="https://example.com/1",
                title="Airbus receives record order",
            ),
            _make_raw_item(
                url="https://example.com/2",
                title="Boeing reports quarterly loss",
            ),
        ]
        result = svc._deduplicate(items)
        assert len(result) == 2

    def test_sorted_by_published_at_desc(self):
        """Articles sorted by published_at DESC."""
        svc = self._service()
        items = [
            _make_raw_item(
                url="https://example.com/old",
                title="Old news",
                published_at=datetime(2026, 5, 14, tzinfo=timezone.utc),
            ),
            _make_raw_item(
                url="https://example.com/new",
                title="New news",
                published_at=datetime(2026, 5, 16, tzinfo=timezone.utc),
            ),
        ]
        result = svc._deduplicate(items)
        assert result[0].url == "https://example.com/new"

    def test_normalize_url_lowercase(self):
        """_normalize_url lowercase + strip UTM + strip fragment."""
        svc = self._service()
        url = "https://Example.com/Article?utm_source=tw#section"
        norm = svc._normalize_url(url)
        assert "Example" not in norm
        assert "utm_source" not in norm
        assert "#section" not in norm


class TestNewsServiceCache:
    """Tests on Redis cache."""

    @pytest.mark.asyncio
    async def test_get_news_cache_hit(self):
        """
        Second identical call → returned from Redis (cached=True).
        No provider called.
        """
        from news.news_service import NewsService

        cached_data = {
            "ticker": "AAPL",
            "isin": None,
            "count": 1,
            "providers": ["yfinance"],
            "cached": False,
            "articles": [
                {
                    "id": None,
                    "title": "Apple news",
                    "url": "https://example.com/1",
                    "summary": None,
                    "image_url": None,
                    "source": None,
                    "provider": "yfinance",
                    "author": None,
                    "published_at": None,
                    "fetched_at": None,
                    "sentiment": None,
                    "sentiment_score": None,
                    "related_tickers": [],
                    "language": "en",
                }
            ],
        }

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=json.dumps(cached_data))

        db_mock = MagicMock()
        svc = NewsService(db_session=db_mock, redis_client=redis_mock)

        result = await svc.get_news("AAPL")

        assert result.cached is True
        assert result.count == 1
        redis_mock.get.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_news_cache_miss_calls_providers(self):
        """
        Cache miss → providers are called.
        """
        from news.news_service import NewsService

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        redis_mock.setex = AsyncMock()

        db_mock = AsyncMock()
        db_mock.execute = AsyncMock(
            return_value=MagicMock(
                scalars=MagicMock(
                    return_value=MagicMock(
                        first=MagicMock(return_value=None), all=MagicMock(return_value=[])
                    )
                )
            )
        )
        db_mock.commit = AsyncMock()
        db_mock.rollback = AsyncMock()

        svc = NewsService(db_session=db_mock, redis_client=redis_mock)

        # Replace all providers with mocks returning []
        for p in svc._providers:
            p.fetch = AsyncMock(return_value=[])

        result = await svc.get_news("AAPL")

        assert result.cached is False
        assert result.ticker == "AAPL"


class TestNewsServiceProviderFailure:
    """Tests on provider error resilience."""

    @pytest.mark.asyncio
    async def test_provider_exception_does_not_block(self):
        """
        One provider raises an exception → the others continue.
        """
        from news.news_service import NewsService

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        redis_mock.setex = AsyncMock()

        db_mock = AsyncMock()
        db_mock.execute = AsyncMock(
            return_value=MagicMock(
                scalars=MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            )
        )
        db_mock.commit = AsyncMock()
        db_mock.rollback = AsyncMock()

        svc = NewsService(db_session=db_mock, redis_client=redis_mock)

        good_item = _make_raw_item(
            title="Good article", url="https://ok.com/1", provider="good_provider"
        )

        # First provider raises an exception, second returns an article
        svc._providers[0].fetch = AsyncMock(side_effect=RuntimeError("crash"))
        for p in svc._providers[1:]:
            p.fetch = AsyncMock(return_value=[good_item])

        result = await svc.get_news("AAPL")

        # At least one article returned from functional providers
        assert result.count >= 1

    @pytest.mark.asyncio
    async def test_all_providers_fail_returns_empty(self):
        """All providers fail → empty response without exception."""
        from news.news_service import NewsService

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        redis_mock.setex = AsyncMock()

        db_mock = AsyncMock()
        db_mock.execute = AsyncMock(
            return_value=MagicMock(
                scalars=MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            )
        )
        db_mock.commit = AsyncMock()
        db_mock.rollback = AsyncMock()

        svc = NewsService(db_session=db_mock, redis_client=redis_mock)
        for p in svc._providers:
            p.fetch = AsyncMock(side_effect=RuntimeError("all crash"))

        result = await svc.get_news("UNKNOWN")
        assert result.count == 0
        assert result.articles == []


class TestNewsServiceUpsert:
    """Tests on database persistence."""

    @pytest.mark.asyncio
    async def test_upsert_persists_articles(self):
        """After get_news → _upsert_articles is called."""
        from news.news_service import NewsService

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        redis_mock.setex = AsyncMock()

        db_mock = AsyncMock()
        db_mock.execute = AsyncMock(
            return_value=MagicMock(
                scalars=MagicMock(
                    return_value=MagicMock(
                        first=MagicMock(return_value=MagicMock(id=1, isin="NL000")),
                        all=MagicMock(return_value=[]),
                    )
                )
            )
        )
        db_mock.commit = AsyncMock()
        db_mock.rollback = AsyncMock()

        svc = NewsService(db_session=db_mock, redis_client=redis_mock)
        upsert_called = []

        async def track_upsert(items, asset_id, ticker):
            upsert_called.append((asset_id, len(items)))
            return len(items)

        svc._upsert_articles = track_upsert

        good_item = _make_raw_item(title="Article", url="https://test.com/1", provider="yfinance")
        for p in svc._providers:
            p.fetch = AsyncMock(return_value=[good_item])

        await svc.get_news("AIR.PA")

        assert len(upsert_called) >= 1


class TestNewsServiceLanguageFilter:
    """Tests on language filtering."""

    @pytest.mark.asyncio
    async def test_language_filter_applied(self):
        """get_news(language='fr') → only articles with language='fr'."""
        from news.news_service import NewsService

        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        redis_mock.setex = AsyncMock()

        db_mock = AsyncMock()
        db_mock.execute = AsyncMock(
            return_value=MagicMock(
                scalars=MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))
            )
        )
        db_mock.commit = AsyncMock()
        db_mock.rollback = AsyncMock()

        svc = NewsService(db_session=db_mock, redis_client=redis_mock)

        fr_item = _make_raw_item(
            title="Article FR", url="https://fr.com/1", provider="zonebourse", language="fr"
        )
        en_item = _make_raw_item(
            title="Article EN", url="https://en.com/1", provider="yfinance", language="en"
        )

        for p in svc._providers:
            p.fetch = AsyncMock(return_value=[fr_item, en_item])

        result = await svc.get_news("AIR.PA", language="fr")
        for article in result.articles:
            assert article.language == "fr"


# ── Provider mappings of a listing (asset_mappings) ───────────────────────────

LVMH_ID = 3
LVMH_PARIS = 30
LVMH_XETRA = 31


@pytest.fixture
def lvmh_session():
    """LVMH listed in Paris and on XETRA, in a synchronous SQLite session."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from models import Asset, AssetListing, Base

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add_all(
        [
            Asset(id=LVMH_ID, ticker="MC", name="LVMH", isin="FR0000121014", is_active=True),
            AssetListing(
                id=LVMH_PARIS,
                asset_id=LVMH_ID,
                ticker="MC",
                exchange="PAR",
                currency="EUR",
                is_primary=True,
                is_active=True,
            ),
            AssetListing(
                id=LVMH_XETRA,
                asset_id=LVMH_ID,
                ticker="MOH",
                exchange="GER",
                currency="EUR",
                is_primary=False,
                is_active=True,
            ),
        ]
    )
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _database(session):
    """An AsyncSession stand-in running the statements on a synchronous SQLite session."""
    database = MagicMock()
    database.execute = AsyncMock(side_effect=session.execute)
    database.commit = AsyncMock(side_effect=session.commit)
    database.rollback = AsyncMock(side_effect=session.rollback)
    database.add = session.add
    return database


def _add_mapping(session, provider_name, url, listing_id=None, source="isin_search", **extra):
    from models import AssetMapping

    row = AssetMapping(
        asset_id=LVMH_ID,
        asset_listing_id=listing_id,
        provider_name=provider_name,
        provider_url=url,
        source=source,
        is_active=extra.pop("is_active", True),
        **extra,
    )
    session.add(row)
    session.commit()
    return row


def _stored(session, provider_name):
    from sqlalchemy import func, select

    from models import AssetMapping

    session.expire_all()
    return (
        session.execute(
            select(AssetMapping)
            .where(func.lower(AssetMapping.provider_name) == provider_name.lower())
            .order_by(AssetMapping.id)
        )
        .scalars()
        .all()
    )


class TestNewsPageReadByTheFundamentals:
    """A page stored by /news is read by /fundamental for the listing asked."""

    PAGE = "https://www.zonebourse.com/cours/action/ASTRAZENECA-PLC-4000930/"
    HTML = (
        "<html><body><h1>Cours AstraZeneca PLC</h1>"
        '<div class="is__realtime-last"><span class="js-last">11 234,0</span>'
        "<sup>GBP</sup></div>"
        '<div class="grid py-5"><div class="c">Objectif de cours Moyen</div>'
        '<div class="c-auto"><span class="last">12 500,00</span>GBP</div></div>'
        "<table><tr><td>Chiffre d'affaires</td><td>45,8 Md</td></tr></table>"
        "</body></html>"
    )

    async def test_a_sek_listing_does_not_get_the_figures_of_the_gbp_page(self, fake_network):
        from sqlalchemy import create_engine, select
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from financials.provider_runner import FinancialProviderRunner
        from financials.providers.ZoneBourse_provider import ZoneBourseProvider
        from models import Asset, AssetListing, AssetMapping, Base
        from news.news_service import NewsService

        engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        session.add_all(
            [
                Asset(id=7, ticker="AZN", name="AstraZeneca", isin="GB0009895292", is_active=True),
                AssetListing(
                    id=71,
                    asset_id=7,
                    ticker="AZN",
                    exchange="STO",
                    currency="SEK",
                    is_primary=True,
                    is_active=True,
                ),
            ]
        )
        session.commit()
        try:
            # /news/AZN.ST found the synthesis page of ZoneBourse and stored it.
            await NewsService(db_session=_database(session))._remember_provider_mapping(
                7, 71, "ZoneBourse", self.PAGE, "isin_search"
            )
            mapping = session.execute(select(AssetMapping)).scalars().one()
            fake_network.get("zonebourse.com/cours/action/ASTRAZENECA-PLC-4000930/", _gf_ok(self.HTML))

            # /fundamental/AZN.ST then reads that page through the runner.
            runner = FinancialProviderRunner(
                {"ZoneBourse": {"type": "async", "class": ZoneBourseProvider}}
            )
            results, raw_providers = await runner.run(
                ticker="AZN.ST",
                isin="GB0009895292",
                provider_params=["ZoneBourse"],
                asset_mappings={"zonebourse": mapping},
            )
        finally:
            session.close()
            engine.dispose()

        figures = results["ZoneBourse"]
        assert raw_providers["ZoneBourse"] == self.PAGE
        assert figures.get("revenue")
        assert "price" not in figures
        assert "currency" not in figures
        assert "target_price" not in figures


class TestNewsServiceMappingScopes:
    """Which mapping a listing reads, and from which scope, on the LVMH catalogue."""

    async def _mappings(self, session, listing_id):
        from news.news_service import NewsService

        service = NewsService(db_session=_database(session))
        return await service._get_provider_mappings(LVMH_ID, listing_id)

    async def test_the_mapping_of_the_listing_wins_over_the_one_of_no_listing(self, lvmh_session):
        session = lvmh_session
        _add_mapping(session, "Boursorama", "https://www.boursorama.com/cours/1zMOH/")
        _add_mapping(session, "Boursorama", "https://www.boursorama.com/cours/1rPMC/", LVMH_PARIS)

        mappings = await self._mappings(session, LVMH_PARIS)

        assert mappings["boursorama"]["url"] == "https://www.boursorama.com/cours/1rPMC/"

    async def test_each_mapping_tells_its_scope(self, lvmh_session):
        session = lvmh_session
        _add_mapping(session, "Boursorama", "https://www.boursorama.com/cours/1rPMC/", LVMH_PARIS)
        _add_mapping(session, "ZoneBourse", "https://www.zonebourse.com/cours/action/LVMH-4669/")

        paris = await self._mappings(session, LVMH_PARIS)
        xetra = await self._mappings(session, LVMH_XETRA)

        assert paris["boursorama"]["scope"] == "listing"
        assert paris["zonebourse"]["scope"] == xetra["zonebourse"]["scope"] == "asset"
        # The mapping of the Paris listing is only a fallback for Xetra.
        assert xetra["boursorama"]["scope"] == "other"

    async def test_without_listing_the_mapping_of_no_listing_wins(self, lvmh_session):
        session = lvmh_session
        _add_mapping(
            session, "ZoneBourse", "https://www.zonebourse.com/cours/action/A-1/", LVMH_PARIS
        )
        _add_mapping(session, "ZoneBourse", "https://www.zonebourse.com/cours/action/B-2/")

        mappings = await self._mappings(session, None)

        assert mappings["zonebourse"]["url"] == "https://www.zonebourse.com/cours/action/B-2/"

    async def test_an_inactive_mapping_is_not_read(self, lvmh_session):
        session = lvmh_session
        _add_mapping(
            session,
            "ZoneBourse",
            "https://www.zonebourse.com/cours/action/A-1/",
            LVMH_PARIS,
            is_active=False,
        )

        assert await self._mappings(session, LVMH_PARIS) == {}


class TestNewsServiceRemembersPages:
    async def _remember(self, session, listing_id, url, source="isin_search", name="ZoneBourse"):
        from news.news_service import NewsService

        service = NewsService(db_session=_database(session))
        await service._remember_provider_mapping(LVMH_ID, listing_id, name, url, source)

    async def test_a_page_found_is_stored_on_the_listing(self, lvmh_session):
        session = lvmh_session

        await self._remember(
            session, LVMH_PARIS, "https://www.zonebourse.com/cours/action/LVMH-4669/"
        )

        [row] = _stored(session, "ZoneBourse")
        assert row.provider_name == "ZoneBourse"
        assert row.asset_listing_id == LVMH_PARIS
        assert row.provider_url == "https://www.zonebourse.com/cours/action/LVMH-4669/"
        assert row.source == "isin_search"
        assert row.is_active and row.confidence_score == 1.0
        assert row.last_verified_at is not None

    async def test_a_page_found_again_updates_the_row_without_doubling_it(self, lvmh_session):
        session = lvmh_session
        _add_mapping(
            session,
            "zonebourse",
            "https://www.zonebourse.com/cours/action/OLD-1/",
            LVMH_PARIS,
            is_active=False,
            failure_count=4,
        )

        await self._remember(
            session,
            LVMH_PARIS,
            "https://www.zonebourse.com/cours/action/LVMH-4669/",
            "ticker_search",
        )

        [row] = _stored(session, "ZoneBourse")
        assert row.provider_url == "https://www.zonebourse.com/cours/action/LVMH-4669/"
        assert row.source == "ticker_search"
        assert row.is_active and row.failure_count == 0

    async def test_each_listing_keeps_its_own_page(self, lvmh_session):
        session = lvmh_session

        await self._remember(
            session, LVMH_PARIS, "https://www.boursorama.com/cours/1rPMC/", name="Boursorama"
        )
        await self._remember(
            session, LVMH_XETRA, "https://www.boursorama.com/cours/1zMOH/", name="Boursorama"
        )

        rows = _stored(session, "Boursorama")
        assert {(r.asset_listing_id, r.provider_url) for r in rows} == {
            (LVMH_PARIS, "https://www.boursorama.com/cours/1rPMC/"),
            (LVMH_XETRA, "https://www.boursorama.com/cours/1zMOH/"),
        }

    async def test_without_listing_one_row_of_no_listing_is_kept(self, lvmh_session):
        session = lvmh_session

        await self._remember(session, None, "https://www.zonebourse.com/cours/action/A-1/")
        await self._remember(session, None, "https://www.zonebourse.com/cours/action/B-2/")

        [row] = _stored(session, "ZoneBourse")
        assert row.asset_listing_id is None
        assert row.provider_url == "https://www.zonebourse.com/cours/action/B-2/"

    async def test_a_page_stored_meanwhile_by_another_request_is_updated(self, lvmh_session):
        from news.news_service import NewsService

        session = lvmh_session
        database = _database(session)
        lookups = 0

        def execute(statement, *args, **kwargs):
            # Another request stores its page right after this one found none.
            nonlocal lookups
            result = session.execute(statement, *args, **kwargs)
            lookups += 1
            if lookups == 1:
                _add_mapping(session, "ZoneBourse", "https://www.zonebourse.com/cours/action/A-1/")
            return result

        database.execute = AsyncMock(side_effect=execute)
        service = NewsService(db_session=database)

        await service._remember_provider_mapping(
            LVMH_ID, None, "ZoneBourse", "https://www.zonebourse.com/cours/action/B-2/", "isin_search"
        )

        [row] = _stored(session, "ZoneBourse")
        assert row.asset_listing_id is None
        assert row.provider_url == "https://www.zonebourse.com/cours/action/B-2/"
        assert lookups == 2

    async def test_a_second_mapping_of_no_listing_is_refused(self, lvmh_session):
        from sqlalchemy.exc import IntegrityError

        _add_mapping(lvmh_session, "ZoneBourse", "https://www.zonebourse.com/cours/action/A-1/")
        with pytest.raises(IntegrityError):
            _add_mapping(lvmh_session, "ZoneBourse", "https://www.zonebourse.com/cours/action/B-2/")
        lvmh_session.rollback()

    async def test_a_mapping_written_by_hand_is_never_replaced(self, lvmh_session):
        session = lvmh_session
        _add_mapping(
            session,
            "ZoneBourse",
            "https://www.zonebourse.com/cours/action/MANUAL-1/",
            LVMH_PARIS,
            source="manual",
        )

        await self._remember(
            session, LVMH_PARIS, "https://www.zonebourse.com/cours/action/LVMH-4669/"
        )

        [row] = _stored(session, "ZoneBourse")
        assert row.provider_url == "https://www.zonebourse.com/cours/action/MANUAL-1/"
        assert row.source == "manual"

    async def test_a_database_error_is_logged_and_rolled_back(self, caplog):
        from sqlalchemy.exc import OperationalError

        from news.news_service import NewsService

        database = MagicMock()
        database.execute = AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("down")))
        database.rollback = AsyncMock()
        service = NewsService(db_session=database)

        await service._remember_provider_mapping(
            LVMH_ID,
            LVMH_PARIS,
            "ZoneBourse",
            "https://www.zonebourse.com/cours/action/X-1/",
            "isin_search",
        )

        database.rollback.assert_awaited_once()
        assert "Could not store the ZoneBourse page" in caplog.text


class _SearchingProvider:
    """A news provider that finds its page by a search when no mapping gives it."""

    name = "searching"
    mapping_key = "searchsite"
    mapping_provider_name = "SearchSite"

    def __init__(self, scope: str = "company"):
        self.mapping_scope = scope
        self.calls = []

    async def fetch(self, **kwargs):
        self.calls.append(kwargs)
        remember = kwargs.get("remember_mapping")
        if not kwargs.get("provider_url") and remember:
            remember("https://search.example/quote/MC", "isin_search")
        return [
            _make_raw_item(
                title="Article of the page", url="https://search.example/a/1", provider=self.name
            )
        ]


class TestNewsServiceStoresResolvedPages:
    def _service(self, session, provider):
        from news.news_service import NewsService

        service = NewsService(db_session=_database(session), redis_client=None)
        service._providers = [provider]
        service._upsert_articles = AsyncMock(return_value=1)
        return service

    async def test_the_page_found_is_stored_then_read_without_a_new_search(self, lvmh_session):
        session = lvmh_session
        provider = _SearchingProvider()
        service = self._service(session, provider)

        await service.get_news("MC.PA")
        [row] = _stored(session, "SearchSite")
        await service.get_news("MC.PA", force_refresh=True)

        assert row.asset_listing_id == LVMH_PARIS
        assert row.provider_url == "https://search.example/quote/MC"
        first, second = provider.calls
        assert first["provider_url"] is None and first["isin"] == "FR0000121014"
        assert second["provider_url"] == "https://search.example/quote/MC"
        assert len(_stored(session, "SearchSite")) == 1

    async def test_a_page_of_one_place_is_searched_for_another_listing(self, lvmh_session):
        """Boursorama: the page of Paris (1rPMC) never gives the news of Xetra."""
        session = lvmh_session
        _add_mapping(session, "SearchSite", "https://search.example/quote/MC", LVMH_PARIS)
        provider = _SearchingProvider(scope="listing")

        await self._service(session, provider).get_news("MOH.DE")

        assert provider.calls[0]["provider_url"] is None
        rows = _stored(session, "SearchSite")
        assert {r.asset_listing_id for r in rows} == {LVMH_PARIS, LVMH_XETRA}

    async def test_a_company_page_of_another_listing_is_read_without_a_search(self, lvmh_session):
        """ZoneBourse, Investing.com, Google Finance: a company has the same news everywhere."""
        session = lvmh_session
        _add_mapping(session, "SearchSite", "https://search.example/quote/MC", LVMH_PARIS)
        provider = _SearchingProvider()

        await self._service(session, provider).get_news("MOH.DE")

        assert provider.calls[0]["provider_url"] == "https://search.example/quote/MC"
        [row] = _stored(session, "SearchSite")
        assert row.asset_listing_id == LVMH_PARIS

    async def test_a_ticker_outside_the_catalogue_stores_nothing(self):
        from news.news_service import NewsService

        provider = _SearchingProvider()
        service = NewsService(db_session=MagicMock(), redis_client=None)
        service._providers = [provider]
        service._resolve_asset = AsyncMock(return_value=None)
        service._remember_provider_mapping = AsyncMock()

        await service.get_news("ZZZZ")

        assert "remember_mapping" not in provider.calls[0]
        service._remember_provider_mapping.assert_not_awaited()

    async def test_a_mapping_stored_under_the_provider_name_is_read_too(self, lvmh_session):
        session = lvmh_session
        _add_mapping(session, "searching", "https://search.example/quote/OLD", LVMH_PARIS)
        provider = _SearchingProvider()

        await self._service(session, provider).get_news("MC.PA")

        assert provider.calls[0]["provider_url"] == "https://search.example/quote/OLD"


class TestNewsServiceZoneBourseMapping:
    async def test_the_share_page_is_searched_once_then_read_from_the_mapping(
        self, fake_network, lvmh_session
    ):
        from news.news_service import NewsService
        from news.providers.zonebourse_news import ZoneBourseNewsProvider

        session = lvmh_session
        fake_network.post(ZB_SEARCH, _zb_search("/cours/action/LVMH-4669/"))
        fake_network.get(ZB_LVMH + "actualite/", _gf_ok(_gf_fixture("zonebourse_lvmh_news.html")))
        service = NewsService(db_session=_database(session), redis_client=None)
        service._providers = [ZoneBourseNewsProvider()]
        service._upsert_articles = AsyncMock(return_value=0)

        first = await service.get_news("MC.PA")
        second = await service.get_news("MC.PA", force_refresh=True)

        [row] = _stored(session, "ZoneBourse")
        assert (row.provider_name, row.asset_listing_id) == ("ZoneBourse", LVMH_PARIS)
        assert row.provider_url == ZB_LVMH and row.source == "isin_search"
        assert first.count == second.count == 8
        assert fake_network.calls(ZB_SEARCH) == 1
        assert fake_network.calls("/actualite/") == 2


class TestNewsServiceBoursoramaMapping:
    async def test_each_listing_stores_and_reads_its_own_page(self, fake_network, lvmh_session):
        from news.news_service import NewsService
        from news.providers.boursorama_news import BoursoramaNewsProvider

        session = lvmh_session
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS, _gf_ok(_gf_fixture("boursorama_lvmh_news.html")))
        service = NewsService(db_session=_database(session), redis_client=None)
        service._providers = [BoursoramaNewsProvider()]
        service._upsert_articles = AsyncMock(return_value=0)

        await service.get_news("MC.PA")
        await service.get_news("MOH.DE")
        await service.get_news("MC.PA", force_refresh=True)
        await service.get_news("MOH.DE", force_refresh=True)

        rows = _stored(session, "Boursorama")
        assert {(r.asset_listing_id, r.provider_url) for r in rows} == {
            (LVMH_PARIS, "https://www.boursorama.com/cours/1rPMC/"),
            (LVMH_XETRA, "https://www.boursorama.com/cours/1zMOH/"),
        }
        assert fake_network.calls(BO_SEARCH) == 2
        assert fake_network.urls(BO_NEWS) == [
            BO_NEWS + "1rPMC/",
            BO_NEWS + "1zMOH/",
            BO_NEWS + "1rPMC/",
            BO_NEWS + "1zMOH/",
        ]


class TestNewsServiceInvestingMapping:
    async def test_the_investing_mapping_of_the_fundamentals_is_read(self, fake_network, news_env):
        """The "Investing" mapping of /fundamental is the one of investing_com."""
        from news.news_service import NewsService
        from news.providers.investing_news import InvestingComNewsProvider

        news_env.setenv("NEWS_PROVIDERS", "investing_com")  # proxy-only by default

        fake_network.get(IN_AAPL_NEWS, _gf_ok(_gf_fixture("investing_aapl_news.html")))
        service = NewsService(db_session=MagicMock(), redis_client=None)
        service._providers = [InvestingComNewsProvider()]
        service._resolve_asset = AsyncMock(return_value=MagicMock(id=7, isin="US0378331005"))
        service._resolve_listing = AsyncMock(return_value=(70, "NMS"))
        service._get_provider_mappings = AsyncMock(
            return_value={
                "investing": {"url": "https://www.investing.com/equities/apple-computer-inc"}
            }
        )
        service._upsert_articles = AsyncMock(return_value=0)
        service._remember_provider_mapping = AsyncMock()

        result = await service.get_news("AAPL")

        assert result.count == 3 and result.providers == ["investing_com"]
        assert fake_network.urls() == [IN_AAPL_NEWS]
        service._remember_provider_mapping.assert_not_awaited()

    async def test_the_page_found_is_stored_as_the_investing_mapping(
        self, fake_network, lvmh_session, news_env
    ):
        from news.news_service import NewsService
        from news.providers.investing_news import InvestingComNewsProvider

        news_env.setenv("NEWS_PROVIDERS", "investing_com")  # proxy-only by default

        session = lvmh_session
        _in_search_misses_then(fake_network, "search/investing_lvmh_isin.json")
        fake_network.get(IN_LVMH + "-news", _gf_ok(_gf_fixture("investing_aapl_news.html")))
        service = NewsService(db_session=_database(session), redis_client=None)
        service._providers = [InvestingComNewsProvider()]
        service._upsert_articles = AsyncMock(return_value=0)

        await service.get_news("MC.PA")
        await service.get_news("MC.PA", force_refresh=True)

        [row] = _stored(session, "Investing")
        assert (row.provider_name, row.asset_listing_id, row.provider_url) == (
            "Investing",
            LVMH_PARIS,
            IN_LVMH,
        )
        assert fake_network.calls(IN_PD) == 1
        assert fake_network.calls(IN_LVMH + "-news") == 2


class TestNewsServiceRefusedPages:
    async def test_a_refused_news_page_writes_no_mapping_and_is_searched_again(
        self, fake_network, lvmh_session
    ):
        from news.news_service import NewsService
        from news.providers.boursorama_news import BoursoramaNewsProvider

        session = lvmh_session
        fake_network.get(BO_SEARCH, _gf_ok(_gf_fixture("search/boursorama_lvmh_isin.html")))
        fake_network.get(BO_NEWS + "1rPMC/", httpx.Response(500, text=""))
        service = NewsService(db_session=_database(session), redis_client=None)
        service._providers = [BoursoramaNewsProvider()]
        service._upsert_articles = AsyncMock(return_value=0)

        first = await service.get_news("MC.PA")
        second = await service.get_news("MC.PA", force_refresh=True)

        assert first.count == second.count == 0
        assert _stored(session, "Boursorama") == []
        assert fake_network.calls(BO_SEARCH) == 2


# ── MarketWatchNewsProvider ───────────────────────────────────────────────────

# Reduced from the page https://www.marketwatch.com/investing/stock/aapl: the stories are
# ``div.element--article`` carrying their time in milliseconds (UTC) in ``data-timestamp``.
SAMPLE_HTML_MARKETWATCH = """
<div class="collection__elements">
  <div class="element element--article" data-timestamp="1764538980000">
    <div class="article__content">
      <h3 class="article__headline"><a class="link" href="/story/apple-stock-rises-123">
        Apple stock rises after results</a></h3>
      <div class="article__details">
        <span class="article__author">by Barron's</span>
        <span class="article__timestamp" data-est="2025-11-30T16:43:00">Nov. 30, 2025</span>
      </div>
    </div>
  </div>
  <div class="element element--article" data-timestamp="1764542000000">
    <div class="article__content">
      <h3 class="article__headline"><a class="link" href="https://www.marketwatch.com/story/b-2">
        Another look at Apple shares</a></h3>
      <div class="article__details">
        <span class="article__provider">on GuruFocus.com</span>
        <span class="article__timestamp attention">38 minutes ago</span>
      </div>
    </div>
  </div>
  <div class="element element--article">
    <div class="article__content">
      <h3 class="article__headline"><a class="link" href="/story/no-timestamp-3">
        A story without a container time</a></h3>
      <span class="article__timestamp" data-est="2025-11-30T16:43:00">Nov. 30, 2025</span>
    </div>
  </div>
  <div class="element element--article"><div class="ad"></div></div>
</div>
"""


class TestMarketWatchNewsProvider:
    def _provider(self):
        from news.providers.marketwatch_news import MarketWatchNewsProvider

        return MarketWatchNewsProvider()

    def test_the_time_is_the_utc_epoch_of_the_container(self):
        items = self._provider()._parse(SAMPLE_HTML_MARKETWATCH, 20)

        assert len(items) == 3
        assert items[0].published_at == datetime.fromtimestamp(1764538980, tz=timezone.utc)
        # No data-est on a story of the last hour: the container still has its time.
        assert items[1].published_at == datetime.fromtimestamp(1764542000, tz=timezone.utc)

    def test_data_est_is_us_eastern_time_not_utc(self):
        items = self._provider()._parse(SAMPLE_HTML_MARKETWATCH, 20)

        # 16:43 in New York on 30 November (EST, UTC-5) is 21:43 UTC.
        assert items[2].published_at == datetime(2025, 11, 30, 21, 43, tzinfo=timezone.utc)

    def test_an_author_in_a_link_keeps_its_space(self):
        html = """
        <div class="element element--article" data-timestamp="1764538980000">
          <h3 class="article__headline">
            <a href="https://www.marketwatch.com/story/a-1">Apple stock rises after results</a>
          </h3>
          <span class="article__provider">on <b>Dow Jones</b></span>
          <span class="article__author">by <a href="/author/jane">Jane Doe</a></span>
        </div>
        """
        [item] = self._provider()._parse(html, 20)

        assert (item.source, item.author) == ("Dow Jones", "Jane Doe")

    def test_source_and_author_are_read_from_the_story(self):
        items = self._provider()._parse(SAMPLE_HTML_MARKETWATCH, 20)

        assert items[0].title == "Apple stock rises after results"
        assert items[0].url == "https://www.marketwatch.com/story/apple-stock-rises-123"
        assert (items[0].source, items[0].author) == ("MarketWatch", "Barron's")
        assert (items[1].source, items[1].author) == ("GuruFocus.com", None)
        assert items[1].url == "https://www.marketwatch.com/story/b-2"

    def test_the_limit_is_respected(self):
        assert len(self._provider()._parse(SAMPLE_HTML_MARKETWATCH, 1)) == 1

    @pytest.mark.parametrize(
        ("markup", "expected"),
        [
            ('<div data-timestamp="abc"></div>', None),
            ('<div data-timestamp="9' + "9" * 30 + '"></div>', None),
            ('<div><time datetime="2026-01-02T03:04:05Z"></time></div>', (2026, 1, 2, 3, 4)),
            ('<div><time datetime="2026-01-02T03:04:05"></time></div>', (2026, 1, 2, 3, 4)),
            ('<div><time datetime="soon"></time></div>', None),
            ('<div><span class="article__timestamp">2 hours ago</span></div>', None),
            ("<div></div>", None),
        ],
    )
    def test_the_fallbacks_of_the_time(self, markup, expected):
        from bs4 import BeautifulSoup

        container = BeautifulSoup(markup, "html.parser").div
        published_at = self._provider()._published_at(container)

        if expected is None:
            assert published_at is None
        else:
            assert published_at == datetime(*expected, 5, tzinfo=timezone.utc)

    def test_the_page_has_no_news_suffix(self):
        url, params = self._provider()._build_url("AAPL")
        assert (url, params) == ("https://www.marketwatch.com/investing/stock/aapl", None)

        url, params = self._provider()._build_url("AIR.PA")
        assert url == "https://www.marketwatch.com/investing/stock/air"
        assert params == {"countrycode": "fr"}

    def test_a_mapped_page_of_marketwatch_is_used_as_it_is(self):
        build = self._provider()._build_url

        url, params = build(
            "AAPL", "http://www.marketwatch.com/investing/stock/aapl?countrycode=fr"
        )
        assert url == "https://www.marketwatch.com/investing/stock/aapl?countrycode=fr"
        assert params is None
        url, _ = build("SPY", "https://www.marketwatch.com/investing/fund/spy/")
        assert url == "https://www.marketwatch.com/investing/fund/spy"
        url, _ = build("AAPL", "https://www.marketwatch.com/investing/stock/aapl/news")
        assert url == "https://www.marketwatch.com/investing/stock/aapl"

    @pytest.mark.parametrize(
        "provider_url",
        [
            "https://evil.test/investing/stock/aapl",
            "https://www.marketwatch.com.evil.test/investing/stock/aapl",
            "https://user@www.marketwatch.com/investing/stock/aapl",
            "https://www.marketwatch.com:8443/investing/stock/aapl",
            "https://www.marketwatch.com/story/apple",
            "https://www.marketwatch.com/investing/stock/aapl/other",
            "ftp://www.marketwatch.com/investing/stock/aapl",
            "https://www.marketwatch.com:bad/investing/stock/aapl",
        ],
    )
    def test_a_foreign_url_is_never_followed(self, provider_url):
        url, _ = self._provider()._build_url("AAPL", provider_url)

        assert url == "https://www.marketwatch.com/investing/stock/aapl"

    @pytest.mark.asyncio
    async def test_fetch_reads_the_page(self, fake_network):
        fake_network.get(
            "marketwatch.com/investing/stock/aapl", httpx_response(SAMPLE_HTML_MARKETWATCH)
        )

        items = await self._provider().fetch(ticker="AAPL", limit=2)

        assert len(items) == 2
        assert fake_network.urls() == ["https://www.marketwatch.com/investing/stock/aapl"]

    @pytest.mark.asyncio
    async def test_datadome_refusal_gives_an_empty_list(self, fake_network):
        fake_network.get("marketwatch.com", httpx_response("", 401))
        provider = self._provider()

        assert await provider.fetch(ticker="AAPL") == []
        assert last_refusal_status() == 401
        assert await provider.fetch() == []


def httpx_response(body: str = "", code: int = 200):
    import httpx

    return httpx.Response(code, text=body)


# ── InvestingComNewsProvider ──────────────────────────────────────────────────

SAMPLE_HTML_INVESTING = """
<div id="leftColumn">
  <article data-test="article-item">
    <a data-test="article-title-link" href="/news/stock-market-news/apple-rises-123">
      Apple rises on iPhone demand</a>
    <span data-test="news-provider-name">Reuters</span>
    <time data-test="article-publish-date" datetime="2026-11-30 16:43:00">2 hours ago</time>
  </article>
  <article data-test="article-item">
    <a data-test="article-title-link" href="/analysis/apple-outlook-456">
      Apple outlook for the new year</a>
    <a data-test="article-provider-link" href="/members/contributors/1">Investing.com</a>
    <time data-test="article-publish-date" datetime="2026-11-29T08:00:00Z">yesterday</time>
  </article>
  <article data-test="article-item">
    <a data-test="article-title-link" href="/news/no-source-789">A story without a signature</a>
  </article>
</div>
"""


class TestInvestingComNewsSessionAndSource:
    """Headers of the Investing session, refusals and contributor sources (#69)."""

    PAGE = "https://www.investing.com/equities/apple-computer-inc"

    def _provider(self):
        from news.providers.investing_news import InvestingComNewsProvider

        return InvestingComNewsProvider()

    def test_the_source_of_a_contributor_is_read(self):
        items = self._provider()._parse(SAMPLE_HTML_INVESTING, 20)

        assert [item.source for item in items] == ["Reuters", "Investing.com", "Investing.com"]
        assert items[0].url == "https://www.investing.com/news/stock-market-news/apple-rises-123"
        assert items[0].published_at == datetime(2026, 11, 30, 16, 43, tzinfo=timezone.utc)
        assert items[1].published_at == datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
        assert items[2].published_at is None

    @pytest.mark.asyncio
    async def test_the_request_has_the_headers_of_the_investing_session(self, fake_network):
        fake_network.get("apple-computer-inc-news", httpx_response(SAMPLE_HTML_INVESTING))

        items = await self._provider().fetch(ticker="AAPL", provider_url=self.PAGE)

        assert len(items) == 3
        sent = fake_network.requests[0].headers
        assert sent["sec-fetch-site"] == "none"
        assert "dnt" not in sent
        assert "cache-control" not in sent
        assert "referer" not in sent
        assert str(fake_network.requests[0].url) == self.PAGE + "-news"

    @pytest.mark.asyncio
    async def test_a_mapped_slug_gives_the_news_page(self, fake_network):
        fake_network.get("apple-computer-inc-news", httpx_response(SAMPLE_HTML_INVESTING))

        items = await self._provider().fetch(ticker="AAPL", provider_ticker="apple-computer-inc")

        assert len(items) == 3

    @pytest.mark.asyncio
    async def test_cloudflare_refusal_gives_an_empty_list(self, fake_network):
        fake_network.get("investing.com", httpx_response("", 403))
        provider = self._provider()

        assert await provider.fetch(ticker="AAPL", provider_url=self.PAGE) == []
        assert last_refusal_status() == 403

    @pytest.mark.asyncio
    async def test_a_challenge_page_gives_an_empty_list(self, fake_network):
        fake_network.get("investing.com", httpx_response("<title>Just a moment...</title>"))

        assert await self._provider().fetch(ticker="AAPL", provider_url=self.PAGE) == []


# ── NewsService: NEWS_PROVIDERS, proxy-only providers, pauses ─────────────────

SETTING_NAMES = ("NEWS_PROVIDERS", "FONREX_PROXY_URL", "FONREX_PROXY_PROVIDERS")
PROXY_ONLY = {"marketwatch", "investing_com"}


@pytest.fixture
def news_env(monkeypatch):
    """No proxy, no NEWS_PROVIDERS, and no pause or log left by another test."""
    import news.news_service as module

    for name in SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)
    module._PAUSES.reset()
    monkeypatch.setattr(module, "_proxy_only_logged", False)
    yield monkeypatch
    module._PAUSES.reset()


def _service_with_fakes(refusal=None):
    """A NewsService whose providers return nothing; ``refusal`` makes them look refused."""
    from news.news_service import NewsService

    service = NewsService(db_session=MagicMock(), redis_client=None)
    for provider in service._providers:

        async def fetch(*, _provider=provider, **kwargs):
            if refusal is not None and _provider.name == "marketwatch":
                note_refusal(refusal)
            return []

        provider.fetch = AsyncMock(side_effect=fetch)
    return service


def _called(service) -> set:
    return {p.name for p in service._providers if p.fetch.await_count}


class TestNewsServiceProviderSelection:
    @pytest.mark.asyncio
    async def test_by_default_proxy_only_providers_are_not_called(self, news_env, caplog):
        service = _service_with_fakes()

        with caplog.at_level(logging.INFO, logger="news.news_service"):
            await service._fetch_from_all_providers("AAPL", {}, 10)
            await service._fetch_from_all_providers("AAPL", {}, 10)

        assert _called(service) == {p.name for p in service._providers} - PROXY_ONLY
        messages = [r.getMessage() for r in caplog.records if "proxy-only" in r.getMessage()]
        assert len(messages) == 1
        assert "investing_com, marketwatch" in messages[0]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_a_proxy_for_everyone_enables_them(self, news_env):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        service = _service_with_fakes()

        await service._fetch_from_all_providers("AAPL", {}, 10)

        assert _called(service) == {p.name for p in service._providers}

    @pytest.mark.asyncio
    async def test_a_proxy_for_some_providers_enables_those_only(self, news_env):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        news_env.setenv("FONREX_PROXY_PROVIDERS", "Marketwatch")
        service = _service_with_fakes()

        await service._fetch_from_all_providers("AAPL", {}, 10)

        assert "marketwatch" in _called(service)
        assert "investing_com" not in _called(service)

    @pytest.mark.asyncio
    async def test_the_name_of_the_fundamentals_provider_covers_the_news_provider(self, news_env):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        news_env.setenv("FONREX_PROXY_PROVIDERS", "Investing")
        service = _service_with_fakes()

        await service._fetch_from_all_providers("AAPL", {}, 10)

        assert "investing_com" in _called(service)
        assert "marketwatch" not in _called(service)

    @pytest.mark.asyncio
    async def test_news_providers_chooses_the_providers(self, news_env):
        news_env.setenv("NEWS_PROVIDERS", "yfinance,zonebourse")
        service = _service_with_fakes()

        assert [p.name for p in service._providers] == ["yfinance", "zonebourse"]
        await service._fetch_from_all_providers("AAPL", {}, 10)
        assert _called(service) == {"yfinance", "zonebourse"}

    @pytest.mark.asyncio
    async def test_a_named_proxy_only_provider_is_called_without_a_proxy(self, news_env):
        news_env.setenv("NEWS_PROVIDERS", "Yahoo,MSN,Investing,marketwatch")
        service = _service_with_fakes()

        await service._fetch_from_all_providers("AAPL", {}, 10)

        assert _called(service) == {"yfinance", "msn_finance", "investing_com", "marketwatch"}

    def test_an_invalid_news_providers_keeps_every_provider(self, news_env, caplog):
        news_env.setenv("NEWS_PROVIDERS", "invalid_name")

        with caplog.at_level(logging.WARNING, logger="settings"):
            service = _service_with_fakes()

        assert len(service._providers) == 7
        assert "invalid_name" in caplog.text

    @pytest.mark.asyncio
    async def test_the_dedup_threshold_follows_the_environment(self, news_env):
        items = [
            _make_raw_item("Apple posts record profit", "https://a.test/1", "p"),
            _make_raw_item("Apple posts record profits", "https://a.test/2", "p"),
        ]
        assert len(_service_with_fakes()._deduplicate(items)) == 1

        news_env.setenv("NEWS_DEDUP_SIMILARITY", "1")
        assert len(_service_with_fakes()._deduplicate(items)) == 2

    def test_an_invalid_dedup_threshold_warns_once_when_the_service_starts(
        self, news_env, caplog
    ):
        news_env.setenv("NEWS_DEDUP_SIMILARITY", "often")
        items = [
            _make_raw_item("Apple posts record profit", "https://a.test/1", "p"),
            _make_raw_item("Apple posts record profits", "https://a.test/2", "p"),
        ]

        with caplog.at_level(logging.WARNING, logger="settings"):
            service = _service_with_fakes()
            for _ in range(3):
                assert len(service._deduplicate(items)) == 1  # the default, 0.85

        assert sum("NEWS_DEDUP_SIMILARITY" in r.getMessage() for r in caplog.records) == 1


class TestNewsServiceRefusedProviderPause:
    @pytest.fixture
    def clock(self, news_env):
        import news.news_service as module

        now = [1000.0]
        news_env.setattr(module, "time", MagicMock(monotonic=lambda: now[0]))
        return now

    @pytest.mark.asyncio
    async def test_a_concurrent_request_neither_hides_nor_lends_a_refusal(self, news_env):
        """Concurrent requests share the provider instances of the single NewsService."""
        import asyncio

        import news.news_service as module
        from news.news_service import NewsService

        service = NewsService(db_session=MagicMock(), redis_client=None)
        provider = next(p for p in service._providers if p.name == "marketwatch")

        async def fetch(ticker=None, **kwargs):
            if ticker == "REFUSED":
                note_refusal(403)
                await asyncio.sleep(0.02)  # still waiting when the other request ends
            else:
                await asyncio.sleep(0.01)  # answers, with no article
            return []

        provider.fetch = AsyncMock(side_effect=fetch)
        for _ in range(3):
            await asyncio.gather(
                service._safe_fetch(provider, ticker="REFUSED"),
                service._safe_fetch(provider, ticker="ANSWERED"),
            )

        # The refused request counts its refusals, the other one ends each series:
        # never three in a row, and the answered request is never counted as refused.
        assert not module._PAUSES.is_paused("marketwatch")
        assert module._PAUSES._refusals.get("marketwatch", 0) <= 1

    @pytest.mark.asyncio
    async def test_three_refusals_pause_the_provider_with_one_warning(
        self, news_env, clock, caplog
    ):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        service = _service_with_fakes(refusal=403)
        market_watch = next(p for p in service._providers if p.name == "marketwatch")

        with caplog.at_level(logging.WARNING, logger="news.news_service"):
            for _ in range(5):
                await service._fetch_from_all_providers("AAPL", {}, 10)

        # Called for the first three requests, then paused: no request, no more log.
        assert market_watch.fetch.await_count == 3
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "marketwatch refused 3 times in a row (HTTP 403)" in warnings[0]
        assert "30 minutes" in warnings[0]
        assert "FONREX_PROXY_URL" in warnings[0]

    @pytest.mark.asyncio
    async def test_the_provider_is_probed_again_after_the_pause(self, news_env, clock, caplog):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        service = _service_with_fakes(refusal=401)
        market_watch = next(p for p in service._providers if p.name == "marketwatch")
        for _ in range(3):
            await service._fetch_from_all_providers("AAPL", {}, 10)

        clock[0] += 1799
        await service._fetch_from_all_providers("AAPL", {}, 10)
        assert market_watch.fetch.await_count == 3

        clock[0] += 2
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="news.news_service"):
            await service._fetch_from_all_providers("AAPL", {}, 10)
            await service._fetch_from_all_providers("AAPL", {}, 10)
        # The probe is refused again: paused again, without a second warning.
        assert market_watch.fetch.await_count == 4
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_an_answer_resets_the_count(self, news_env, clock):
        news_env.setenv("FONREX_PROXY_URL", "http://proxy:8888")
        service = _service_with_fakes(refusal=403)
        market_watch = next(p for p in service._providers if p.name == "marketwatch")
        for _ in range(2):
            await service._fetch_from_all_providers("AAPL", {}, 10)

        async def answer(**kwargs):
            return [_make_raw_item("Apple answers", "https://a.test/1", "marketwatch")]

        market_watch.fetch = AsyncMock(side_effect=answer)
        await service._fetch_from_all_providers("AAPL", {}, 10)

        async def refuse(**kwargs):
            note_refusal(403)
            return []

        market_watch.fetch = AsyncMock(side_effect=refuse)
        for _ in range(2):
            await service._fetch_from_all_providers("AAPL", {}, 10)
        # Two refusals after the answer: not three in a row, still called.
        assert market_watch.fetch.await_count == 2
        await service._fetch_from_all_providers("AAPL", {}, 10)
        assert market_watch.fetch.await_count == 3

    @pytest.mark.asyncio
    async def test_an_empty_answer_without_refusal_is_not_a_failure(self, news_env, clock):
        service = _service_with_fakes()
        zonebourse = next(p for p in service._providers if p.name == "zonebourse")

        for _ in range(6):
            await service._fetch_from_all_providers("AAPL", {}, 10)

        assert zonebourse.fetch.await_count == 6

    @pytest.mark.asyncio
    async def test_a_crash_is_not_a_refusal(self, news_env, clock):
        service = _service_with_fakes()
        zonebourse = next(p for p in service._providers if p.name == "zonebourse")
        zonebourse.fetch = AsyncMock(side_effect=RuntimeError("crash"))

        for _ in range(5):
            await service._fetch_from_all_providers("AAPL", {}, 10)

        assert zonebourse.fetch.await_count == 5
