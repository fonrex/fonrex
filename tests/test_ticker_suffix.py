"""``AIR.PA`` is Airbus in Paris, never the ``AIR`` of another exchange.

A ticker with a Yahoo suffix used to be looked up without it when the catalogue
had no such listing, and the first ``AIR`` found was taken: ``AIR.PA`` gave the
fundamentals and the valuation of AAR Corp, listed in New York.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.assets import AssetRepository
from database.price_series import PriceSeries, resolve_price_series
from database.ticker_suffix import PLACES, TickerLookup, ticker_lookups
from models import Asset, AssetListing, Base, FundamentalsHighlights
from news.news_service import NewsService
from valuation.dcf_service import DCFService

AAR = 1
AIRBUS = 2


class TestLookups:
    def test_the_bare_symbol_is_looked_up_on_the_place_of_the_suffix(self):
        assert ticker_lookups(" air.pa ") == [
            TickerLookup("AIR.PA"),
            TickerLookup("AIR", PLACES["PA"]),
        ]

    def test_a_ticker_without_suffix_is_looked_up_as_it_is(self):
        assert ticker_lookups("AAPL") == [TickerLookup("AAPL")]

    def test_a_share_class_is_not_an_exchange(self):
        assert ticker_lookups("BRK.B") == [TickerLookup("BRK.B")]


def _catalogue(*airbus_listings):
    """AAR Corp listed as ``AIR`` in New York, and Airbus with the given listings."""
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    session.add_all(
        [
            Asset(id=AAR, ticker="AIR", name="AAR Corp", isin="US0003611052", is_active=True),
            Asset(id=AIRBUS, ticker="AIR", name="Airbus", isin="NL0000235190", is_active=True),
            AssetListing(
                id=10,
                asset_id=AAR,
                ticker="AIR",
                exchange="NYSE",
                currency="USD",
                is_primary=True,
                is_active=True,
            ),
            FundamentalsHighlights(asset_id=AAR),
        ]
    )
    for number, (exchange, currency) in enumerate(airbus_listings, start=20):
        session.add(
            AssetListing(
                id=number,
                asset_id=AIRBUS,
                ticker="AIR",
                exchange=exchange,
                currency=currency,
                is_primary=number == 20,
                is_active=True,
            )
        )
    session.commit()
    session.close()
    return engine, Session


def _resolve(Session, ticker):
    series = resolve_price_series(Session(), ticker)
    return series.asset_id if series else None


class TestPriceSeries:
    @pytest.mark.parametrize("exchange", ["XPAR", "EPA", "PA", "PAR", "xpar"])
    def test_the_listing_in_paris_is_taken_whatever_the_code_of_the_exchange(self, exchange):
        _, Session = _catalogue((exchange, "EUR"))
        assert _resolve(Session, "AIR.PA") == AIRBUS

    def test_a_listing_without_exchange_is_taken_in_the_currency_of_the_place(self):
        _, Session = _catalogue(("", "EUR"))
        assert _resolve(Session, "AIR.PA") == AIRBUS

    def test_without_a_listing_in_paris_another_company_is_not_taken(self):
        _, Session = _catalogue()
        assert _resolve(Session, "AIR.PA") is None

    def test_a_listing_on_another_european_exchange_is_not_paris(self):
        _, Session = _catalogue(("XETR", "EUR"))
        assert _resolve(Session, "AIR.PA") is None
        assert _resolve(Session, "AIR.DE") == AIRBUS

    def test_an_unknown_exchange_in_another_currency_is_not_paris(self):
        _, Session = _catalogue(("SOMEWHERE", "USD"))
        assert _resolve(Session, "AIR.PA") is None

    def test_a_ticker_without_suffix_is_not_restricted_to_a_place(self):
        _, Session = _catalogue()
        assert resolve_price_series(Session(), "AIR") == PriceSeries(asset_id=AAR, listing_id=10)


class TestAssetRepository:
    def _repository(self, *airbus_listings):
        engine, Session = _catalogue(*airbus_listings)
        return AssetRepository(engine, Session)

    def test_listings_of_another_company_are_not_found(self):
        repository = self._repository()
        assert repository.find_listings(ticker="AIR.PA") == []
        assert repository.get_asset_context(ticker="AIR.PA") is None

    def test_the_listing_in_paris_is_found(self):
        repository = self._repository(("XPAR", "EUR"))
        context = repository.get_asset_context(ticker="AIR.PA")
        assert context["details"]["isin"] == "NL0000235190"

    def test_an_instrument_known_by_its_ticker_only_must_be_listed_in_paris(self):
        engine, Session = _catalogue(("XPAR", "EUR"))
        session = Session()
        # Airbus loses its listings: only the instrument carries the ticker AIR.
        session.query(AssetListing).filter_by(asset_id=AIRBUS).update({"is_active": False})
        session.commit()
        repository = AssetRepository(engine, Session)

        asset = repository.get_asset_by_identity(ticker="AIR.PA")

        assert asset is not None and asset.id == AIRBUS


class TestValuation:
    def _asset(self, Session, ticker):
        asset = DCFService(MagicMock())._find_asset_by_ticker(Session(), ticker)
        return asset.id if asset else None

    def test_aar_corp_is_not_valued_for_airbus(self):
        _, Session = _catalogue()
        assert self._asset(Session, "AIR.PA") is None
        assert self._asset(Session, "AIR") == AAR

    def test_airbus_is_valued_from_its_listing_in_paris(self):
        _, Session = _catalogue(("XPAR", "EUR"))
        assert self._asset(Session, "AIR.PA") == AIRBUS


class TestNews:
    async def _asset(self, Session, ticker):
        session = Session()
        database = MagicMock()
        database.execute = AsyncMock(side_effect=session.execute)
        asset = await NewsService(db_session=database)._resolve_asset(ticker)
        return asset.id if asset else None

    async def test_news_of_another_company_are_not_given(self):
        _, Session = _catalogue()
        assert await self._asset(Session, "AIR.PA") is None

    async def test_news_of_the_company_in_paris(self):
        _, Session = _catalogue(("XPAR", "EUR"))
        assert await self._asset(Session, "AIR.PA") == AIRBUS

    async def _exchange(self, Session, ticker):
        session = Session()
        database = MagicMock()
        database.execute = AsyncMock(side_effect=session.execute)
        service = NewsService(db_session=database)
        asset = await service._resolve_asset(ticker)
        return await self._exchange_of(service, asset, ticker)

    @staticmethod
    async def _exchange_of(service, asset, ticker):
        """The exchange the providers receive: of the listing the ticker names, else of the asset."""
        listing = await service._resolve_listing(asset, ticker)
        return service._listing_exchange(asset, listing)

    async def test_news_providers_get_the_exchange_of_the_listing_in_paris(self):
        _, Session = _catalogue(("XPAR", "EUR"))
        assert await self._exchange(Session, "AIR.PA") == "XPAR"

    async def test_news_providers_get_the_exchange_of_the_bare_ticker(self):
        _, Session = _catalogue(("XPAR", "EUR"))
        assert await self._exchange(Session, "AIR") == "NYSE"

    async def test_without_listing_the_exchange_of_the_asset_is_given(self):
        asset = Asset(id=99, ticker="ZZZ", exchange=" NYQ ")
        _, Session = _catalogue()
        session = Session()
        database = MagicMock()
        database.execute = AsyncMock(side_effect=session.execute)
        service = NewsService(db_session=database)
        assert await self._exchange_of(service, asset, "ZZZ") == "NYQ"

    async def test_a_database_error_gives_the_exchange_of_the_asset(self):
        database = MagicMock()
        database.execute = AsyncMock(side_effect=RuntimeError("database down"))
        asset = Asset(id=99, ticker="ZZZ", exchange="NYQ")
        service = NewsService(db_session=database)
        assert await self._exchange_of(service, asset, "ZZZ") == "NYQ"


MOELIS = 10
LVMH = 20
DOLLAR_GENERAL = 30
VINCI = 31
KERNEL = 40
KERING = 41
SUNCOR = 50
SCHNEIDER = 51


def _sibling_catalogue(*, include_lvmh=True):
    """Moelis (``MC`` USD primary, ``17M`` EUR) and optionally LVMH (instrument ``MOH``, listing ``MC`` EUR)."""
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    session.add_all(
        [
            Asset(
                id=MOELIS,
                ticker="MC",
                name="Moelis & Co",
                isin="US60786M1053",
                quote_type="STOCK",
                is_active=True,
            ),
            AssetListing(
                id=15946,
                asset_id=MOELIS,
                ticker="MC",
                exchange="",
                currency="USD",
                source="csv_import",
                is_primary=True,
                is_active=True,
            ),
            AssetListing(
                id=22991,
                asset_id=MOELIS,
                ticker="17M",
                exchange="",
                currency="EUR",
                source="csv_import",
                is_primary=False,
                is_active=True,
            ),
            FundamentalsHighlights(asset_id=MOELIS),
        ]
    )
    if include_lvmh:
        session.add_all(
            [
                Asset(
                    id=LVMH,
                    ticker="MOH",
                    name="LVMH",
                    isin="FR0000121014",
                    quote_type="STOCK",
                    is_active=True,
                ),
                AssetListing(
                    id=19549,
                    asset_id=LVMH,
                    ticker="MC",
                    exchange="",
                    currency="EUR",
                    source="csv_import",
                    is_primary=False,
                    is_active=True,
                ),
                FundamentalsHighlights(asset_id=LVMH),
            ]
        )
    session.commit()
    session.close()
    return engine, Session


class TestSameListingRule:
    """The ticker and the place must match on the same listing, never across siblings."""

    async def _news_asset(self, Session, ticker):
        session = Session()
        database = MagicMock()
        database.execute = AsyncMock(side_effect=session.execute)
        asset = await NewsService(db_session=database)._resolve_asset(ticker)
        return asset.id if asset else None

    async def test_mc_pa_resolves_to_lvmh_in_every_resolver(self):
        engine, Session = _sibling_catalogue(include_lvmh=True)
        repository = AssetRepository(engine, Session)

        context = repository.get_asset_context(ticker="MC.PA")
        assert context is not None
        assert context["details"]["asset_id"] == LVMH
        assert context["details"]["isin"] == "FR0000121014"
        assert _resolve(Session, "MC.PA") == LVMH
        dcf_asset = DCFService(MagicMock())._find_asset_by_ticker(Session(), "MC.PA")
        assert dcf_asset is not None and dcf_asset.id == LVMH
        assert await self._news_asset(Session, "MC.PA") == LVMH

    async def test_without_lvmh_mc_pa_resolves_to_nothing_in_every_resolver(self):
        engine, Session = _sibling_catalogue(include_lvmh=False)
        repository = AssetRepository(engine, Session)

        assert repository.find_listings(ticker="MC.PA") == []
        assert repository.get_asset_context(ticker="MC.PA") is None
        assert _resolve(Session, "MC.PA") is None
        assert DCFService(MagicMock())._find_asset_by_ticker(Session(), "MC.PA") is None
        assert await self._news_asset(Session, "MC.PA") is None

    def test_currency_selects_the_listing_carrying_the_ticker_while_bare_ticker_keeps_moelis(self):
        engine, Session = _sibling_catalogue(include_lvmh=True)
        repository = AssetRepository(engine, Session)

        eur = repository.get_asset_context(ticker="MC", currency="EUR")
        assert eur is not None and eur["details"]["asset_id"] == LVMH
        bare = repository.get_asset_context(ticker="MC")
        assert bare is not None and bare["details"]["asset_id"] == MOELIS

    def test_find_listings_for_bare_ticker_still_includes_sibling_listings_of_the_instrument(self):
        engine, Session = _sibling_catalogue(include_lvmh=True)
        repository = AssetRepository(engine, Session)

        listings = repository.find_listings(ticker="MC")
        assert [(item.asset_id, item.ticker) for item in listings] == [
            (MOELIS, "MC"),
            (LVMH, "MC"),
            (MOELIS, "17M"),
        ]

    @pytest.mark.parametrize(
        ("ticker", "us_id", "us_isin", "sibling_ticker", "fr_id", "fr_isin", "fr_instrument_ticker"),
        [
            ("DG.PA", DOLLAR_GENERAL, "US2566771059", "7DG", VINCI, "FR0000125486", "DG"),
            ("KER.PA", KERNEL, "LU0327357389", "0KE", KERING, "FR0000121485", "PPX"),
            ("SU.PA", SUNCOR, "CA8672241079", "SM3", SCHNEIDER, "FR0000121972", "SBGSY"),
        ],
    )
    async def test_cac_stocks_are_not_beaten_by_alphabetically_earlier_eur_siblings(
        self,
        ticker,
        us_id,
        us_isin,
        sibling_ticker,
        fr_id,
        fr_isin,
        fr_instrument_ticker,
    ):
        bare = ticker.split(".")[0]
        engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        session = Session()
        session.add_all(
            [
                Asset(id=us_id, ticker=bare, isin=us_isin, quote_type="STOCK", is_active=True),
                AssetListing(
                    id=100,
                    asset_id=us_id,
                    ticker=bare,
                    exchange="",
                    currency="USD",
                    is_primary=True,
                    is_active=True,
                ),
                AssetListing(
                    id=101,
                    asset_id=us_id,
                    ticker=sibling_ticker,
                    exchange="",
                    currency="EUR",
                    is_primary=False,
                    is_active=True,
                ),
                Asset(
                    id=fr_id,
                    ticker=fr_instrument_ticker,
                    isin=fr_isin,
                    quote_type="STOCK",
                    is_active=True,
                ),
                AssetListing(
                    id=200,
                    asset_id=fr_id,
                    ticker=bare,
                    exchange="",
                    currency="EUR",
                    is_primary=False,
                    is_active=True,
                ),
            ]
        )
        session.commit()
        session.close()

        repository = AssetRepository(engine, Session)
        context = repository.get_asset_context(ticker=ticker)
        assert context is not None and context["details"]["isin"] == fr_isin
        assert _resolve(Session, ticker) == fr_id
        dcf_asset = DCFService(MagicMock())._find_asset_by_ticker(Session(), ticker)
        assert dcf_asset is not None and dcf_asset.id == fr_id
        assert await self._news_asset(Session, ticker) == fr_id
