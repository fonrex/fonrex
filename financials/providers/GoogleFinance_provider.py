import asyncio
import json
import logging
import random
import re
from typing import Optional

import httpx
from selectolax.parser import HTMLParser, Node

from financials.exchange import GOOGLE_EXCHANGES as ALL_GOOGLE_EXCHANGES
from financials.models import FinancialMetrics
from financials.numbers import parse_number
from financials.providers.base import BaseProvider, ProviderSession

logger = logging.getLogger(__name__)

# Title of the generic page served for an unknown SYMBOL:EXCHANGE.
GENERIC_TITLE = re.compile(r"<title[^>]*>\s*Google Finance\s*</title>", re.IGNORECASE)

# List of modern User-Agents for rotation
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0",
]


class GoogleFinanceProvider(BaseProvider):
    """
    Modern, asynchronous provider for Google Finance using httpx and selectolax.

    Features:
    - Async fetching with httpx
    - Fast parsing with selectolax
    - User-Agent rotation
    - Retries with exponential backoff
    - Automatic Ticker Conversion (Yahoo -> Google)
    - ISIN resolution through the search service of the site
    """

    BASE_URL = "https://www.google.com/finance"
    QUOTE_URL = "https://www.google.com/finance/quote/{ticker}"
    # Search service called by the search box of the site (RPC "XB3kn").
    SEARCH_RPC_ID = "XB3kn"
    SEARCH_URL = "https://www.google.com/finance/_/FinHubUi/data/batchexecute?rpcids=XB3kn&hl=en"
    ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    # Over-the-counter places: kept only when an ISIN has no listing on a regulated market.
    OTC_EXCHANGES = frozenset({"OTC", "OTCMKTS", "PINK"})
    # Google codes of the US exchanges, where a bare ticker such as IBM is listed.
    US_EXCHANGES = frozenset({"NYSE", "NASDAQ", "NYSEARCA", "NYSEAMERICAN", "BATS", "OTCMKTS"})

    # Yahoo suffix to Google Exchange mapping
    # Sourced from legacy ToolsBox.py and GoogleFinance.py
    GOOGLE_EXCHANGES = {
        "NYSE": "New York Stock Exchange",
        "NASDAQ": "The NASDAQ Stock Market, Inc. – NASDAQ Last Sale",
        "NYSE_CHANGE_IT": "NYSE AMEX",
        "NYSEARCA": "NYSE ARCA",
        "OTC": "FINRA OTC Bulletin Board",
        "PINK": "FINRA OTC Bulletin Board",
        "TSE": "Toronto Stock Exchange",
        "CVE": "Toronto TSX Ventures Exchange",
        "OPRA": "Option Chains",
        "LON": "London Stock Exchange",
        "FRA": "Deutsche Börse Frankfurt Stock Exchange",
        "ETR": "Deutsche Börse XETRA",
        "BIT": "Borsa Italiana Milan Stock Exchange",
        "EPA": "NYSE Euronext Paris",
        "EBR": "NYSE Euronext Brussels",
        "ELI": "NYSE Euronext Lisbon",
        "AMS": "NYSE Euronext Amsterdam",
        "BOM": "Bombay Stock Exchange Limited",
        "NSE": "National Stock Exchange of India",
        "SHA": "Shanghai Stock Exchange",
        "SHE": "Shenzhen Stock Exchange",
        "TPE": "Taiwan Stock Exchange",
        "HKG": "Hong Kong Stock Exchange",
        "TYO": "Tokyo Stock Exchange",
        "ASX": "Australian Securities Exchange",
        "NZE": "New Zealand Stock Exchange",
        "WSE": "Warsaw Stock Exchange",
        "OTCMKTS": "OTCMKTS",
        "STO": "Swiss",  # Mapped from SW in legacy
        "HEL": "Helsinki",  # Mapped from HE
        "CPH": "Copenhagen",  # Mapped from CO
        "OSL": "Oslo",  # Mapped from OL
        "VIE": "Vienna",  # Mapped from VI
        "BME": "Madrid",  # Mapped from MC
    }

    # Reverse lookup map (Legacy suffix/code -> Google Exchange Code)
    # Used for direct mapping when we have "PA", "DE", etc.
    YAHOO_TO_GOOGLE_CODE = {
        "PA": "EPA",  # Paris
        "DE": "ETR",  # XETRA (Germany) - often defaults to ETR
        "AS": "AMS",  # Amsterdam
        "BR": "EBR",  # Brussels
        "MC": "BME",  # Madrid
        "L": "LON",  # London
        "VI": "VIE",  # Vienna
        "SW": "STO",  # Swiss
        "HE": "HEL",  # Helsinki
        "CO": "CPH",  # Copenhagen
        "OL": "OSL",  # Oslo
        "TO": "TSE",  # Toronto
        "HK": "HKG",  # Hong Kong
        "T": "TYO",  # Tokyo
        "MI": "BIT",  # Milan
    }

    def __init__(self, max_retries: int = 3, timeout: int = 15):
        self.max_retries = max_retries
        self.timeout = timeout

    async def get_financials(self, ticker: str) -> Optional[FinancialMetrics]:
        """
        Fetches financial data for a given ticker.
        Handles Yahoo-style tickers (e.g., AIR.PA) by converting them.
        """
        async with self._session() as client:
            try:
                # 1. Handle URL input (extract ticker)
                is_url = False
                if ticker.startswith("http"):
                    is_url = True
                    # Extract ticker from URL: .../quote/AAPL:NASDAQ -> AAPL:NASDAQ
                    # Or .../quote/AAPL:NASDAQ?window=...
                    try:
                        if "/quote/" in ticker:
                            ticker = ticker.split("/quote/")[1].split("?")[0]
                    except Exception:
                        logger.warning(f"Could not extract ticker from URL {ticker}, using as is.")

                # 2. Normalize ticker (AIR.PA -> AIR:EPA, EPA:AIR -> AIR:EPA)
                is_isin = not is_url and self._is_isin(ticker)
                if is_url and ":" in ticker:
                    # A quote URL already carries SYMBOL:EXCHANGE: it must not be swapped.
                    url_ticker = ticker
                elif is_isin:
                    # An ISIN is resolved to the SYMBOL:EXCHANGE of its main listing.
                    resolved = await self._search_by_isin(client, ticker)
                    if not resolved:
                        logger.warning(f"No Google Finance listing found for ISIN {ticker}")
                        return None
                    url_ticker = resolved
                else:
                    url_ticker = self._normalize_ticker(ticker)

                # 3. Build URL
                url = self.QUOTE_URL.format(ticker=url_ticker)

                # 3. Fetch page
                html = await self._fetch_page(client, url)

                # 4. Fallback for US Stocks (Discovery Mode)
                # If failed (None) and it's a plain ticker (no dot/colon), it might be NYSE/AMEX etc.
                if not html and not is_isin and "." not in ticker and ":" not in ticker:
                    # We defaulted to NASDAQ in get_google_ticker. Now try others.
                    # Common US prefixes/suffixes for Google Finance
                    fallbacks = ["NYSE", "NYSEAMERICAN", "NYSEARCA", "OTCMKTS"]

                    for exchange in fallbacks:
                        # logger.info(f"Retrying {ticker} with {exchange} on Google Finance...")
                        # URL format: SYMBOL:EXCHANGE (e.g. ACU:NYSEAMERICAN)
                        adhoc_token = f"{ticker}:{exchange}"
                        adhoc_url = self.QUOTE_URL.format(ticker=adhoc_token)

                        html = await self._fetch_page(client, adhoc_url)
                        if html:
                            # Found it! Update URL for the record
                            url = adhoc_url
                            logger.info(f"✅ Found {ticker} on {exchange}")
                            break

                if not html:
                    logger.error(f"Failed to fetch Google Finance page for {ticker}")
                    return None

                # 5. Parse data
                metrics = self._parse_page(html, ticker)
                if metrics:
                    metrics.provider_url = url
                    if is_isin:
                        # The listing was found from this ISIN.
                        metrics.isin = ticker.strip().upper()

                    # Fix Ticker format: User wants "HKG:0700" (Exchange:Symbol)
                    # The URL contains "SYMBOL:EXCHANGE" (e.g. 0700:HKG)
                    # We need to extract and swap.
                    try:
                        # Extract the part after /quote/
                        if "/quote/" in url:
                            token_part = url.split("/quote/")[1].split("?")[0]  # "0700:HKG"
                            if ":" in token_part:
                                # The format in the URL is SYMBOL:EXCHANGE
                                sym, exch = token_part.split(":")
                                # We return EXCHANGE:SYMBOL for consistency
                                metrics.ticker = f"{exch}:{sym}"
                            else:
                                metrics.ticker = token_part
                    except Exception as e:
                        logger.warning(f"Could not format Google ticker from URL {url}: {e}")

                return metrics

            except Exception as e:
                logger.error(f"Global error fetching {ticker} on Google Finance: {e}")
                import traceback

                logger.debug(traceback.format_exc())
                return None

    def get_google_ticker(self, symbol: str) -> str:
        """
        Resolves to Google Finance Internal Ticker format (Exchange:Symbol).
        Example: 'AIR.PA' -> 'EPA:AIR'
        """
        # 1. Check if already contains : (assuming it is formatted, but we want Exchange:Symbol)
        # If user passed "EPA:AIR", it is Exchange:Symbol.
        # If user passed "AIR:EPA", it is Symbol:Exchange.
        # Legacy google_ticker variable stored it as EXCHANGE:SYMBOL.
        if ":" in symbol:
            return symbol

        # 2. Handle Dots (Yahoo Style)
        if "." in symbol:
            parts = symbol.split(".")
            ticker_clean = parts[0]
            extension = parts[1]

            # Use mapping
            exchange_code = self.YAHOO_TO_GOOGLE_CODE.get(extension)

            if exchange_code:
                return f"{exchange_code}:{ticker_clean}"

            # Fallback for unknown extensions
            return f"{extension}:{ticker_clean}"

        # 3. Default US
        # Legacy logic calls for Exchange:Symbol
        return f"NASDAQ:{symbol}"

    def _exchange_rank(self, code: str) -> int:
        """How surely ``code`` is a Google Finance exchange code.

        2: a stock exchange of this provider (EPA, NASDAQ…); 1: another code of the
        complete list of ``financials/exchange.py`` (SWX, KRX, but also ICE, CURRENCY…);
        0: not an exchange code, so a symbol.
        """
        code = code.strip().upper()
        if code in self.GOOGLE_EXCHANGES or code in self.YAHOO_TO_GOOGLE_CODE.values():
            return 2
        return 1 if code in ALL_GOOGLE_EXCHANGES else 0

    def _normalize_ticker(self, ticker: str) -> str:
        """
        Converts inputs for URL usage: 'SYMBOL:EXCHANGE'.

        - 'ACA:EPA' (already SYMBOL:EXCHANGE) is kept as is;
        - 'EPA:ACA' (EXCHANGE:SYMBOL) is swapped to 'ACA:EPA';
        - 'ACA.PA' and plain tickers go through get_google_ticker, then are swapped.

        The side that looks more like an exchange is the exchange: 'ICE:NYSE' is kept
        (ICE is also a code of the list, but NYSE is a stock exchange). When both sides
        are exchange codes of the same rank, the input is read EXCHANGE:SYMBOL, the format
        of get_google_ticker and of the catalogue. When neither side is a known exchange
        ('AIR:XX'), nothing proves the order, so the SYMBOL:EXCHANGE input is kept, like
        'AIR.XX' gives 'AIR:XX'.
        """
        if ":" in ticker:
            left, right = (part.strip() for part in ticker.split(":", 1))
            left_rank, right_rank = self._exchange_rank(left), self._exchange_rank(right)
            if left_rank > right_rank or left_rank == right_rank > 0:
                return f"{right}:{left}"
            return f"{left}:{right}"

        # Get Exchange:Symbol (e.g. EPA:AIR), then swap to Symbol:Exchange (AIR:EPA)
        exchange, symbol = self.get_google_ticker(ticker).split(":", 1)
        return f"{symbol}:{exchange}"

    @classmethod
    def _is_isin(cls, value: str) -> bool:
        return bool(cls.ISIN_PATTERN.match(value.strip().upper()))

    async def _search_by_isin(self, client: ProviderSession, isin: str) -> Optional[str]:
        """Resolve an ISIN to the SYMBOL:EXCHANGE of its listing (e.g. 'ACA:EPA')."""
        isin = isin.strip().upper()
        return self._pick_listing(await self.search_listings(client, isin) or [], isin)

    @classmethod
    async def search_listings(cls, client: ProviderSession, query: str) -> Optional[list[dict]]:
        """Listings the search service of the site gives for a ticker or an ISIN.

        One light request (a few kB) instead of quote pages of more than a megabyte.
        None when the search is refused or fails, [] when it finds nothing.
        """
        request = json.dumps([[[cls.SEARCH_RPC_ID, json.dumps([query, None, 1]), None, "generic"]]])

        def headers() -> dict:
            return {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept-Language": "en-US,en;q=0.9",
            }

        try:
            response = await client.post(cls.SEARCH_URL, headers=headers, data={"f.req": request})
        except Exception as e:
            logger.warning(f"Network error searching {query} on Google Finance: {e}")
            return None

        if response.status_code != 200:
            logger.warning(f"Error {response.status_code} searching {query} on Google Finance")
            return None

        return cls._parse_search_listings(response.text)

    @classmethod
    def _parse_search_listings(cls, text: str) -> list[dict]:
        """Listings of a search answer: [{"symbol", "exchange", "country"}], in Google's order.

        The answer starts with the guard ``)]}\'``, then holds JSON lines (with the length
        of each chunk in between when the answer is chunked). The entry
        ``["wrb.fr", "XB3kn", "<json>", ...]`` carries the results as a JSON string, each
        result holding the quote ``[id, [SYMBOL, EXCHANGE], name, _, currency, ..., country]``.
        """
        payload = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("["):
                continue
            try:
                chunk = json.loads(line)
            except ValueError:
                continue
            for entry in chunk if isinstance(chunk, list) else []:
                if (
                    isinstance(entry, list)
                    and len(entry) > 2
                    and entry[:2] == ["wrb.fr", cls.SEARCH_RPC_ID]
                    and isinstance(entry[2], str)
                ):
                    payload = entry[2]
        if payload is None:
            return []

        try:
            results = json.loads(payload)
            results = results[0] if results else []
        except (ValueError, IndexError, TypeError):
            return []

        listings = []
        for result in results or []:
            try:
                quote = result[3]
                symbol, exchange = quote[1][0], quote[1][1]
                country = quote[9] if len(quote) > 9 else None
            except (IndexError, TypeError):
                continue
            if isinstance(symbol, str) and isinstance(exchange, str) and symbol and exchange:
                listings.append({"symbol": symbol, "exchange": exchange, "country": country})
        return listings

    @classmethod
    def _pick_listing(cls, listings: list[dict], isin: str) -> Optional[str]:
        """Choose the listing of an ISIN: a regulated market first, then the ISIN's country.

        Without a listing in the country of the ISIN (an NL ISIN listed in Paris), the
        first regulated listing in Google's order is kept.
        """
        regulated = [item for item in listings if item["exchange"].upper() not in cls.OTC_EXCHANGES]
        candidates = regulated or listings
        if not candidates:
            return None
        country = isin[:2].upper()
        chosen = next((item for item in candidates if item["country"] == country), candidates[0])
        return f"{chosen['symbol']}:{chosen['exchange']}"

    @classmethod
    def pick_us_listing(cls, listings: list[dict], symbol: str) -> Optional[str]:
        """The listing of a bare US ticker: the same symbol on a US exchange.

        A search for "IBM" also gives the depositary receipt IBM06:BKK, the German
        listing IBM:FRA and ETFs whose symbol starts with IBM: none of them is IBM.
        """
        symbol = symbol.strip().upper()
        for item in listings:
            if item["symbol"].upper() == symbol and item["exchange"].upper() in cls.US_EXCHANGES:
                return f"{item['symbol']}:{item['exchange']}"
        return None

    @staticmethod
    def is_not_found_page(html: str) -> bool:
        """Tell whether Google answered with its "no such quote" page.

        An unknown SYMBOL:EXCHANGE is answered with HTTP 200: either a search page
        ("did not match any finance results", "couldn't find any match") or the
        generic home page, whose title is just "Google Finance". A real quote page
        is titled "<Company> (<TICKER>) Stock Price & News - Google Finance".
        """
        if "match any finance results" in html or "couldn't find any match" in html:
            return True
        return bool(GENERIC_TITLE.search(html))

    async def _fetch_page(self, client: ProviderSession, url: str) -> Optional[HTMLParser]:
        """Fetches the page content and returns a parser."""
        response = await self._fetch_with_retry(client, url)
        if response and not self.is_not_found_page(response.text):
            return HTMLParser(response.text)
        return None

    async def _fetch_with_retry(
        self, client: ProviderSession, url: str
    ) -> Optional[httpx.Response]:
        """Fetch a page; retries, pauses and limits come from the shared session."""

        def headers() -> dict:
            # Called at each attempt: the User-Agent rotates between retries.
            return {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }

        try:
            # Small random delay so that successive lookups are not sent in a burst.
            await asyncio.sleep(random.uniform(0.1, 0.5))
            response = await client.get(url, headers=headers)
        except Exception as e:
            logger.warning(f"Network error fetching {url}: {e}")
            return None

        if response.status_code == 200:
            return response
        logger.warning(f"Error {response.status_code} fetching {url}")
        return None

    def _parse_page(self, parser: HTMLParser, ticker_input: str) -> FinancialMetrics:
        """Parses Google Finance HTML."""
        metrics = FinancialMetrics(ticker=ticker_input)

        try:
            # 1. Basic Info
            # Name is usually available in a specific H1 class or just the first H1
            metrics.name = self._extract_name(parser)

            # Price (usually huge font, heuristics)
            # We don't strictly need price in FinancialMetrics base (it's in StockSummary?)
            # But let's verify if we need it. FinancialMetrics inherits StandardFinancials.
            # StockSummary has price. FinancialMetrics doesn't strictly require it but good to have.
            # The price is skipped: it was not part of the requested data structure.

            # 2. Key Stats (P/E, Market Cap, Dividend Yield)
            # These are usually in a list like "P/E ratio 30.5"
            # We look for the labels.

            # P/E Ratio
            pe_node = self._find_stat_by_label(parser, "P/E ratio")
            if pe_node:
                metrics.pe_ratio = self._clean_number(pe_node)

            # Dividend Yield
            div_node = self._find_stat_by_label(parser, "Dividend yield")
            if div_node:
                metrics.dividend_yield = self._clean_number(div_node)  # Needs strict % handling?

            # Market Cap (not in StandardFinancials but commonly used)

            # 3. Financials Table (Revenue, Net Income, etc.)
            # Google Finance has a simplified financial table.
            # We search for "Financials" section headers.

            # Logic: Find text "Revenue" in a div/td, get the corresponding value.
            # Google tables: Row label is in one div, values in following columns.
            # Often structured as:
            # tr -> td (label) -> td (value 1) -> td (value 2)
            # OR div structures.

            # We'll stick to a heuristic:
            # Find a node containing "Quarter", "Annual", "Financials".

            # Let's look for "Revenue" specifically.
            self._extract_financial_row(parser, metrics)

            # The "EPS" statistic is the trailing-twelve-month figure; the financials
            # table above only holds the latest quarter.
            eps_node = self._find_stat_by_label(parser, "EPS")
            if eps_node:
                eps = self._clean_number(eps_node)
                if eps is not None:
                    metrics.eps = eps

            # 4. About / Description
            # Usually in a section "About"
            about_header = self._find_text_node(parser, "About")
            if about_header:
                # The description is usually in the sibling or parent's sibling
                pass

        except Exception as e:
            logger.error(f"Error parsing Google Finance page: {e}")

        return metrics

    @staticmethod
    def _extract_name(parser: HTMLParser) -> Optional[str]:
        """Company name of a quote page.

        The page title reads "<Company> (<TICKER>) Stock Price & News - Google Finance".
        The first <h1> of the live page is the product name ("Finance"), so it is only
        used as a fallback for simpler documents.
        """
        title = parser.css_first("title")
        if title:
            match = re.match(r"\s*(.+?)\s*\([^()]+\)\s+Stock Price", title.text())
            if match:
                return match.group(1)

        h1 = parser.css_first("h1")
        name = h1.text(strip=True) if h1 else None
        return None if name == "Finance" else name

    def _find_stat_by_label(self, parser: HTMLParser, label: str) -> Optional[str]:
        """
        Finds a statistic value by its label.
        Google Finance often puts label in one div/span and value in the next one.
        """
        for node in parser.css("div, span"):
            if node.text(strip=True) == label:
                # Use heuristics to find the value
                # 1. Helper text?
                # 2. Next sibling?
                # 3. Parent's next sibling?

                # Try next sibling
                sibling = node.next
                if sibling and sibling.text(strip=True):
                    return sibling.text(strip=True)

                # Try parent's next sibling (common in grid layouts)
                if node.parent:
                    parent_sibling = node.parent.next
                    if parent_sibling:
                        # Often the value is deep inside
                        return parent_sibling.text(strip=True)

        return None

    def _find_text_node(self, parser: HTMLParser, text: str) -> Optional[Node]:
        for node in parser.css("*"):
            if text in node.text(strip=True):
                return node
        return None

    def _extract_financial_row(self, parser: HTMLParser, metrics: FinancialMetrics):
        """
        Scans for rows like 'Revenue', 'Net Income', 'Operating Margin'.
        """
        # We iterate over all text nodes or table rows.
        # Google Finance uses a lot of divs.

        # Keywords map
        keywords = {
            "revenue": ["Revenue", "Chiffre d'affaires"],
            "net_income": ["Net income", "Résultat net"],
            "operating_income": ["Operating income", "Résultat d'exploitation"],
            "operating_margin": ["Operating margin", "Marge d'exploitation"],
            "profit_margin": ["Net profit margin", "Marge nette"],
            "eps": ["Earnings per share", "BPA"],
            "ebitda": ["EBITDA"],
        }

        # Scan all text elements that look like labels (short strings)
        for node in parser.css("div, span, td"):
            txt = node.text(strip=True)
            if not txt or len(txt) > 30:
                continue

            txt_lower = txt.lower()

            for field, triggers in keywords.items():
                for trigger in triggers:
                    if trigger.lower() == txt_lower:
                        # Found a label. Try to find the value.
                        # Usually the value is to the right in the DOM (next sibling divs)

                        # In Google Finance tables (modern), it's often:
                        # <tr><td>Label</td><td>Value</td>...</tr>
                        # or flexbox.

                        val = self._find_value_nearby(node)
                        if val is not None:
                            # Assign to metrics
                            if field == "revenue":
                                metrics.revenue = val
                            elif field == "net_income":
                                metrics.net_income = val
                            elif field == "operating_margin":
                                metrics.operating_margin = val
                            elif field == "profit_margin":
                                metrics.profit_margin = val
                            elif field == "eps":
                                metrics.eps = val
                            elif field == "ebitda":
                                metrics.ebitda = val

    def _find_value_nearby(self, label_node: Node) -> Optional[float]:
        """
        Looks for a numeric value in siblings or next elements.
        """
        # 1. Check siblings
        curr = label_node.next
        for _ in range(5):  # Check next 5 siblings
            if not curr:
                break
            txt = curr.text(strip=True)
            val = self._clean_number(txt)
            if val is not None:
                return val
            curr = curr.next

        # 2. Check Parent Siblings (if label is wrapped in a div)
        parent = label_node.parent
        if parent:
            curr = parent.next
            for _ in range(5):
                if not curr:
                    break
                # Only check text content, deeper search might be needed
                txt = curr.text(strip=True)
                val = self._clean_number(txt)
                if val is not None:
                    return val
                curr = curr.next

        return None

    def _clean_number(self, text: str) -> Optional[float]:
        """English format: "1.23B", "5.67%", "1,234.56", "€189.30"."""
        return parse_number(text, decimal=".")
