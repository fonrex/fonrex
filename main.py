import importlib
import json
import logging
import os
import time
import warnings
from contextlib import asynccontextmanager
from pathlib import Path

import redis.asyncio as redis

with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r"'HTTP_422_UNPROCESSABLE_ENTITY' is deprecated\. Use 'HTTP_422_UNPROCESSABLE_CONTENT' instead\.",
        category=DeprecationWarning,
    )
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
    from fastapi.staticfiles import StaticFiles

from auth.dependencies import (
    get_configured_api_keys,
    get_full_access_api_keys,
    get_read_only_api_keys,
    is_auth_enforced,
    require_api_key,
)
from cache.service import CacheService
from cache.technical import RedisTechnicalCache
from concurrency import run_sync
from database.lifecycle import AsyncDatabaseResources
from database.monitoring import SqlAlchemyMonitoringRepository
from database.query import QueryService
from database.service import DatabaseService
from database.technical import SqlAlchemyTechnicalRepository
from documentation import get_api_documentation
from factors.exposure import FactorExposure
from factors.store import FactorLibrary
from financials.esef_lei import LeiResolver, SqlLeiStore
from financials.esef_statements import EsefStatements
from financials.providers.sec_edgar import uses_default_contact
from financials.router import router as financials_router
from financials.sec_check import ESEF_NOT_COMPARED, SecCheck
from financials.sec_cik import SecCikResolver, SqlCikStore
from financials.sec_statements import SecStatements
from financials.service import FinancialsAggregator
from financials.statement_years_reader import StatementYears
from historical.ingestion_service import HistoricalIngestionService
from macro.cot_reports import CotReports
from macro.ecb_service import ECBService
from macro.eurostat_service import EurostatService
from macro.fred_service import FREDService
from macro.fx_rates import EcbExchangeRates
from macro.long_rates import LongRateRepository
from macro.risk_free_rates import RiskFreeRateRepository
from macro.short_rates import GNP_DEFLATOR_SERIES, OECD_LONG_SERIES, SONIA_SERIES, ShortRates
from macro.treasury_curves import TreasuryCurves
from monitoring.canary_monitor import CanaryMonitor
from monitoring.validation_layer import ValidationLayer
from news.news_service import NewsService
from realtime.connection_manager import ConnectionManager
from realtime.worker import RealtimePriceWorker
from risk.service import RiskService
from routers.admin import router as admin_router
from routers.assets import router as assets_router
from routers.calendar import router as calendar_router
from routers.cot import router as cot_router
from routers.esef import router as esef_router
from routers.factors import router as factors_router
from routers.fundamentals import router as fundamentals_router
from routers.historical import router as historical_router
from routers.macro import router as macro_router
from routers.monitoring import router as monitoring_router
from routers.news import router as news_router
from routers.openbb import router as openbb_router
from routers.ratios import router as ratios_router
from routers.realtime import router as realtime_router
from routers.risk import router as risk_router
from routers.scores import router as scores_router
from routers.sec import router as sec_router
from routers.specialized import router as specialized_router
from routers.statements import router as statements_router
from routers.technical import router as technical_router
from routers.valuation import router as valuation_router
from usage_recorder import UsageRecorder, is_logged_path, stored_ip, stored_user_agent
from valuation.dcf_service import DCFService
from valuation.estimates_reader import StoredEstimates
from valuation.fiscal_year_prices import FiscalYearPrices
from valuation.ratios_service import RatiosService

# Logging configuration
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    """Initialize and reliably release process-level application resources."""
    try:
        await startup_event(_app)
        yield
    finally:
        await shutdown_event(_app)


# Paths that answer without an API key: the middleware skips them and the OpenAPI
# document marks their operations as public.
PUBLIC_PATHS = frozenset(
    {
        "/docs",
        "/redoc",
        "/openapi.json",
        "/widgets.json",
        "/apps.json",
        "/favicon.ico",
        "/health",
        "/health/",
    }
)

app = FastAPI(
    title="FonRex API",
    version="2.0.0",
    lifespan=app_lifespan,
    # Swagger UI keeps the key entered under "Authorize" across page reloads
    swagger_ui_parameters={"persistAuthorization": True},
)


