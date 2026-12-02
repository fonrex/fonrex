"""BoursoramaProvider — the figures of a share or an ETF from its Boursorama page.

The page is found through ``/recherche/ajax`` (the ISIN first when given, the place
chosen by the Yahoo suffix of the ticker; else the ticker without its suffix, matched
on its symbol and place), or read directly from a Boursorama URL. Only the pages of
shares (``/cours/<symbol>/``) and trackers (``/bourse/trackers/cours/<symbol>/``) of
``www.boursorama.com`` are read: derivatives, indices, funds and news links of the
search are never taken.
"""

import logging
import random
import re
from typing import List, Optional, Tuple
from urllib.parse import quote, urlsplit

import httpx
from selectolax.parser import HTMLParser

from financials.models import FinancialMetrics
from financials.numbers import parse_number
from financials.providers.base import BaseProvider, ProviderSession

logger = logging.getLogger(__name__)

_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}\d")
BOURSORAMA_HOSTS = frozenset({"www.boursorama.com", "boursorama.com"})
_SYMBOL = r"[A-Za-z0-9][A-Za-z0-9.\-]*"
# "/cours/1rPMC/" (share) or a tab of it ("/cours/actualites/1rPMC/").
_SHARE_PATH = re.compile(rf"^/cours/(?:(?P<tab>[a-z-]+)/)?(?P<symbol>{_SYMBOL})/?$")
_TRACKER_PATH = re.compile(rf"^/bourse/trackers/cours/(?P<symbol>{_SYMBOL})/?$")
# Tabs of a quote page: never the symbol of a share.
RESERVED_SEGMENTS = frozenset(
    {
        "actualites",
        "analyses",
        "consensus",
        "dividende",
        "historique",
        "forum",
        "societe",
        "agenda",
        "durabilite",
        "derives",
    }
)

# Yahoo suffix -> names of that place in the search results of Boursorama.
PLACES: dict[str, frozenset[str]] = {
    "PA": frozenset({"euronext paris"}),
    "AS": frozenset({"euronext amsterdam"}),
    "BR": frozenset({"euronext bruxelles", "euronext brussels"}),
    "LS": frozenset({"euronext lisbonne", "euronext lisbon"}),
    "IR": frozenset({"euronext dublin"}),
    "DE": frozenset({"xetra"}),
    "F": frozenset({"francfort", "frankfurt"}),
    "MI": frozenset({"mil", "milan"}),
    "MC": frozenset({"sibe", "madrid"}),
    "L": frozenset({"lse", "lse intl"}),
    "SW": frozenset({"swiss ebs stocks", "six swiss exchange"}),
    "TO": frozenset({"tsx"}),
    "V": frozenset({"tsx venture"}),
}
# A ticker without suffix is a United States listing for Yahoo.
US_PLACES = frozenset({"nasdaq", "nyse", "nyse arca", "nyse american", "amex"})
# Yahoo suffixes that name a place, mapped above or not (``database/ticker_suffix.py``).
_KNOWN_SUFFIXES = frozenset(PLACES) | frozenset(
    {"HE", "VI", "ST", "CO", "OL", "T", "HK", "AX", "SA", "NS", "BO", "KS", "SS", "SZ"}
)


def _ticker_and_place(ticker: str) -> Tuple[str, Optional[frozenset[str]], bool]:
    """``"AIR.PA"`` -> ``("AIR", {"euronext paris"}, True)``; ``"AIR"`` -> ``("AIR", None, False)``.

    The last value tells whether the ticker names a place. A suffix that names a place
    Boursorama is not mapped for gives no place names: nothing may be guessed there.
    A suffix that names no place (``BRK.B`` is a share class) stays in the symbol.
    """
    symbol, _, suffix = ticker.strip().upper().rpartition(".")
    if symbol and suffix in _KNOWN_SUFFIXES:
        return symbol, PLACES.get(suffix), True
    return ticker.strip().upper(), None, False


# User-Agent rotation list
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
]


