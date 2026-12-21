"""Strict Pydantic v2 request/response schemas and validation rules."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import JobStatus

EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
JOB_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
ALLOWED_ROLES = {"operator", "analyst", "admin"}


class UserCreate(BaseModel):
    """Payload to register an operator or service account."""

    email: str = Field(..., max_length=255, examples=["alice@example.com"])
    full_name: str = Field(..., min_length=2, max_length=120, examples=["Alice Martin"])
    role: str = Field(default="operator", examples=["operator"])

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not EMAIL_PATTERN.match(normalized):
            raise ValueError("Invalid email address format.")
        return normalized

    @field_validator("full_name")
    @classmethod
    def normalize_full_name(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 2:
            raise ValueError("full_name must contain at least 2 non-whitespace characters.")
        return stripped

    @field_validator("role")
    @classmethod
    def validate_role(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in ALLOWED_ROLES:
            raise ValueError(f"role must be one of {sorted(ALLOWED_ROLES)}.")
        return normalized


class UserRead(BaseModel):
    """Public representation of a registered user."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime


class JobCreate(BaseModel):
    """Payload to enqueue an asynchronous job."""

    user_id: int = Field(..., gt=0, examples=[1])
    job_type: str = Field(..., examples=["report_aggregation"])
    priority: int = Field(default=5, ge=1, le=10, examples=[5])
    payload: dict[str, Any] = Field(default_factory=dict, examples=[{"records": 1200}])
    max_retries: int = Field(default=3, ge=0, le=10, examples=[3])

    @field_validator("job_type")
    @classmethod
    def validate_job_type(cls, value: str) -> str:
        cleaned = value.strip()
        if not JOB_TYPE_PATTERN.match(cleaned):
            raise ValueError(
                "job_type must match ^[a-z][a-z0-9_]{2,63}$ (lowercase snake_case)."
            )
        return cleaned


class JobCompleteRequest(BaseModel):
    """Payload marking a running job as succeeded."""

    result: dict[str, Any] = Field(default_factory=dict, examples=[{"rows_processed": 1200}])


class JobFailRequest(BaseModel):
    """Payload reporting a failure on a running job."""

    error_message: str = Field(
        ...,
        min_length=1,
        max_length=1024,
        examples=["Upstream warehouse timeout"],
    )


class JobCancelRequest(BaseModel):
    """Payload cancelling a pending or running job."""

    reason: str = Field(
        default="Cancelled by client",
        min_length=1,
        max_length=512,
        examples=["Superseded by newer batch run"],
    )


class JobEventRead(BaseModel):
    """Audit event describing a single status transition."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    previous_status: str | None
    new_status: str
    attempt: int
    reason: str | None
    details: dict[str, Any] | None
    created_at: datetime


class JobRead(BaseModel):
    """Serialized job summary."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    job_type: str
    status: JobStatus
    priority: int
    payload: dict[str, Any]
    result: dict[str, Any] | None
    error_message: str | None
    idempotency_key: str | None
    attempt_count: int
    max_retries: int
    next_retry_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    updated_at: datetime


class JobDetailRead(JobRead):
    """Serialized job including its ordered transition audit trail."""

    events: list[JobEventRead] = Field(default_factory=list)


class PaginatedJobsResponse(BaseModel):
    """Paginated listing envelope for jobs."""

    items: list[JobRead]
    total: int
    limit: int
    offset: int


class AnalyticsSummaryResponse(BaseModel):
    """SQL-aggregated operational metrics across jobs."""

    total_jobs: int
    by_status: dict[str, int]
    by_job_type: dict[str, int]
    success_rate: float
    avg_attempts: float
    avg_duration_ms: float | None


class HealthResponse(BaseModel):
    """Healthcheck response confirming API and database connectivity."""

    status: str
    database: str
    environment: str


class ErrorResponse(BaseModel):
    """Standardized error envelope returned by centralized handlers."""

    error_code: str
    message: str
    request_id: str | None = None
    details: Any = None