def custom_openapi():
    """Declare the API key so Swagger UI offers "Authorize" and sends the key.

    The key is checked by ``api_key_auth_middleware``, not by route dependencies, so
    FastAPI would otherwise publish no security scheme and every "Try it out" call
    would be rejected.
    """
    if app.openapi_schema:
        return app.openapi_schema
    # FastAPI's own document, so every setting passed to FastAPI(...) is kept
    schema = FastAPI.openapi(app)
    schema.setdefault("components", {})["securitySchemes"] = {
        "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-KEY"},
        "BearerAuth": {"type": "http", "scheme": "bearer"},
    }
    schema["security"] = [{"ApiKeyHeader": []}, {"BearerAuth": []}]
    for path, item in schema["paths"].items():
        if path in PUBLIC_PATHS:
            for operation in item.values():
                operation["security"] = []
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi

# CORS — restrict to OpenBB Workspace origin (configurable for Enterprise)
_openbb_origins = [
    origin.strip()
    for origin in os.environ.get("OPENBB_ALLOWED_ORIGIN", "https://pro.openbb.co").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_openbb_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files
app.mount("/static", StaticFiles(directory="static"), name="static")

# Include routers
app.include_router(financials_router)
app.include_router(admin_router)
app.include_router(news_router)
app.include_router(valuation_router)
app.include_router(technical_router)
app.include_router(historical_router)
app.include_router(assets_router)
app.include_router(calendar_router)
app.include_router(fundamentals_router)
app.include_router(specialized_router)
app.include_router(realtime_router)
app.include_router(macro_router)
app.include_router(cot_router)
app.include_router(factors_router)
app.include_router(risk_router)
app.include_router(ratios_router)
app.include_router(scores_router)
app.include_router(statements_router)
app.include_router(sec_router)
app.include_router(esef_router)

app.include_router(monitoring_router)
app.include_router(openbb_router)


@app.middleware("http")
async def api_key_auth_middleware(request: Request, call_next):
    """Enforces API key authentication on protected routes.

    Authentication is on by default; it is only skipped when explicitly disabled with
    ``FONREX_AUTH_REQUIRED=false`` and no API key is configured.

    Note: WebSocket connections (e.g. /ws/realtime/{ticker}) do not pass through HTTP
    middleware and enforce API key validation during the WebSocket handshake in their
    respective endpoint handlers.
    """
    if request.method != "OPTIONS" and is_auth_enforced():
        path = request.url.path
        if path not in PUBLIC_PATHS and not path.startswith("/static"):
            try:
                require_api_key(request)
            except HTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code,
                    content={"detail": exc.detail},
                )

    return await call_next(request)


@app.middleware("http")
async def usage_logging_middleware(request: Request, call_next):
    """Record API calls in the usage log without delaying the response.

    The entry is queued in memory; a background task writes it to the database
    (see usage_recorder.py).
    """
    start_time = time.perf_counter()
    status_code = 500
    response = None

    try:
        response = await call_next(request)
        status_code = response.status_code
    finally:
        recorder = getattr(request.app.state, "usage_recorder", None)
        path = request.url.path
        if recorder is not None and is_logged_path(path):
            try:
                recorder.record(
                    {
                        "endpoint": path[:255],
                        "method": request.method,
                        "status_code": status_code,
                        "latency_ms": int((time.perf_counter() - start_time) * 1000),
                        "api_key_id": getattr(request.state, "api_key_id", None),
                        "provider_used": getattr(request.state, "provider_used", None),
                        "cache_hit": getattr(request.state, "cache_hit", False),
                        "cost_bucket": getattr(request.state, "cost_bucket", None),
                        "ip_address": stored_ip(request.client.host if request.client else None),
                        "user_agent": stored_user_agent(request.headers.get("User-Agent")),
                    }
                )
            except Exception as e:
                logger.warning(f"Usage log skipped: {e}")

    return response


def usage_log_database(application: FastAPI):
    """Return the database service the usage log is written to, or None."""
    if getattr(application.state, "db_available", True) is False:
        return None
    return getattr(application.state, "db_service", None)


# Redis configuration
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
CACHE_TTL = int(os.environ.get("CACHE_TTL", 300))