class BoursoramaProvider(BaseProvider):
    """
    Asynchronous Boursorama provider using httpx and selectolax.
    """

    BASE_URL = "https://www.boursorama.com"
    SEARCH_URL = "https://www.boursorama.com/recherche/ajax?query={symbol}&searchId="

    def __init__(self, max_retries: int = 3, timeout: int = 10):
        self.max_retries = max_retries
        self.timeout = timeout

    async def get_financials(
        self,
        ticker: Optional[str] = None,
        *,
        isin: Optional[str] = None,
        provider_url: Optional[str] = None,
    ) -> Optional[FinancialMetrics]:
        """
        Financial data of a share or a tracker.

        ``ticker`` is a Yahoo ticker, an ISIN or a Boursorama URL. With both a ticker
        and ``isin``, the ISIN is searched and the listing of the place the ticker
        names is taken. A URL that is not a quote page of Boursorama is refused, never
        searched.
        Flow:
        1. Find the page (URL given, else the search)
        2. Fetch the page
        3. Parse it
        """
        identifier = (ticker or "").strip()
        isin = (isin or "").strip().upper() or None
        if identifier and _ISIN.fullmatch(identifier.upper()):
            isin = isin or identifier.upper()
            identifier = ""
        page_hint = (provider_url or "").strip() or None
        if self._looks_like_url(identifier):
            page_hint = page_hint or identifier
            identifier = ""
        async with self._session() as client:
            try:
                # 1. Find the URL of the instrument page
                if page_hint:
                    url = self.direct_url(page_hint, allow_trackers=True)
                    if not url:
                        logger.warning(f"Refused Boursorama URL: {page_hint}")
                        return None
                else:
                    url, _ = await self.resolve_page_url(
                        client, ticker=identifier or None, isin=isin
                    )
                if not url:
                    logger.warning(f"{identifier or isin} not found on Boursorama")
                    return None

                # 2. Fetch the page
                html = await self._fetch_page(client, url)
                if not html:
                    return None

                # 3. Parse the data
                metrics = self._parse_page(html, identifier or isin or url)
                if metrics:
                    metrics.provider_url = url
                return metrics

            except Exception as e:
                logger.error(f"Error for {identifier or isin or page_hint}: {e}")
                return None

    # ── Page addresses ────────────────────────────────────────────────────────

    @staticmethod
    def _looks_like_url(value: Optional[str]) -> bool:
        return bool(value) and value.startswith(("https://", "http://", "/"))

    @classmethod
    def direct_url(cls, value: Optional[str], *, allow_trackers: bool = False) -> Optional[str]:
        """The canonical quote page of a Boursorama URL or path, or ``None``.

        ``https://www.boursorama.com/cours/actualites/1rPMC/`` and ``/cours/1rPMC``
        give ``https://www.boursorama.com/cours/1rPMC/``. Only ``boursorama.com`` is
        accepted, on the default port and without credentials. Derivatives, indices,
        funds and news pages are refused; trackers only with ``allow_trackers``.
        """
        value = (value or "").strip()
        if not value or value.startswith("//"):
            return None
        if value.startswith("/"):
            path = value.split("?", 1)[0].split("#", 1)[0]
        elif value.startswith(("https://", "http://")):
            try:
                parts = urlsplit(value)
                port = parts.port
            except ValueError:
                return None
            host = (parts.hostname or "").lower()
            if host not in BOURSORAMA_HOSTS or port is not None or parts.username or parts.password:
                return None
            path = parts.path
        else:
            return None
        share = _SHARE_PATH.match(path)
        if share:
            symbol = share.group("symbol")
            if symbol.lower() in RESERVED_SEGMENTS:
                return None
            if share.group("tab") and share.group("tab") not in RESERVED_SEGMENTS:
                return None
            return f"{cls.BASE_URL}/cours/{symbol}/"
        tracker = _TRACKER_PATH.match(path)
        if tracker and allow_trackers:
            return f"{cls.BASE_URL}/bourse/trackers/cours/{tracker.group('symbol')}/"
        return None

    @classmethod
    def equity_symbol(cls, value: Optional[str]) -> Optional[str]:
        """The Boursorama symbol of a share page (``1rPMC``), or ``None``."""
        url = cls.direct_url(value)
        return url.rstrip("/").rsplit("/", 1)[-1] if url else None

    # ── Search ────────────────────────────────────────────────────────────────

    async def resolve_page_url(
        self,
        client: ProviderSession,
        *,
        ticker: Optional[str] = None,
        isin: Optional[str] = None,
        equities_only: bool = False,
    ) -> Tuple[Optional[str], Optional[str]]:
        """The quote page of the listing asked and how it was found.

        The ISIN is searched first (the ticker then chooses the place among its
        listings), then the ticker without its suffix. Returns ``(page_url,
        "isin_search" | "ticker_search")`` or ``(None, None)``. With
        ``equities_only`` only share pages are taken (trackers have no news tab).
        """
        isin = (isin or "").strip().upper() or None
        ticker = (ticker or "").strip() or None
        if ticker and self._looks_like_url(ticker):
            ticker = None
        if isin and _ISIN.fullmatch(isin):
            url = await self._search_symbol(
                client, isin, ticker=ticker, equities_only=equities_only
            )
            if url:
                return url, "isin_search"
        if ticker:
            url = await self._search_symbol(
                client, ticker, ticker=ticker, equities_only=equities_only
            )
            if url:
                return url, "ticker_search"
        return None, None

    async def _search_symbol(
        self,
        client: ProviderSession,
        query: str,
        *,
        ticker: Optional[str] = None,
        equities_only: bool = False,
    ) -> Optional[str]:
        """Search Boursorama and select the quote page of the listing asked."""
        term = query.strip().upper()
        if not _ISIN.fullmatch(term):
            term = _ticker_and_place(term)[0]
        url = self.SEARCH_URL.format(symbol=quote(term, safe=""))

        try:
            response = await self._fetch_with_retry(
                client, url, headers={"X-Requested-With": "XMLHttpRequest"}
            )
            if not response:
                return None
            return self.select_url(response.text, query, ticker=ticker, equities_only=equities_only)
        except Exception as e:
            logger.error(f"Symbol search error {query}: {e}")
            return None

    @classmethod
    def _search_rows(cls, html: str, equities_only: bool) -> List[dict]:
        """Quote pages of the search answer, in order, each once, with symbol and place."""
        rows: List[dict] = []
        seen = set()
        for link in HTMLParser(html).css("a.search__list-link"):
            url = cls.direct_url(link.attributes.get("href"), allow_trackers=not equities_only)
            if not url or url in seen:
                continue
            seen.add(url)
            labels = [
                node.text(strip=True)
                for node in link.css("span.u-color-neutral")
                if "c-source__bullet" not in (node.attributes.get("class") or "")
            ]
            place = link.css_first(".search__item-content")
            rows.append(
                {
                    "url": url,
                    "symbol": labels[1].upper() if len(labels) > 1 else "",
                    "place": " ".join(place.text().split()).lower() if place else "",
                }
            )
        return rows

    @classmethod
    def select_url(
        cls,
        html: str,
        query: str,
        *,
        ticker: Optional[str] = None,
        equities_only: bool = False,
    ) -> Optional[str]:
        """The page of the listing asked among the search results, or ``None``.

        An ISIN query lists the listings of one company: the ticker, when given,
        chooses the place (``MC.PA`` -> Euronext Paris; a bare ticker prefers a United
        States listing). A ticker query keeps the rows of its symbol only (``AIR``
        never gives ``ALAIR``), on the place of its suffix, else in the United States
        first: ``AIR`` is AAR Corp in New York, ``AIR.PA`` Airbus in Paris.
        """
        rows = cls._search_rows(html, equities_only)
        if not rows:
            return None
        wanted = query.strip().upper()
        symbol, places, suffixed = _ticker_and_place(ticker or wanted)

        if not _ISIN.fullmatch(wanted):
            rows = [row for row in rows if row["symbol"] == symbol]
        elif not ticker:
            return rows[0]["url"]

        if suffixed:
            matches = [row for row in rows if places and row["place"] in places]
            return matches[0]["url"] if matches else None
        us_rows = [row for row in rows if row["place"] in US_PLACES]
        same_symbol = [row for row in rows if row["symbol"] == symbol]
        chosen = us_rows or same_symbol or rows
        return chosen[0]["url"] if chosen else None

    async def _fetch_page(self, client: ProviderSession, url: str) -> Optional[HTMLParser]:
        """The HTML of a page."""
        response = await self._fetch_with_retry(client, url)
        if response:
            return HTMLParser(response.text)
        return None

    async def _fetch_with_retry(
        self, client: ProviderSession, url: str, headers: Optional[dict] = None
    ) -> Optional[httpx.Response]:
        """Fetch a page; retries, pauses and limits come from the shared session."""
        extra = headers or {}
        try:
            # A new User-Agent is drawn at each attempt.
            response = await client.get(
                url, headers=lambda: {"User-Agent": random.choice(USER_AGENTS), **extra}
            )
        except Exception as e:
            logger.error(f"Network error for {url}: {e}")
            return None

        if response.status_code == 200:
            return response
        logger.error(f"HTTP error {response.status_code} for {url}")
        return None

    def _parse_page(self, parser: HTMLParser, ticker: str) -> FinancialMetrics:
        """Read the data of the page with selectolax."""
        metrics = FinancialMetrics(ticker=ticker)

        # ISIN
        isin_node = parser.css_first(".c-faceplate__isin")
        if isin_node:
            isin_text = isin_node.text(strip=True).replace("ISIN :", "").strip()
            # The heading also carries the ticker: "NL0000235190 AIR".
            isin_match = re.search(r"\b[A-Z]{2}[A-Z0-9]{9}\d\b", isin_text)
            metrics.isin = isin_match.group(0) if isin_match else isin_text

        # Eligibility (PEA, SRD, etc.)
        # Selector based on the common layout: often in the header or 'c-list-info'
        metrics.eligibility = self._extract_eligibility(parser)

        # ESG score (new gauge selector, or list)
        esg_score_node = parser.css_first(".c-gauge__label")
        if not esg_score_node:
            # Try the info list
            for item in parser.css(".c-list-info__item"):
                if "Risque ESG" in item.text():
                    esg_score_node = item
                    break

        if esg_score_node:
            esg_text = esg_score_node.text(strip=True)
            if "Fermer" in esg_text:
                esg_text = esg_text.split("Fermer")[-1].strip()
            metrics.esg_score = esg_text

        # Controversy level and other key ESG data
        for node in parser.css(".o-flex-stretch"):
            label_node = node.css_first("span")
            val_node = node.css_first("strong")
            if label_node and val_node:
                label = label_node.text().lower()
                val = val_node.text(strip=True)
                if "controverse" in label:
                    metrics.esg_controversy = val
                elif "co₂" in label:
                    metrics.esg_co2 = val
                elif "positif" in label:
                    metrics.esg_positive_impact = val
                elif "négatif" in label:
                    metrics.esg_negative_impact = val

        # Valuation data (consensus table or key figures)
        # Look for the key figures table
        # Often .c-table
        self._extract_key_figures(parser, metrics)

        # Risk (ETF)
        gauge = parser.css_first(".c-gauge")
        if gauge:
            current = gauge.attributes.get("data-gauge-current-step")
            max_step = gauge.attributes.get("data-gauge-steps")
            if current and max_step:
                metrics.risk_level = f"{current}/{max_step}"

        return metrics

    def _extract_eligibility(self, parser: HTMLParser) -> List[str]:
        # Instrument page: the "Éligibilité" entry of the info list carries one badge per scheme
        # (SRD, PEA, ...).
        for item in parser.css(".c-list-info__item"):
            heading = item.css_first(".c-list-info__heading")
            if heading and "ligibilit" in heading.text():
                badges = [badge.text(strip=True) for badge in item.css(".c-link-bevel")]
                badges = list(dict.fromkeys(badge for badge in badges if badge))
                if badges:
                    return badges

        items = []
        # Fallback: look for eligibility badges (PEA, SRD, etc.) in the lists.
        # Skip navigation menus, and elements holding scripts or too
        # long to be labels.
        for node in parser.css("li"):
            if "c-navigation" in (node.attributes.get("class") or ""):
                continue
            if node.css_first("script") or node.css_first("style"):
                continue
            text = node.text(strip=True)
            if text and any(token in text for token in ["PEA", "SRD", "CTO"]):
                if len(text) < 50:
                    items.append(text)

        return list(dict.fromkeys(items))

    def _extract_text_by_label(
        self, parser: HTMLParser, label_part: str, parent_css: str = ""
    ) -> Optional[str]:
        selector = f"{parent_css} *" if parent_css else "*"
        for node in parser.css(selector):
            if node.css_first("script") or node.css_first("style"):
                continue
            text = node.text(strip=True)
            if label_part in text and len(text) < 100:
                return text
        return None

    def _extract_key_figures(self, parser: HTMLParser, metrics: FinancialMetrics):
        """
        Try to read the P/E (PER), yield (Rendement) and EPS (BNA) from the tables.
        Tables are often laid out with <thead> (years) and <tbody> (values).
        """
        # Strategy: look for the rows holding "PER", "Rendement", "BPA" (or BNA)
        for row in parser.css("tr"):
            cells = row.css("td")
            header = row.css_first("th")
            row_title = header.text(strip=True) if header else ""

            if not row_title and cells:
                # Sometimes the title is in the first td
                row_title = cells[0].text(strip=True)
                values = cells[1:]
            else:
                values = cells

            if not values:
                continue

            # Take the first value (often the current year, or the N+1 estimate)
            # For PER and Rendement, Boursorama often shows N, N+1, N+2
            # The most relevant year is usually column 0 or 1
            val_text = values[0].text(strip=True)
            val = self._clean_number(val_text)

            if "PER" in row_title or "P/E" in row_title:
                metrics.pe_ratio = val
            elif "Rendement" in row_title:
                metrics.dividend_yield = val
            elif (
                "BPA" in row_title
                or "BNA" in row_title
                or "Bénéfice net par action" in row_title
            ):
                metrics.eps = val
            elif "Résultat net" in row_title:
                metrics.net_income = val
            elif "Chiffre d'affaires" in row_title:
                metrics.revenue = val
            elif "Dividende" in row_title and not metrics.dividend_yield:
                # Gross dividend but no yield
                pass

    def _clean_number(self, text: str) -> Optional[float]:
        """A figure of the page (French format, abbreviated amounts, sign)."""
        return parse_number(text, decimal=",")
