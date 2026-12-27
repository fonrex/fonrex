from fastapi import Depends, HTTPException, Request

from auth.dependencies import (
    get_api_key_from_request,
    is_auth_enforced,
    require_api_key,
    validate_api_key,
)
from database.event_calendar import EventCalendarRepository
from database.listed_since import ListedSinceRepository
from database.query import QueryService

__all__ = [
    "get_api_key_from_request",
    "require_api_key",
    "validate_api_key",
    "is_auth_enforced",
    "get_database_service",
    "get_query_service",
    "get_listed_since_repository",
    "get_event_calendar_repository",
    "get_ingestion_service",
    "get_technical_service",
    "get_cache_service",
    "get_redis_client",
]


def _required_service(request: Request, name: str, label: str):
    service = getattr(request.app.state, name, None)
    if service is None:
        raise HTTPException(status_code=503, detail=f"{label} unavailable")
    return service


def get_database_service(request: Request):
    if getattr(request.app.state, "db_available", True) is False:
        raise HTTPException(status_code=503, detail="Database schema unavailable or outdated")
    return _required_service(request, "db_service", "Database")


def get_query_service(request: Request):
    return _required_service(request, "query_service", "QueryService")


def get_listed_since_repository(
    request: Request, query_service: QueryService = Depends(get_query_service)
) -> ListedSinceRepository:
    # It writes: never on a schema the API refused at startup (rule 24).
    if getattr(request.app.state, "db_available", True) is False:
        raise HTTPException(status_code=503, detail="Database schema unavailable or outdated")
    return ListedSinceRepository(query_service.async_session)


def get_event_calendar_repository(
    request: Request, query_service: QueryService = Depends(get_query_service)
) -> EventCalendarRepository:
    # Its columns do not exist on a schema the API refused at startup (rule 24).
    if getattr(request.app.state, "db_available", True) is False:
        raise HTTPException(status_code=503, detail="Database schema unavailable or outdated")
    return EventCalendarRepository(query_service.async_session)


def get_ingestion_service(request: Request):
    return _required_service(request, "ingestion_service", "IngestionService")


def get_technical_service(request: Request):
    return _required_service(request, "technical_service", "TechnicalIndicatorService")


def get_cache_service(request: Request):
    return getattr(request.app.state, "cache_service", None)


def get_redis_client(request: Request):
    return getattr(request.app.state, "redis_client", None)