# Providers queried for fundamentals: (public name, module, class).
PROVIDER_SPECS = (
    ("ZoneBourse", "financials.providers.ZoneBourse_provider", "ZoneBourseProvider"),
    ("GoogleFinance", "financials.providers.GoogleFinance_provider", "GoogleFinanceProvider"),
    ("Boursorama", "financials.providers.boursorama_provider", "BoursoramaProvider"),
    ("Barrons", "financials.providers.Barrons_provider", "BarronsProvider"),
    (
        "wallStreetJournal",
        "financials.providers.wallStreetJournal_provider",
        "WallStreetJournalProvider",
    ),
    ("Marketwatch", "financials.providers.Marketwatch_provider", "MarketwatchProvider"),
    ("MorningStar", "financials.providers.MorningStar_provider", "MorningStarProvider"),
    ("Investing", "financials.providers.Investing_provider", "InvestingProvider"),
    ("Gurufocus", "financials.providers.Gurufocus_provider", "GurufocusProvider"),
    ("Fortuneo", "financials.providers.Fortuneo_provider", "FortuneoProvider"),
    ("BourseDirect", "financials.providers.BourseDirect_provider", "BourseDirectProvider"),
    ("Msn", "financials.providers.Msn_provider", "MsnProvider"),
    (
        "InvestirLesEchos",
        "financials.providers.InvestirLesEchos_provider",
        "InvestirLesEchosProvider",
    ),
    ("YahooFinance", "financials.providers.yfinance_provider", "YFinanceProvider"),
)

# Specialised providers: (application state slot, public name, module, class).
SPECIALIZED_PROVIDER_SPECS = (
    ("sec_edgar_provider", "SECEdgar", "financials.providers.sec_edgar", "SECEdgarProvider"),
    ("justetf_provider", "JustETF", "financials.providers.justetf", "JustETFProvider"),
    ("openfigi_provider", "OpenFIGI", "financials.providers.openfigi", "OpenFIGIProvider"),
    ("treasury_provider", "Treasury", "financials.providers.treasury", "TreasuryProvider"),
    ("oecd_provider", "OECD", "financials.providers.oecd", "OECDProvider"),
    ("boe_provider", "BankOfEngland", "financials.providers.boe", "BankOfEnglandProvider"),
    ("fred_provider", "FRED", "financials.providers.fred", "FredCsvProvider"),
    ("cftc_provider", "CFTC", "financials.providers.cftc", "CftcProvider"),
    ("esef_provider", "ESEF", "financials.providers.esef", "EsefProvider"),
    # The quarterly income statement of a listing: a series, not the snapshot of ratios that
    # /fundamental asks every fundamentals provider for, so it is loaded and never called there.
    (
        "stockanalysis_provider",
        "StockAnalysis",
        "financials.providers.stockanalysis",
        "StockAnalysisQuarters",
    ),
    (
        "index_provider",
        "IndexConstituents",
        "financials.providers.index_constituents",
        "IndexConstituentsProvider",
    ),
)


def configure_application_state(application: FastAPI):
    """Configure provider definitions and empty runtime service slots."""
    providers = {}
    # A provider that cannot be imported is left out; the reason is kept so that
    # /health reports it instead of the provider silently disappearing.
    unavailable = {}
    for name, module_name, class_name in PROVIDER_SPECS:
        try:
            provider_class = getattr(importlib.import_module(module_name), class_name)
            providers[name] = {"type": "async", "class": provider_class}
            logger.info("✅ Provider Async %s loaded", name)
        except (ImportError, AttributeError) as exc:
            unavailable[name] = f"{type(exc).__name__}: {exc}"
            logger.warning("⚠️ Provider Async %s unavailable: %s", name, exc)

    for state_name, label, module_name, class_name in SPECIALIZED_PROVIDER_SPECS:
        try:
            provider_class = getattr(importlib.import_module(module_name), class_name)
            setattr(application.state, state_name, provider_class())
            logger.info("✅ Provider %s loaded", label)
        except (ImportError, AttributeError) as exc:
            setattr(application.state, state_name, None)
            unavailable[label] = f"{type(exc).__name__}: {exc}"
            logger.warning("⚠️ Provider %s unavailable: %s", label, exc)

    try:
        index_module = importlib.import_module("financials.providers.index_constituents")
        application.state.index_name_enum = index_module.IndexName
    except (ImportError, AttributeError):
        application.state.index_name_enum = None

    application.state.providers_unavailable = unavailable
    application.state.providers_available = providers
    application.state.ws_manager = ConnectionManager()
    application.state.db_available = None
    for state_name in (
        "async_db_resources",
        "async_session_factory",
        "query_service",
        "redis_client",
        "db_service",
        "cache_service",
        "financials_service",
        "ingestion_service",
        "technical_service",
        "realtime_worker",
        "news_service",
        "dcf_service",
        "canary_monitor",
        "canary_scheduler",
        "fred_service",
        "ecb_service",
        "eurostat_service",
        "treasury_curves",
        "cot_reports",
        "sec_statements",
        "sec_check",
        "esef_statements",
        "esef_check",
        "factor_library",
        "factor_exposure",
        "short_rates",
        "sonia_rates",
        "long_rates",
        "risk_service",
        "ratios_service",
        "validation_layer",
        "usage_recorder",
    ):
        setattr(application.state, state_name, None)
    application.state.openbb_widgets = {}
    application.state.openbb_apps = []


