#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
NewsService — gathers news from several providers.

Design:
- Every available provider is called at once (async)
- Deduplication by URL (unique key), then by similar title
- Stored in news_articles (PostgreSQL)
- Redis cache of 30 minutes per (ticker, limit)
- Graceful fallback: when a provider fails, the others carry on
- NEWS_PROVIDERS chooses the providers; the websites that refuse every direct
  connection (``requires_proxy_by_default``) are skipped without FONREX_PROXY_URL
- A provider refused (HTTP 401/403) several times in a row is paused, with one warning
"""

import asyncio
import difflib
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database.ticker_suffix import (
    homonym_order,
    listing_named,
    place_country_rank,
    ticker_lookups,
    verified_symbol_rank,
    warn_homonym_tie,
)
from financials.providers.base import clear_refusal_status, last_refusal_status
from models import Asset, AssetListing, AssetMapping, NewsArticle
from news.providers.boursorama_news import BoursoramaNewsProvider
from news.providers.google_finance_news import GoogleFinanceNewsProvider
from news.providers.investing_news import InvestingComNewsProvider
from news.providers.marketwatch_news import MarketWatchNewsProvider
from news.providers.msn_finance_news import MSNFinanceNewsProvider
from news.providers.yfinance_news import YFinanceNewsProvider
from news.providers.zonebourse_news import ZoneBourseNewsProvider
from schemas.news import NewsArticleSchema, NewsFeedResponse, NewsResponse, RawNewsItem
from settings import env_csv_subset, env_decimal, env_int

logger = logging.getLogger(__name__)

# ``language`` is ``all`` without a filter. It belongs to the key: the filter is
# applied before the articles are kept, so two languages are two answers.
REDIS_NEWS_KEY = "news:{ticker}:{limit}:{language}"
REDIS_FEED_KEY = "news:feed:{limit}:{language}"
REDIS_NEWS_TTL = env_int("NEWS_CACHE_TTL", 1800, minimum=1)

# NEWS_PROVIDERS: comma-separated names of the providers to call (empty: all of them).
NEWS_PROVIDERS_ENV_VAR = "NEWS_PROVIDERS"
NEWS_PROVIDER_NAMES = (
    "yfinance",
    "google_finance",
    "zonebourse",
    "boursorama",
    "investing_com",
    "marketwatch",
    "msn_finance",
)
# The names of the fundamentals providers of the same sites are accepted too.
NEWS_PROVIDER_ALIASES = {
    "yahoo": "yfinance",
    "yahoofinance": "yfinance",
    "googlefinance": "google_finance",
    "investing": "investing_com",
    "msn": "msn_finance",
}

# A provider refused (HTTP 401/403) this many times in a row is paused.
PROVIDER_REFUSAL_LIMIT = 3
NEWS_PROVIDER_COOLDOWN_SECONDS = 1800

# Page found by a provider's own search: (canonical page URL, "isin_search" | "ticker_search").
ResolvedPage = Tuple[str, str]

_UTM_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_eid",
    "mc_cid",
}


class _ProviderPauses:
    """The providers paused after repeated refusals, kept for the whole process.

    A pause concerns the website, not one request or one ``NewsService``: the tests
    build several services, and the application may one day build one per request.
    """

    def __init__(self) -> None:
        self._refusals: Dict[str, int] = {}
        self._paused_until: Dict[str, float] = {}

    def is_paused(self, name: str) -> bool:
        until = self._paused_until.get(name)
        return until is not None and time.monotonic() < until

    def succeeded(self, name: str) -> None:
        self._refusals.pop(name, None)
        self._paused_until.pop(name, None)

    def refused(self, name: str, status: int) -> None:
        """Count a refusal; the third in a row pauses the provider, with one warning."""
        count = self._refusals.get(name, 0) + 1
        self._refusals[name] = count
        if count < PROVIDER_REFUSAL_LIMIT:
            return
        # A probe that is refused again pauses the provider again, silently.
        first_pause = name not in self._paused_until
        self._paused_until[name] = time.monotonic() + NEWS_PROVIDER_COOLDOWN_SECONDS
        if first_pause:
            logger.warning(
                "[NewsService] Provider %s refused %d times in a row (HTTP %s); pausing it "
                "for %d minutes. Configure FONREX_PROXY_URL or adjust %s to silence it "
                "permanently.",
                name,
                count,
                status,
                NEWS_PROVIDER_COOLDOWN_SECONDS // 60,
                NEWS_PROVIDERS_ENV_VAR,
            )

    def reset(self) -> None:
        self._refusals.clear()
        self._paused_until.clear()


_PAUSES = _ProviderPauses()
# The skipped proxy-only providers are announced once per process.
_proxy_only_logged = False


class NewsService:
    """Gathers financial news."""

    PROVIDERS = [
        YFinanceNewsProvider,
        GoogleFinanceNewsProvider,
        ZoneBourseNewsProvider,
        BoursoramaNewsProvider,
        InvestingComNewsProvider,
        MarketWatchNewsProvider,
        MSNFinanceNewsProvider,
    ]

    def __init__(self, db_session=None, redis_client=None, session_factory=None):
        # ``db_session`` remains supported for isolated unit tests. Production
        # uses the factory so concurrent requests never share an AsyncSession.
        self.db = db_session
        self._session_factory = session_factory
        self.redis = redis_client
        chosen = env_csv_subset(NEWS_PROVIDERS_ENV_VAR, NEWS_PROVIDER_NAMES, NEWS_PROVIDER_ALIASES)
        self._explicit = chosen is not None
        self._providers = [
            provider
            for provider in (P() for P in self.PROVIDERS)
            if chosen is None or provider.name in chosen
        ]
        # Read once, like NEWS_PROVIDERS: an invalid value warns at start-up, not per request.
        self._dedup_similarity = float(
            env_decimal("NEWS_DEDUP_SIMILARITY", "0.85", minimum="0", maximum="1")
        )

    @asynccontextmanager
    async def _session(self):
        if self._session_factory is not None:
            async with self._session_factory() as session:
                yield session
            return
        if self.db is None:
            raise RuntimeError("NewsService database session is not configured")
        yield self.db

    # ── Main entry point ─────────────────────────────────────────────────────

    async def get_news(
        self,
        ticker: str,
        limit: int = 20,
        language: Optional[str] = None,
        force_refresh: bool = False,
        asset_id: Optional[int] = None,
    ) -> NewsResponse:
        """
        The news of a ticker from every provider.
        """
        if language and language.lower() == "all":
            language = None

        cache_key = REDIS_NEWS_KEY.format(ticker=ticker, limit=limit, language=language or "all")

        # 1. Cache Redis
        if not force_refresh:
            cached = await self._get_cache(cache_key)
            if cached:
                return NewsResponse(**{**cached, "cached": True})

        # 2. Resolve the asset, the listing this ticker names and its exchange
        asset = await self._resolve_asset(ticker)
        exchange: Optional[str] = None
        listing_id: Optional[int] = None
        if asset:
            asset_id = asset_id or asset.id
            isin = asset.isin
            listing = await self._resolve_listing(asset, ticker)
            listing_id = getattr(listing, "id", None)
            exchange = self._listing_exchange(asset, listing)
        else:
            isin = None

        # 3. Mappings providers, those of this listing first
        mappings: Dict = {}
        if asset_id:
            mappings = await self._get_provider_mappings(asset_id, listing_id)

        # 4. Call every provider at once; a page a provider finds by its own search is
        # remembered for an instrument of the catalogue, so that it is not searched again.
        resolved: Optional[Dict[str, ResolvedPage]] = {} if asset_id else None
        raw_items = await self._fetch_from_all_providers(
            ticker, mappings, limit * 2, isin, exchange, resolved=resolved
        )
        if asset_id and resolved:
            for provider_name, (page_url, source) in resolved.items():
                await self._remember_provider_mapping(
                    asset_id, listing_id, provider_name, page_url, source
                )

        # 5. Filter by language when asked
        if language:
            raw_items = [i for i in raw_items if not i.language or i.language == language]

        # 6. Deduplicate
        deduped = self._deduplicate(raw_items)[:limit]

        # 7. Store
        if asset_id:
            await self._upsert_articles(deduped, asset_id, ticker)

        # 8. Build the answer
        providers_used = list({i.provider for i in deduped})
        articles = [
            NewsArticleSchema(
                title=item.title,
                url=item.url,
                summary=item.summary,
                image_url=item.image_url,
                source=item.source,
                provider=item.provider,
                author=item.author,
                published_at=item.published_at,
                related_tickers=item.related_tickers or [],
                language=item.language or "en",
            )
            for item in deduped
        ]

        response = NewsResponse(
            ticker=ticker,
            isin=isin,
            count=len(articles),
            providers=providers_used,
            cached=False,
            articles=articles,
        )

        # 9. Cache it
        await self._set_cache(cache_key, response.model_dump())

        return response

    async def get_feed(
        self,
        limit: int = 50,
        language: Optional[str] = None,
        from_date: Optional[datetime] = None,
        ticker_filter: Optional[List[str]] = None,
    ) -> NewsFeedResponse:
        """
        A global feed of the latest news stored in news_articles.
        """
        if language and language.lower() == "all":
            language = None

        query = select(NewsArticle).order_by(NewsArticle.published_at.desc())

        if language:
            query = query.where(NewsArticle.language == language)

        if from_date:
            query = query.where(NewsArticle.published_at >= from_date)

        if ticker_filter:
            # Filter on related_tickers (ARRAY @> ARRAY)
            query = query.where(
                NewsArticle.related_tickers.overlap(ticker_filter)  # type: ignore[attr-defined]
            )

        query = query.limit(limit)

        try:
            async with self._session() as db:
                result = await db.execute(query)
                rows = result.scalars().all()
        except Exception as exc:
            logger.error("[NewsService] get_feed DB error: %s", exc)
            rows = []

        articles = [NewsArticleSchema.model_validate(row) for row in rows]
        oldest = articles[-1].published_at if articles else None
        newest = articles[0].published_at if articles else None

        return NewsFeedResponse(
            count=len(articles),
            from_date=oldest,
            to_date=newest,
            articles=articles,
        )

    # ── Orchestration providers ──────────────────────────────────────────────

    async def _fetch_from_all_providers(
        self,
        ticker: str,
        mappings: Dict,
        limit: int,
        isin: Optional[str] = None,
        exchange: Optional[str] = None,
        resolved: Optional[Dict[str, ResolvedPage]] = None,
    ) -> List[RawNewsItem]:
        """
        Call every provider at once with asyncio.gather.

        A provider finds its stored mapping under ``mapping_key`` when the mappings
        name its site differently from the provider (``GoogleFinance`` for
        ``google_finance``), else under its ``name``. A provider whose page belongs
        to one place (``mapping_scope = "listing"``: Boursorama) never receives the
        mapping of another listing; the others do, as a company has the same news
        on every place.

        When ``resolved`` is given, a provider declaring ``mapping_provider_name``
        receives a ``remember_mapping(page_url, source)`` callback: the quote page it
        finds by its own search is collected there under that name, to be stored.
        """
        tasks = []
        for provider in self._active_providers():
            key = getattr(provider, "mapping_key", provider.name).lower()
            mapping_info = mappings.get(key) or mappings.get(provider.name.lower(), {})
            if (
                getattr(provider, "mapping_scope", "company") == "listing"
                and mapping_info.get("scope") == "other"
            ):
                mapping_info = {}
            extra = {}
            mapping_name = getattr(provider, "mapping_provider_name", None)
            if resolved is not None and mapping_name:
                extra["remember_mapping"] = self._collector(resolved, mapping_name)
            tasks.append(
                self._safe_fetch(
                    provider,
                    ticker=ticker,
                    isin=isin,
                    exchange=exchange,
                    provider_url=mapping_info.get("url"),
                    provider_ticker=mapping_info.get("ticker"),
                    limit=limit,
                    **extra,
                )
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: List[RawNewsItem] = []
        for result in results:
            if isinstance(result, Exception):
                logger.warning("[NewsService] Provider exception (should not happen): %s", result)
            elif isinstance(result, list):
                all_items.extend(result)

        return all_items

    @staticmethod
    def _collector(
        resolved: Dict[str, ResolvedPage], provider_name: str
    ) -> Callable[[str, str], None]:
        """The ``remember_mapping`` callback of one provider: keeps its page in ``resolved``."""

        def remember(page_url: str, source: str) -> None:
            resolved[provider_name] = (page_url, source)

        return remember

    def _active_providers(self) -> list:
        """The providers to call now.

        Without NEWS_PROVIDERS, the websites that refuse every direct connection
        (``requires_proxy_by_default``) are left out unless a proxy covers them;
        naming one in NEWS_PROVIDERS calls it without proxy. In both cases, a
        provider paused after repeated refusals is left out until its pause ends.
        """
        global _proxy_only_logged
        active = []
        skipped = []
        for provider in self._providers:
            if not self._explicit and getattr(provider, "requires_proxy_by_default", False):
                if not provider.uses_proxy():
                    skipped.append(provider.name)
                    continue
            if _PAUSES.is_paused(provider.name):
                continue
            active.append(provider)
        if skipped and not _proxy_only_logged:
            _proxy_only_logged = True
            logger.info(
                "[NewsService] Skipping proxy-only news providers without FONREX_PROXY_URL: "
                "%s (set FONREX_PROXY_URL or %s to override)",
                ", ".join(skipped),
                NEWS_PROVIDERS_ENV_VAR,
            )
        return active

    async def _safe_fetch(self, provider, **kwargs) -> List[RawNewsItem]:
        """Wrapper making sure a provider never raises.

        Each call runs in its own task (``asyncio.gather``): the refusal read after
        ``fetch`` is the one of this call, never one of a concurrent request on the
        same provider instance.
        """
        clear_refusal_status()
        try:
            items = await provider.fetch(**kwargs) or []
        except Exception as exc:
            logger.warning("[NewsService] Provider %s failed: %s", provider.name, exc)
            return []
        refusal = last_refusal_status()
        if items or refusal is None:
            _PAUSES.succeeded(provider.name)
        else:
            _PAUSES.refused(provider.name, refusal)
        return items

    # ── Deduplication ────────────────────────────────────────────────────────

    @staticmethod
    def _to_utc(dt: Optional[datetime]) -> datetime:
        """Normalise un datetime en UTC-aware. Naive → assume UTC."""
        if dt is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    def _deduplicate(self, items: List[RawNewsItem]) -> List[RawNewsItem]:
        """
        Step 1: strict deduplication by normalised URL.
        Step 2: deduplication by similar title (> 85%).
        Sorted by published_at DESC (nulls last).
        """
        # Step 1 — URL
        seen_urls: dict = {}
        for item in items:
            norm = self._normalize_url(item.url)
            if norm not in seen_urls:
                seen_urls[norm] = item

        deduped = list(seen_urls.values())

        # Step 2 — similar titles
        threshold = self._dedup_similarity
        final: List[RawNewsItem] = []
        for item in deduped:
            normalized_title = re.sub(r"[^\w\s]", "", item.title.lower())
            is_dup = False
            for i, existing in enumerate(final):
                existing_norm = re.sub(r"[^\w\s]", "", existing.title.lower())
                ratio = difflib.SequenceMatcher(None, normalized_title, existing_norm).ratio()
                if ratio >= threshold:
                    # Keep the latest (compared in UTC)
                    if self._to_utc(item.published_at) > self._to_utc(existing.published_at):
                        final[i] = item
                    is_dup = True
                    break
            if not is_dup:
                final.append(item)

        # Sort by published_at DESC, nulls last
        final.sort(
            key=lambda x: self._to_utc(x.published_at),
            reverse=True,
        )
        return final

    def _normalize_url(self, url: str) -> str:
        """
        Normalise a URL:
        - Lowercase
        - Remove UTM and tracking parameters
        - Remove fragments
        - Remove the trailing slash
        """
        try:
            parsed = urlparse(url.lower())
            qs = parse_qs(parsed.query, keep_blank_values=False)
            clean_qs = {k: v for k, v in qs.items() if k not in _UTM_PARAMS}
            clean_query = urlencode(clean_qs, doseq=True)
            normalized = urlunparse(
                (
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path.rstrip("/"),
                    "",
                    clean_query,
                    "",
                )
            )
            return normalized
        except Exception:
            return url.lower().rstrip("/")

    # ── Storage ──────────────────────────────────────────────────────────────

    async def _upsert_articles(
        self,
        items: List[RawNewsItem],
        asset_id: int,
        ticker: str,
    ) -> int:
        """
        Upsert articles into news_articles.
        ON CONFLICT (url) → updates title, summary, published_at.
        Batches of 50.
        """
        if not items:
            return 0

        total = 0
        batch_size = 50

        async with self._session() as db:
            for i in range(0, len(items), batch_size):
                batch = items[i : i + batch_size]
                rows = []
                for item in batch:
                    if not item.url:
                        continue
                    rows.append(
                        {
                            "asset_id": asset_id,
                            "title": item.title[:500],
                            "summary": item.summary,
                            "url": item.url[:1000],
                            "image_url": item.image_url,
                            "source": item.source,
                            "provider": item.provider,
                            "author": item.author,
                            "published_at": item.published_at,
                            "related_tickers": item.related_tickers or [],
                            "language": item.language or "en",
                        }
                    )

                if not rows:
                    continue

                try:
                    stmt = pg_insert(NewsArticle).values(rows)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["url"],
                        set_={
                            "title": stmt.excluded.title,
                            "summary": stmt.excluded.summary,
                            "published_at": stmt.excluded.published_at,
                        },
                    )
                    await db.execute(stmt)
                    await db.commit()
                    total += len(rows)
                except Exception as exc:
                    logger.error("[NewsService] Upsert batch error: %s", exc)
                    await db.rollback()

        return total

    # ── Cache Redis ──────────────────────────────────────────────────────────

    async def _get_cache(self, key: str) -> Optional[dict]:
        if not self.redis:
            return None
        try:
            raw = await self.redis.get(key)
            return json.loads(raw) if raw else None
        except Exception as e:
            logger.warning("[NewsCache] Read failed: %s", e)
            return None

    async def _set_cache(self, key: str, data: dict) -> None:
        if not self.redis:
            return
        try:
            await self.redis.setex(key, REDIS_NEWS_TTL, json.dumps(data, default=str))
        except Exception as e:
            logger.warning("[NewsCache] Write failed: %s", e)

    # ── Helpers ──────────────────────────────────────────────────────────────

    async def _resolve_asset(self, ticker: str) -> Optional[Asset]:
        """The Asset of a ticker, through asset_listings or assets (with a fallback for suffixes).

        Several listings can share a bare ticker (an ETF in two currencies): the
        primary listing wins, then the oldest one, so the answer never depends on
        the order PostgreSQL happens to read the rows in.
        """
        try:
            async with self._session() as db:
                for lookup in ticker_lookups(ticker):
                    if lookup.place is not None:
                        # AIR.PA: the bare AIR only when that listing carries AIR in Paris.
                        v_rank = verified_symbol_rank(ticker)
                        c_rank = place_country_rank(lookup.place)
                        stmt_place = (
                            select(Asset, v_rank, c_rank)
                            .join(AssetListing, AssetListing.asset_id == Asset.id)
                            .where(listing_named(lookup.symbol, lookup.place))
                            .where(AssetListing.is_active == True)  # noqa: E712
                            .order_by(*homonym_order(ticker, lookup.place))
                            .limit(2)
                        )
                        rows = [
                            row
                            for row in (await db.execute(stmt_place)).all()
                            if isinstance(row[0], Asset)
                        ]
                        if rows:
                            if (
                                len(rows) > 1
                                and rows[0][0].id != rows[1][0].id
                                and (rows[0][1], rows[0][2]) == (rows[1][1], rows[1][2])
                            ):
                                warn_homonym_tie(ticker, rows[0][0].isin, rows[1][0].isin)
                            return rows[0][0]
                    else:
                        stmt = (
                            select(Asset)
                            .join(AssetListing, AssetListing.asset_id == Asset.id)
                            .where(AssetListing.ticker == lookup.symbol)
                            .where(AssetListing.is_active == True)  # noqa: E712
                            .order_by(AssetListing.is_primary.desc(), AssetListing.id.asc())
                            .limit(1)
                        )
                        result = await db.execute(stmt)
                        asset = result.scalars().first()
                        if asset:
                            return asset

                    stmt2 = (
                        select(Asset)
                        .where(Asset.ticker == lookup.symbol)
                        .where(Asset.is_active == True)  # noqa: E712
                    )
                    if lookup.place is not None:
                        stmt2 = stmt2.where(
                            Asset.listings.any(listing_named(lookup.symbol, lookup.place))
                        ).order_by(place_country_rank(lookup.place), Asset.id.asc())
                    else:
                        stmt2 = stmt2.order_by(Asset.id.asc())
                    result2 = await db.execute(stmt2.limit(1))
                    asset = result2.scalars().first()
                    if asset:
                        return asset

                return None
        except Exception as exc:
            logger.warning("[NewsService] _resolve_asset(%s) error: %s", ticker, exc)
            return None

    async def _resolve_listing(self, asset: Asset, ticker: str) -> Optional[AssetListing]:
        """The active listing of the asset that the ticker names, or None.

        The listing is looked up like in ``_resolve_asset``: ``AIR.PA`` only takes
        the bare ``AIR`` listed in Paris. Between listings of the same ticker, the
        primary one wins, then the oldest one.
        """
        try:
            async with self._session() as db:
                for lookup in ticker_lookups(ticker):
                    stmt = (
                        select(AssetListing)
                        .where(AssetListing.asset_id == asset.id)
                        .where(AssetListing.is_active == True)  # noqa: E712
                    )
                    if lookup.place is not None:
                        stmt = stmt.where(listing_named(lookup.symbol, lookup.place)).order_by(
                            verified_symbol_rank(ticker),
                            AssetListing.is_primary.desc(),
                            AssetListing.id.asc(),
                        )
                    else:
                        stmt = stmt.where(AssetListing.ticker == lookup.symbol).order_by(
                            AssetListing.is_primary.desc(), AssetListing.id.asc()
                        )
                    listing = (await db.execute(stmt.limit(1))).scalars().first()
                    if isinstance(listing, AssetListing):
                        return listing
        except Exception as exc:
            logger.warning("[NewsService] _resolve_listing(%s) error: %s", ticker, exc)
        return None

    @staticmethod
    def _listing_exchange(asset: Asset, listing: Optional[AssetListing]) -> Optional[str]:
        """Exchange of the listing (``NYQ`` for IBM), else of the asset."""
        for value in (getattr(listing, "exchange", None), getattr(asset, "exchange", None)):
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    async def _get_provider_mappings(self, asset_id: int, listing_id: Optional[int] = None) -> Dict:
        """
        The active provider mappings of an asset, one per provider.
        Format: {"zonebourse": {"url": "...", "ticker": "...", "scope": "listing"}, ...}

        A mapping is bound to a listing (``asset_listing_id``) or to the whole asset
        (NULL). For each provider, the mapping of the listing the ticker names wins,
        then the one of the asset, then the one of another listing (the primary
        listing first, then the oldest mapping). The import binds every mapping to
        a listing: the news of AIR.DE still read the ZoneBourse page that the
        import attached to the Paris listing, since a company has the same news on
        every place. ``scope`` tells which: ``listing``, ``asset`` or ``other`` —
        a provider whose page belongs to one place does not read an ``other`` one.
        """
        try:
            stmt = (
                select(AssetMapping)
                .outerjoin(AssetListing, AssetListing.id == AssetMapping.asset_listing_id)
                .where(AssetMapping.asset_id == asset_id)
                .where(AssetMapping.is_active == True)  # noqa: E712
                # Within each rank below, the primary listing first, then the oldest mapping.
                .order_by(AssetListing.is_primary.desc(), AssetMapping.id.asc())
            )
            async with self._session() as db:
                result = await db.execute(stmt)
                mappings_rows = result.scalars().all()

            def rank(row: AssetMapping) -> int:
                if listing_id is not None and row.asset_listing_id == listing_id:
                    return 0
                return 1 if row.asset_listing_id is None else 2

            scopes = ("listing", "asset", "other")
            mappings: Dict = {}
            # sorted() is stable: rows of the same rank keep the order of the query.
            for row in sorted(mappings_rows, key=rank):
                mappings.setdefault(
                    row.provider_name.lower(),
                    {
                        "url": row.provider_url,
                        "ticker": row.provider_ticker,
                        "scope": scopes[rank(row)],
                    },
                )
            return mappings
        except Exception as exc:
            logger.warning("[NewsService] _get_provider_mappings(%d) error: %s", asset_id, exc)
            return {}

    async def _remember_provider_mapping(
        self,
        asset_id: int,
        listing_id: Optional[int],
        provider_name: str,
        page_url: str,
        source: str,
    ) -> None:
        """Store the quote page a provider found by its search, for the listing asked.

        One row per (listing, provider) — the ``uq_asset_listing_provider`` constraint —
        or per (asset, provider) without listing — ``uq_asset_mappings_asset_provider``;
        an existing row is updated, never doubled. Two requests can both find no row:
        the one whose insert is refused reads the row of the other and updates it. A
        mapping written by hand (``source == "manual"``) is never replaced.
        ``/fundamental`` reads the same row (``AssetRepository.get_asset_context``). A
        database error is logged: the news are answered all the same.
        """
        name = provider_name.lower()
        stmt = select(AssetMapping).where(func.lower(AssetMapping.provider_name) == name)
        if listing_id is not None:
            stmt = stmt.where(AssetMapping.asset_listing_id == listing_id)
        else:
            stmt = stmt.where(AssetMapping.asset_id == asset_id).where(
                AssetMapping.asset_listing_id.is_(None)
            )
        stmt = stmt.order_by(AssetMapping.id)
        async with self._session() as db:
            # A second pass only after an insert lost the race to a concurrent request.
            for attempt in range(2):
                now = datetime.now(timezone.utc)
                try:
                    existing = (await db.execute(stmt)).scalars().first()
                    if existing is None:
                        db.add(
                            AssetMapping(
                                asset_id=asset_id,
                                asset_listing_id=listing_id,
                                provider_name=provider_name,
                                provider_url=page_url,
                                source=source,
                                confidence_score=1.0,
                                is_active=True,
                                failure_count=0,
                                last_verified_at=now,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                    elif existing.source == "manual":
                        return
                    else:
                        existing.provider_url = page_url
                        existing.source = source
                        existing.confidence_score = 1.0
                        existing.is_active = True
                        existing.failure_count = 0
                        existing.last_verified_at = now
                        existing.updated_at = now
                    await db.commit()
                except IntegrityError as exc:
                    await db.rollback()
                    if attempt == 0:
                        continue
                    self._log_unstored(provider_name, asset_id, exc)
                    return
                except SQLAlchemyError as exc:
                    await db.rollback()
                    self._log_unstored(provider_name, asset_id, exc)
                    return
                logger.info(
                    "[NewsService] %s page of asset %d stored (%s): %s",
                    provider_name,
                    asset_id,
                    source,
                    page_url,
                )
                return

    @staticmethod
    def _log_unstored(provider_name: str, asset_id: int, exc: SQLAlchemyError) -> None:
        logger.warning(
            "[NewsService] Could not store the %s page of asset %d: %s",
            provider_name,
            asset_id,
            exc,
        )

    # ── Stats ─────────────────────────────────────────────────────────────────

    async def get_stats(self) -> dict:
        """Statistics of the stored news."""
        try:
            results = {}
            async with self._session() as db:
                total_q = await db.execute(text("SELECT COUNT(*) FROM news_articles"))
                results["total_articles"] = total_q.scalar()

                provider_q = await db.execute(
                    text(
                        "SELECT provider, COUNT(*) as count "
                        "FROM news_articles GROUP BY provider ORDER BY count DESC"
                    )
                )
                results["by_provider"] = {row[0]: row[1] for row in provider_q}

                lang_q = await db.execute(
                    text(
                        "SELECT language, COUNT(*) as count "
                        "FROM news_articles GROUP BY language ORDER BY count DESC"
                    )
                )
                results["by_language"] = {row[0]: row[1] for row in lang_q}

                last_q = await db.execute(text("SELECT MAX(fetched_at) FROM news_articles"))
                results["last_fetched_at"] = last_q.scalar()

                top_q = await db.execute(
                    text(
                        "SELECT a.ticker, COUNT(n.id) as count "
                        "FROM news_articles n "
                        "JOIN assets a ON a.id = n.asset_id "
                        "GROUP BY a.ticker ORDER BY count DESC LIMIT 10"
                    )
                )
                results["top_assets"] = {row[0]: row[1] for row in top_q}

            return results
        except Exception as exc:
            logger.error("[NewsService] get_stats error: %s", exc)
            return {}
