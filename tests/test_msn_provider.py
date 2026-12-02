# -*- coding: utf-8 -*-
"""
Unit tests for MSNFinanceNewsProvider: the autosuggest, then the feed of the listing.
"""

import json
from datetime import datetime, timezone

import httpx
import pytest

from financials.providers.Msn_provider import listing_query, sec_id_from_url, select_listing
from news.providers.msn_finance_news import MSNFinanceNewsProvider

AUTOSUGGEST = "csautosuggest"
FEED = "MSN/Feed/me"


def _stock(sec_id: str, symbol: str, country: str) -> dict:
    return {"SecId": sec_id, "RT00S": symbol, "OS001Index": symbol, "RT0EC": country}


def _card(title: str, *stock_ids: str, **overrides) -> dict:
    card = {
        "id": "AA2hZoaz",
        "type": "article",
        "title": title,
        "abstract": f"About {title}",
        "url": f"https://www.msn.com/en-us/money/{title.replace(' ', '-').lower()}/ar-AA2hZoaz",
        "locale": "en-us",
        "publishedDateTime": "2026-11-22T23:35:02Z",
        "financeMetadata": {"stocks": [{"stockId": s, "score": 80000098} for s in stock_ids]},
        "images": [{"url": "https://th.bing.com/th?id=ORMS.1", "width": 1290, "height": 860}],
        "provider": {"id": "AA1xXxH", "name": "The Motley Fool"},
    }
    card.update(overrides)
    return card