configure_application_state(app)


def log_authentication_mode() -> None:
    """Make the effective authentication mode visible in the startup logs."""
    if not is_auth_enforced():
        logger.warning(
            "⚠️ Authentication is DISABLED (FONREX_AUTH_REQUIRED=false): every route, "
            "including cache and database administration, is open. Never expose this instance."
        )
    elif not get_configured_api_keys():
        logger.warning(
            "🔒 Authentication is enforced but no API key is configured: protected routes "
            "will reject every request. Set FONREX_API_KEY (or FONREX_AUTH_REQUIRED=false "
            "for local-only use)."
        )
    else:
        full_access, read_only = get_full_access_api_keys(), get_read_only_api_keys()
        logger.info(
            "🔒 API key authentication enabled (%d full-access key(s), %d read-only key(s))",
            len(full_access),
            len(read_only),
        )
        if not full_access:
            logger.warning(
                "🔒 Only read-only API keys are configured: administration routes "
                "(cache, database, ingestion) cannot be called. Set FONREX_API_KEY to use them."
            )


async def startup_event(application: FastAPI):
    """Build process resources and publish them through application state."""
    log_authentication_mode()
    state = application.state
    state.async_db_resources = AsyncDatabaseResources.create()
    async_resources = state.async_db_resources

    state.query_service = QueryService(
        session_factory=async_resources.session_factory if async_resources else None,
        engine=async_resources.engine if async_resources else None,
    )
    state.db_service = await run_sync(DatabaseService)
    state.db_available = await run_sync(state.db_service.check_connection)
    if state.db_available:
        state.db_available = await run_sync(state.db_service.check_migrations)

    state.usage_recorder = UsageRecorder(lambda: usage_log_database(application))
    await state.usage_recorder.start()

    state.redis_client = redis.from_url(REDIS_URL, encoding="utf-8", decode_responses=True)
    state.cache_service = await run_sync(CacheService, redis_url=REDIS_URL, ttl=CACHE_TTL)
    state.financials_service = FinancialsAggregator(state.redis_client)
    state.ingestion_service = HistoricalIngestionService(
        state.db_service, state.query_service, state.redis_client
    )

    from technical.indicator_service import TechnicalIndicatorService

    state.technical_service = TechnicalIndicatorService(
        SqlAlchemyTechnicalRepository(state.db_service),
        RedisTechnicalCache(state.redis_client),
    )

    if async_resources:
        state.async_session_factory = async_resources.session_factory

    try:
        if async_resources:
            state.realtime_worker = RealtimePriceWorker(
                state.redis_client, async_resources.session_factory
            )
            await state.realtime_worker.start()
            logger.info("📡 RealtimePriceWorker started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — RealtimePriceWorker disabled")
    except Exception as exc:
        state.realtime_worker = None
        logger.warning("⚠️ RealtimePriceWorker not started: %s", exc)

    try:
        if async_resources:
            state.news_service = NewsService(
                redis_client=state.redis_client,
                session_factory=async_resources.session_factory,
            )
            logger.info("📰 NewsService started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — NewsService disabled")
    except Exception as exc:
        state.news_service = None
        logger.warning("⚠️ NewsService not started: %s", exc)

    try:
        state.fred_service = FREDService(state.db_service, state.redis_client)
        logger.info("📊 FREDService started")
    except Exception as exc:
        state.fred_service = None
        logger.warning("⚠️ FREDService not started: %s", exc)

    try:
        state.ecb_service = ECBService(state.db_service, state.redis_client)
        logger.info("🇪🇺 ECBService started")
    except Exception as exc:
        state.ecb_service = None
        logger.warning("⚠️ ECBService not started: %s", exc)

    try:
        if async_resources:
            state.eurostat_service = EurostatService(async_resources.session_factory)
            logger.info("🇪🇺 EurostatService started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — EurostatService disabled")
    except Exception as exc:
        state.eurostat_service = None
        logger.warning("⚠️ EurostatService not started: %s", exc)

    try:
        treasury_provider = getattr(state, "treasury_provider", None)
        if async_resources and treasury_provider is not None:
            state.treasury_curves = TreasuryCurves(
                async_resources.session_factory, treasury_provider.curve_year
            )
            if state.fred_service is not None:
                # The US risk-free rate without FRED key, or when FRED does not answer.
                state.fred_service.treasury = state.treasury_curves
            logger.info("🇺🇸 Treasury yield curves started")
        else:
            logger.warning(
                "⚠️ DATABASE_URL not set or Treasury unavailable — Treasury yield curves disabled"
            )
    except Exception as exc:
        state.treasury_curves = None
        logger.warning("⚠️ Treasury yield curves not started: %s", exc)

    try:
        cftc_provider = getattr(state, "cftc_provider", None)
        if async_resources and cftc_provider is not None:
            state.cot_reports = CotReports(
                async_resources.session_factory, cftc_provider.report_file
            )
            logger.info("📊 CFTC Commitments of Traders started")
        else:
            logger.warning(
                "⚠️ DATABASE_URL not set or CFTC unavailable — Commitments of Traders disabled"
            )
    except Exception as exc:
        state.cot_reports = None
        logger.warning("⚠️ CFTC Commitments of Traders not started: %s", exc)

    try:
        sec_provider = getattr(state, "sec_edgar_provider", None)
        if async_resources and sec_provider is not None:
            session_factory = async_resources.session_factory
            cik_resolver = SecCikResolver(SqlCikStore(session_factory), sec_provider.ticker_table)
            state.sec_statements = SecStatements(session_factory, sec_provider, cik_resolver)
            state.sec_check = SecCheck(session_factory, state.sec_statements)
            logger.info("🏛️ SEC statements started")
            if uses_default_contact():
                logger.warning(
                    "⚠️ SEC_EDGAR_EMAIL is not set to your own address: the SEC asks every "
                    "automated client to name who runs it"
                )
        else:
            logger.warning(
                "⚠️ DATABASE_URL not set or SECEdgar unavailable — SEC statements disabled"
            )
    except Exception as exc:
        state.sec_statements = None
        state.sec_check = None
        logger.warning("⚠️ SEC statements not started: %s", exc)

    try:
        esef_provider = getattr(state, "esef_provider", None)
        if async_resources and esef_provider is not None:
            session_factory = async_resources.session_factory
            lei_resolver = LeiResolver(SqlLeiStore(session_factory), esef_provider.lei_records)
            state.esef_statements = EsefStatements(session_factory, esef_provider, lei_resolver)
            state.esef_check = SecCheck(
                session_factory,
                state.esef_statements,
                filed_with="the ESEF filing",
                not_compared=ESEF_NOT_COMPARED,
            )
            logger.info("🇪🇺 ESEF filings started")
        else:
            logger.warning("⚠️ DATABASE_URL not set or ESEF unavailable — ESEF filings disabled")
    except Exception as exc:
        state.esef_statements = None
        state.esef_check = None
        logger.warning("⚠️ ESEF filings not started: %s", exc)

    try:
        if async_resources:
            state.factor_library = FactorLibrary(async_resources.session_factory)
            state.factor_exposure = FactorExposure(
                async_resources.session_factory,
                state.factor_library,
                EcbExchangeRates(async_resources.session_factory),
            )
            logger.info("📐 FactorLibrary started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — FactorLibrary disabled")
    except Exception as exc:
        state.factor_library = None
        state.factor_exposure = None
        logger.warning("⚠️ FactorLibrary not started: %s", exc)

    try:
        oecd_provider = getattr(state, "oecd_provider", None)
        if async_resources and oecd_provider is not None and state.treasury_curves is not None:
            state.short_rates = ShortRates(
                async_resources.session_factory, oecd_provider.short_rates
            )
            # The pound: the monthly SONIA of the Bank of England (without it, no GBP rate).
            boe_provider = getattr(state, "boe_provider", None)
            state.sonia_rates = (
                ShortRates(
                    async_resources.session_factory,
                    boe_provider.sonia_monthly,
                    series=SONIA_SERIES,
                )
                if boe_provider is not None
                else None
            )
            state.risk_service = RiskService(
                async_resources.session_factory,
                RiskFreeRateRepository(state.treasury_curves, state.short_rates, state.sonia_rates),
            )
            logger.info("📉 Risk metrics started")
        else:
            logger.warning(
                "⚠️ DATABASE_URL not set, or OECD or Treasury unavailable — risk metrics disabled"
            )
    except Exception as exc:
        state.short_rates = None
        state.sonia_rates = None
        state.risk_service = None
        logger.warning("⚠️ Risk metrics not started: %s", exc)

    try:
        if async_resources:
            session_factory = async_resources.session_factory
            fred_provider = getattr(state, "fred_provider", None)
            state.ratios_service = RatiosService(
                StatementYears(session_factory, state.sec_statements, state.esef_statements),
                FiscalYearPrices(session_factory, EcbExchangeRates(session_factory)),
                ShortRates(
                    session_factory,
                    fred_provider.gnp_deflator if fred_provider is not None else None,
                    series=GNP_DEFLATOR_SERIES,
                ),
                refresh_price_levels=fred_provider is not None,
                estimates=StoredEstimates(session_factory),
            )
            logger.info("🧮 Ratios and scores started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — ratios and scores disabled")
    except Exception as exc:
        state.ratios_service = None
        logger.warning("⚠️ Ratios and scores not started: %s", exc)

    try:
        # The 10-year rates of the OECD, for the discount rate of a valuation.
        oecd_provider = getattr(state, "oecd_provider", None)
        state.long_rates = (
            ShortRates(
                async_resources.session_factory,
                oecd_provider.long_rates,
                series=OECD_LONG_SERIES,
            )
            if async_resources and oecd_provider is not None
            else None
        )
    except Exception as exc:
        state.long_rates = None
        logger.warning("⚠️ OECD 10-year rates not started: %s", exc)

    try:
        state.dcf_service = DCFService(
            state.db_service,
            state.redis_client,
            state.fred_service,
            state.ecb_service,
            factor_exposure=state.factor_exposure,
            long_rates=(
                LongRateRepository(state.long_rates) if state.long_rates is not None else None
            ),
        )
        logger.info("📈 DCFService started")
    except Exception as exc:
        state.dcf_service = None
        logger.warning("⚠️ DCFService not started: %s", exc)

    try:
        if async_resources:
            monitoring_repository = SqlAlchemyMonitoringRepository(async_resources.session_factory)
            state.validation_layer = ValidationLayer(monitoring_repository)
            state.canary_monitor = CanaryMonitor(monitoring_repository, state.redis_client)

            try:
                from apscheduler.schedulers.asyncio import AsyncIOScheduler

                state.canary_scheduler = AsyncIOScheduler()
                canary_hour = int(os.environ.get("CANARY_RUN_HOUR", "6"))
                state.canary_scheduler.add_job(
                    state.canary_monitor.run_all,
                    "cron",
                    hour=canary_hour,
                    minute=0,
                    timezone="UTC",
                    misfire_grace_time=3600,
                    id="canary_daily",
                )
                state.canary_scheduler.start()
                logger.info("🩺 CanaryMonitor scheduled daily at %02d:00 UTC", canary_hour)
            except ImportError:
                logger.warning("⚠️ apscheduler not installed — canary scheduling disabled")

            logger.info("🩺 Provider Monitoring (ValidationLayer + CanaryMonitor) started")
        else:
            logger.warning("⚠️ DATABASE_URL not set — Provider Monitoring disabled")
    except Exception as exc:
        state.validation_layer = None
        state.canary_monitor = None
        state.canary_scheduler = None
        logger.warning("⚠️ Provider Monitoring not started: %s", exc)

    # ── OpenBB Workspace integration ─────────────────────────────
    _openbb_dir = Path(__file__).parent / "integrations" / "openbb"
    try:
        state.openbb_widgets = json.loads(
            (_openbb_dir / "widgets.json").read_text(encoding="utf-8")
        )
        state.openbb_apps = json.loads((_openbb_dir / "apps.json").read_text(encoding="utf-8"))
        logger.info(
            "🔌 OpenBB Workspace integration loaded (%d widgets, %d apps)",
            len(state.openbb_widgets),
            len(state.openbb_apps),
        )
    except FileNotFoundError as exc:
        state.openbb_widgets = {}
        state.openbb_apps = []
        logger.warning("⚠️ OpenBB integration files not found: %s", exc)

    logger.info("🚀 FonRex API (FastAPI) started")


