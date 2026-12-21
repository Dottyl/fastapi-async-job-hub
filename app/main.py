"""FastAPI application entrypoint, structured logging, middleware, and routes."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .database import db_manager, get_session
from .models import JobStatus
from .schemas import (
    AnalyticsSummaryResponse,
    ErrorResponse,
    HealthResponse,
    JobCancelRequest,
    JobCompleteRequest,
    JobCreate,
    JobDetailRead,
    JobFailRequest,
    JobRead,
    PaginatedJobsResponse,
    UserCreate,
    UserRead,
)
from .service import DomainError, JobHubService


class JsonLogFormatter(logging.Formatter):
    """Structured JSON formatter suitable for container log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "structured_data", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, default=str)


def configure_logging(level: str) -> logging.Logger:
    logger = logging.getLogger("jobhub")
    logger.setLevel(level.upper())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        logger.addHandler(handler)
    logger.propagate = False
    return logger


settings = get_settings()
logger = configure_logging(settings.log_level)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    logger.info("application_startup", extra={"structured_data": {"event": "startup"}})
    yield
    await db_manager.dispose()
    logger.info("application_shutdown", extra={"structured_data": {"event": "shutdown"}})


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description=(
        "Async task orchestration and SQL analytics API featuring "
        "SQLAlchemy 2.0 async persistence, Alembic migrations, Idempotency-Key "
        "deduplication, exponential backoff retries, and append-only audit events."
    ),
    lifespan=lifespan,
)


def get_service(session: AsyncSession = Depends(get_session)) -> JobHubService:
    return JobHubService(session=session, settings=get_settings())


@app.middleware("http")
async def request_logging_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = request_id
    t0 = time.perf_counter()
    response = await call_next(request)
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    response.headers["X-Request-ID"] = request_id
    logger.info(
        "http_request",
        extra={
            "structured_data": {
                "event": "http_request",
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "request_id": request_id,
            }
        },
    )
    return response


def _error_response(
    *,
    status_code: int,
    error_code: str,
    message: str,
    request: Request,
    details: Any = None,
) -> JSONResponse:
    req_id = getattr(request.state, "request_id", None)
    body = ErrorResponse(
        error_code=error_code,
        message=message,
        request_id=req_id,
        details=details,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


@app.exception_handler(DomainError)
async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
    return _error_response(
        status_code=exc.status_code,
        error_code=exc.error_code,
        message=exc.message,
        request=request,
        details=exc.details,
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error_response(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        error_code="VALIDATION_ERROR",
        message="Request validation failed.",
        request=request,
        details=jsonable_encoder(exc.errors()),
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.exception(
        "unhandled_exception",
        extra={"structured_data": {"event": "unhandled_exception", "error": str(exc)}},
    )
    return _error_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        error_code="INTERNAL_SERVER_ERROR",
        message="An unexpected internal error occurred.",
        request=request,
    )


# ------------------------------ Health ------------------------------


@app.get("/health", response_model=HealthResponse, tags=["System"])
async def health_check(session: AsyncSession = Depends(get_session)) -> HealthResponse:
    await session.execute(text("SELECT 1"))
    return HealthResponse(
        status="ok",
        database="connected",
        environment=get_settings().environment,
    )


# ------------------------------ Users -------------------------------


@app.post(
    "/api/v1/users",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    tags=["Users"],
)
async def create_user(
    payload: UserCreate,
    service: JobHubService = Depends(get_service),
) -> UserRead:
    user = await service.create_user(payload)
    return UserRead.model_validate(user)


@app.get("/api/v1/users/{user_id}", response_model=UserRead, tags=["Users"])
async def get_user(
    user_id: int,
    service: JobHubService = Depends(get_service),
) -> UserRead:
    user = await service.get_user(user_id)
    return UserRead.model_validate(user)


@app.delete(
    "/api/v1/users/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Users"],
)
async def delete_user(
    user_id: int,
    service: JobHubService = Depends(get_service),
) -> Response:
    await service.delete_user(user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------ Jobs --------------------------------


@app.post(
    "/api/v1/jobs",
    response_model=JobRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": JobRead, "description": "Idempotent replay of an existing job."},
        409: {"model": ErrorResponse, "description": "Conflicting Idempotency-Key reuse."},
    },
    tags=["Jobs"],
)
async def submit_job(
    payload: JobCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job, replayed = await service.submit_job(payload, idempotency_key=idempotency_key)
    if replayed:
        response.status_code = status.HTTP_200_OK
        response.headers["X-Idempotent-Replayed"] = "true"
    return JobRead.model_validate(job)


@app.get("/api/v1/jobs", response_model=PaginatedJobsResponse, tags=["Jobs"])
async def list_jobs(
    job_status: JobStatus | None = Query(default=None, alias="status"),
    user_id: int | None = Query(default=None, gt=0),
    job_type: str | None = Query(default=None, max_length=80),
    created_from: datetime | None = Query(default=None),
    created_to: datetime | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: JobHubService = Depends(get_service),
) -> PaginatedJobsResponse:
    items, total = await service.list_jobs(
        status=job_status,
        user_id=user_id,
        job_type=job_type,
        created_from=created_from,
        created_to=created_to,
        limit=limit,
        offset=offset,
    )
    return PaginatedJobsResponse(
        items=[JobRead.model_validate(j) for j in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@app.get("/api/v1/jobs/{job_id}", response_model=JobDetailRead, tags=["Jobs"])
async def get_job(
    job_id: int,
    service: JobHubService = Depends(get_service),
) -> JobDetailRead:
    job = await service.get_job(job_id, with_events=True)
    return JobDetailRead.model_validate(job)


@app.post("/api/v1/jobs/{job_id}/start", response_model=JobRead, tags=["Jobs"])
async def start_job(
    job_id: int,
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job = await service.start_job(job_id)
    return JobRead.model_validate(job)


@app.post("/api/v1/jobs/{job_id}/complete", response_model=JobRead, tags=["Jobs"])
async def complete_job(
    job_id: int,
    payload: JobCompleteRequest,
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job = await service.complete_job(job_id, payload.result)
    return JobRead.model_validate(job)


@app.post("/api/v1/jobs/{job_id}/fail", response_model=JobRead, tags=["Jobs"])
async def fail_job(
    job_id: int,
    payload: JobFailRequest,
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job = await service.fail_job(job_id, payload.error_message)
    return JobRead.model_validate(job)


@app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobRead, tags=["Jobs"])
async def cancel_job(
    job_id: int,
    payload: JobCancelRequest,
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job = await service.cancel_job(job_id, payload.reason)
    return JobRead.model_validate(job)


@app.post("/api/v1/jobs/{job_id}/run", response_model=JobRead, tags=["Jobs"])
async def run_job(
    job_id: int,
    service: JobHubService = Depends(get_service),
) -> JobRead:
    job = await service.run_job_now(job_id)
    return JobRead.model_validate(job)


# ---------------------------- Analytics ----------------------------


@app.get(
    "/api/v1/analytics/summary",
    response_model=AnalyticsSummaryResponse,
    tags=["Analytics"],
)
async def get_analytics_summary(
    service: JobHubService = Depends(get_service),
) -> AnalyticsSummaryResponse:
    return await service.get_analytics_summary()