def _autosuggest(*stocks: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": {"stocks": list(stocks)}})


def _feed(*cards: dict) -> httpx.Response:
    return httpx.Response(200, json={"subCards": list(cards)})


class TestListingChoice:
    def test_a_yahoo_suffix_becomes_a_bare_symbol_and_a_country(self):
        assert listing_query("AIR.PA") == ("AIR", "FR")
        assert listing_query("mc.pa") == ("MC", "FR")
        assert listing_query("AAPL") == ("AAPL", None)
        assert listing_query("BRK.B") == ("BRK.B", None)

    def test_airbus_in_paris_is_never_aar_corp_in_new_york(self):
        stocks = [_stock("a1n6z2", "AIR", "US"), _stock("ae7bur", "AIR", "FR")]

        assert select_listing(stocks, "AIR.PA")["SecId"] == "ae7bur"

    def test_a_suffix_without_a_listing_in_its_country_finds_nothing(self):
        assert select_listing([_stock("a1n6z2", "AIR", "US")], "AIR.PA") is None

    def test_a_bare_ticker_prefers_the_united_states_then_the_first_match(self):
        stocks = [_stock("ae7bur", "AIR", "FR"), _stock("a1n6z2", "AIR", "US")]
        assert select_listing(stocks, "AIR")["SecId"] == "a1n6z2"
        assert select_listing(stocks[:1], "AIR")["SecId"] == "ae7bur"

    def test_an_entry_written_as_a_json_string_is_read(self):
        stocks = [json.dumps(_stock("ae7bur", "AIR", "FR")), "{not json", 42]

        assert select_listing(stocks, "AIR.PA")["SecId"] == "ae7bur"
        assert select_listing(["{not json"], "AIR.PA") is None

    def test_another_symbol_is_never_taken(self):
        assert select_listing([_stock("aeuq7w", "MCA", "FR")], "MC.PA") is None
        assert select_listing("not a list", "MC.PA") is None

    def test_the_identifier_is_read_from_a_page_of_msn(self):
        url = "https://www.msn.com/en-us/money/stockdetails/aapl-us-stock/fi-a1mou2?id=a1mou2"
        assert sec_id_from_url(url) == "a1mou2"
        assert sec_id_from_url("https://example.com/fi-a1mou2") is None
        assert sec_id_from_url("https://www.msn.com/en-us/money") is None
        assert sec_id_from_url(None) is None


class TestFeed:
    @pytest.mark.asyncio
    async def test_the_cards_of_the_listing_become_articles(self, fake_network):
        fake_network.get(AUTOSUGGEST, _autosuggest(_stock("a1mou2", "AAPL", "US")))
        fake_network.get(FEED, _feed(_card("Apple tops Berkshire", "a1mou2", "a1otrw")))

        items = await MSNFinanceNewsProvider().fetch(ticker="AAPL")

        assert len(items) == 1
        item = items[0]
        assert item.title == "Apple tops Berkshire"
        assert item.source == "The Motley Fool"
        assert item.summary == "About Apple tops Berkshire"
        assert item.image_url == "https://th.bing.com/th?id=ORMS.1"
        assert item.language == "en"
        assert item.provider == "msn_finance"
        assert item.published_at == datetime(2026, 11, 22, 23, 35, 2, tzinfo=timezone.utc)
        feed_params = fake_network.requests[-1].url.params
        assert feed_params["entityids"] == "a1mou2"
        assert feed_params["queryType"] == "myfeed"
        assert feed_params["wrapodata"] == "false"

    @pytest.mark.asyncio
    async def test_the_autosuggest_receives_the_bare_symbol(self, fake_network):
        fake_network.get(
            AUTOSUGGEST, _autosuggest(_stock("a1n6z2", "AIR", "US"), _stock("ae7bur", "AIR", "FR"))
        )
        fake_network.get(FEED, _feed(_card("Airbus delivers", "ae7bur")))

        items = await MSNFinanceNewsProvider().fetch(ticker="AIR.PA")

        assert fake_network.requests[0].url.params["query"] == "AIR"
        assert fake_network.requests[1].url.params["entityids"] == "ae7bur"
        assert [item.title for item in items] == ["Airbus delivers"]

    @pytest.mark.asyncio
    async def test_mc_pa_asks_mc_and_takes_lvmh_in_paris(self, fake_network):
        fake_network.get(
            AUTOSUGGEST,
            _autosuggest(_stock("aeuq7w", "MCA", "FR"), _stock("ae96u2", "MC", "FR")),
        )
        fake_network.get(FEED, _feed(_card("LVMH sales", "ae96u2")))

        items = await MSNFinanceNewsProvider().fetch(ticker="MC.PA")

        assert fake_network.requests[0].url.params["query"] == "MC"
        assert fake_network.requests[1].url.params["entityids"] == "ae96u2"
        assert fake_network.requests[1].url.params["contentType"] == "article"
        assert [item.title for item in items] == ["LVMH sales"]

    @pytest.mark.asyncio
    async def test_cards_padded_by_msn_are_left_out(self, fake_network):
        fake_network.get(AUTOSUGGEST, _autosuggest(_stock("a213c7", "PODD", "US")))
        fake_network.get(
            FEED,
            _feed(
                _card("Insulet results", "a213c7"),
                _card("Markets wrap", "a1mou2"),
                _card("Consumer trends"),
                _card("Wrong shape", financeMetadata="nothing"),
            ),
        )

        items = await MSNFinanceNewsProvider().fetch(ticker="PODD")

        assert [item.title for item in items] == ["Insulet results"]

    @pytest.mark.asyncio
    async def test_a_listing_without_article_gives_an_empty_list(self, fake_network):
        fake_network.get(AUTOSUGGEST, _autosuggest(_stock("ae7bur", "AIR", "FR")))
        fake_network.get(FEED, _feed(_card("Markets wrap", "a1mou2")))

        assert await MSNFinanceNewsProvider().fetch(ticker="AIR.PA") == []

    @pytest.mark.asyncio
    async def test_a_page_of_msn_skips_the_autosuggest(self, fake_network):
        fake_network.get(FEED, _feed(_card("Apple tops Berkshire", "a1mou2")))
        url = "https://www.msn.com/en-us/money/stockdetails/aapl-us-stock/fi-a1mou2?id=a1mou2"

        items = await MSNFinanceNewsProvider().fetch(ticker="AAPL", provider_url=url, limit=1)

        assert len(items) == 1
        assert fake_network.calls(AUTOSUGGEST) == 0

    @pytest.mark.asyncio
    async def test_the_limit_is_respected(self, fake_network):
        fake_network.get(FEED, _feed(*(_card(f"Story {n}", "a1mou2") for n in range(5))))
        url = "https://www.msn.com/en-us/money/stockdetails/aapl-us-stock/fi-a1mou2"

        items = await MSNFinanceNewsProvider().fetch(ticker="AAPL", provider_url=url, limit=2)

        assert len(items) == 2

    @pytest.mark.asyncio
    async def test_the_api_key_follows_the_environment(self, fake_network, monkeypatch):
        monkeypatch.setenv("MSN_FINANCE_API_KEY", "my-key")
        fake_network.get(FEED, _feed())

        await MSNFinanceNewsProvider().fetch(
            ticker="AAPL", provider_url="https://www.msn.com/en-us/money/x/fi-a1mou2"
        )

        assert fake_network.requests[0].url.params["apikey"] == "my-key"

    @pytest.mark.asyncio
    async def test_an_isin_alone_asks_nothing(self, fake_network):
        assert await MSNFinanceNewsProvider().fetch(isin="FR0000121014") == []
        assert await MSNFinanceNewsProvider().fetch() == []
        assert fake_network.requests == []

    @pytest.mark.asyncio
    async def test_refused_services_give_an_empty_list(self, fake_network):
        fake_network.get(AUTOSUGGEST, httpx.Response(403))
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL") == []

        fake_network.routes.clear()
        fake_network.get(AUTOSUGGEST, _autosuggest(_stock("a1mou2", "AAPL", "US")))
        fake_network.get(FEED, httpx.Response(400))
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL") == []

        fake_network.routes.clear()
        fake_network.get(AUTOSUGGEST, httpx.Response(200, text="not json"))
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL") == []

        fake_network.routes.clear()
        fake_network.get(AUTOSUGGEST, _autosuggest(_stock("a1mou2", "OTHER", "US")))
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL") == []

    @pytest.mark.asyncio
    async def test_an_unexpected_feed_shape_gives_an_empty_list(self, fake_network):
        fake_network.get(FEED, httpx.Response(200, json={"subCards": "none"}))
        url = "https://www.msn.com/en-us/money/x/fi-a1mou2"
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL", provider_url=url) == []

        fake_network.routes.clear()
        fake_network.get(FEED, httpx.Response(200, text="<html>"))
        assert await MSNFinanceNewsProvider().fetch(ticker="AAPL", provider_url=url) == []


class TestCards:
    def test_a_card_without_title_or_url_is_dropped(self):
        provider = MSNFinanceNewsProvider()
        assert provider._to_item(_card("", "a1mou2"), "a1mou2") is None
        assert provider._to_item(_card("Story", "a1mou2", url=None), "a1mou2") is None
        assert provider._to_item("not a card", "a1mou2") is None

    def test_the_provider_may_be_a_plain_name(self):
        item = MSNFinanceNewsProvider()._to_item(
            _card("Story", "a1mou2", provider="Reuters"), "a1mou2"
        )
        assert item.source == "Reuters"

    def test_dates_are_read_in_utc(self):
        provider = MSNFinanceNewsProvider()
        assert provider._parse_msn_date("2026-05-16T12:00:00Z") == datetime(
            2026, 5, 16, 12, 0, tzinfo=timezone.utc
        )
        assert provider._parse_msn_date("2026-05-16T14:00:00+02:00") == datetime(
            2026, 5, 16, 12, 0, tzinfo=timezone.utc
        )
        assert provider._parse_msn_date("2026-05-16T12:00:00") == datetime(
            2026, 5, 16, 12, 0, tzinfo=timezone.utc
        )
        assert provider._parse_msn_date(None) is None
        assert provider._parse_msn_date("invalid-date") is None

    def test_the_image_is_the_first_one_with_a_url(self):
        provider = MSNFinanceNewsProvider()
        images = [{"width": 1}, "x", {"url": "https://img.com/2.jpg"}]
        assert provider._extract_image({"images": images}) == "https://img.com/2.jpg"
        assert provider._extract_image({"images": "none"}) is None
        assert provider._extract_image({}) is None

    def test_the_image_of_an_older_card_shape_is_read(self):
        provider = MSNFinanceNewsProvider()
        assert (
            provider._extract_image({"imageUrl": "https://img.com/1.jpg"})
            == "https://img.com/1.jpg"
        )
        assert provider._extract_image({"image": {"url": "https://img.com/2.jpg"}}) == (
            "https://img.com/2.jpg"
        )
        assert provider._extract_image({"thumbnail": {"imageUrl": "https://img.com/3.jpg"}}) == (
            "https://img.com/3.jpg"
        )