async def shutdown_event(application: FastAPI):
    """Close application resources without relying on module-level state."""
    state = application.state
    if state.canary_scheduler:
        try:
            await run_sync(state.canary_scheduler.shutdown, wait=False)
        except Exception as exc:
            logger.warning("Error stopping CanaryScheduler: %s", exc)
    if state.realtime_worker:
        try:
            await state.realtime_worker.stop()
        except Exception as exc:
            logger.warning("Error stopping RealtimeWorker: %s", exc)
    if state.usage_recorder:
        try:
            # Writes what is still pending, before the database service is closed.
            await state.usage_recorder.stop()
        except Exception as exc:
            logger.warning("Error stopping UsageRecorder: %s", exc)
    if state.query_service:
        await state.query_service.close()
    if state.redis_client:
        await state.redis_client.aclose()
    if state.cache_service and state.cache_service.client:
        await run_sync(state.cache_service.client.close)
    if state.async_db_resources:
        await state.async_db_resources.close()
    if state.db_service:
        await run_sync(state.db_service.close)

    for state_name in (
        "canary_scheduler",
        "canary_monitor",
        "validation_layer",
        "realtime_worker",
        "news_service",
        "dcf_service",
        "technical_service",
        "ingestion_service",
        "financials_service",
        "cache_service",
        "redis_client",
        "db_service",
        "query_service",
        "async_session_factory",
        "async_db_resources",
        "fred_service",
        "ecb_service",
        "eurostat_service",
        "treasury_curves",
        "cot_reports",
        "sec_statements",
        "sec_check",
        "esef_statements",
        "esef_check",
        "factor_library",
        "factor_exposure",
        "short_rates",
        "sonia_rates",
        "long_rates",
        "risk_service",
        "ratios_service",
        "usage_recorder",
    ):
        setattr(state, state_name, None)
    state.openbb_widgets = {}
    state.openbb_apps = []
    state.db_available = None
    logger.info("🛑 FonRex API stopped")


@app.get("/")
async def index():
    """Home page with the API documentation."""
    documentation = get_api_documentation()
    return documentation


# ──────────────────────────────────────────────────────────────────────
# OpenBB Workspace — static configuration endpoints
# ──────────────────────────────────────────────────────────────────────


@app.get("/widgets.json", include_in_schema=False)
async def get_openbb_widgets(request: Request):
    """Serve the widget definitions for OpenBB Workspace.

    Loaded once at startup from integrations/openbb/widgets.json.
    ``include_in_schema=False`` keeps this out of the public OpenAPI docs.
    """
    widgets = getattr(request.app.state, "openbb_widgets", None)
    if not widgets:
        _openbb_path = Path(__file__).parent / "integrations" / "openbb" / "widgets.json"
        try:
            widgets = json.loads(_openbb_path.read_text(encoding="utf-8"))
            request.app.state.openbb_widgets = widgets
        except FileNotFoundError:
            widgets = {}
    return JSONResponse(content=widgets)


@app.get("/apps.json", include_in_schema=False)
async def get_openbb_apps(request: Request):
    """Serve the pre-assembled app definitions for OpenBB Workspace.

    Loaded once at startup from integrations/openbb/apps.json.
    ``include_in_schema=False`` keeps this out of the public OpenAPI docs.
    """
    apps = getattr(request.app.state, "openbb_apps", None)
    if not apps:
        _openbb_path = Path(__file__).parent / "integrations" / "openbb" / "apps.json"
        try:
            apps = json.loads(_openbb_path.read_text(encoding="utf-8"))
            request.app.state.openbb_apps = apps
        except FileNotFoundError:
            apps = []
    return JSONResponse(content=apps)
