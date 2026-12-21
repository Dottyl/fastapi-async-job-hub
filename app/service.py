"""Business logic for job orchestration, idempotency, retries, and execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .models import Job, JobStatus, User, utc_now
from .repository import JobRepository, UserRepository
from .schemas import AnalyticsSummaryResponse, JobCreate, UserCreate


class DomainError(Exception):
    """Base domain error mapped to structured HTTP error envelopes."""

    status_code: int = 400
    error_code: str = "DOMAIN_ERROR"

    def __init__(self, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class NotFoundError(DomainError):
    status_code = 404
    error_code = "NOT_FOUND"


class ConflictError(DomainError):
    status_code = 409
    error_code = "CONFLICT"


class IdempotencyConflictError(ConflictError):
    error_code = "IDEMPOTENCY_KEY_CONFLICT"


class InvalidStateTransitionError(ConflictError):
    error_code = "INVALID_STATE_TRANSITION"


ALLOWED_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    JobStatus.PENDING: {JobStatus.RUNNING, JobStatus.CANCELLED},
    JobStatus.RUNNING: {
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.PENDING,
        JobStatus.CANCELLED,
    },
    JobStatus.SUCCEEDED: set(),
    JobStatus.FAILED: set(),
    JobStatus.CANCELLED: set(),
}


def compute_request_fingerprint(data: JobCreate) -> str:
    """Compute canonical SHA-256 hash of a job submission payload."""
    canonical = json.dumps(
        {
            "user_id": data.user_id,
            "job_type": data.job_type,
            "priority": data.priority,
            "max_retries": data.max_retries,
            "payload": data.payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_backoff_seconds(attempt: int, base: float, cap: float) -> float:
    """Compute exponential backoff delay: ``min(cap, base * 2^(attempt - 1))``."""
    exponent = max(0, attempt - 1)
    return float(min(cap, base * (2.0**exponent)))


class JobHubService:
    """Coordinates user management, job lifecycle transitions, and analytics."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._users = UserRepository(session)
        self._jobs = JobRepository(session)

    # ------------------------------ Users ------------------------------

    async def create_user(self, data: UserCreate) -> User:
        existing = await self._users.get_by_email(data.email)
        if existing is not None:
            raise ConflictError(f"User with email '{data.email}' already exists.")
        user = await self._users.create(
            email=data.email,
            full_name=data.full_name,
            role=data.role,
        )
        await self._session.commit()
        return user

    async def get_user(self, user_id: int) -> User:
        user = await self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError(f"User {user_id} not found.")
        return user

    async def delete_user(self, user_id: int) -> None:
        user = await self.get_user(user_id)
        await self._users.delete(user)
        await self._session.commit()

    # ------------------------------ Jobs -------------------------------

    async def submit_job(
        self,
        data: JobCreate,
        idempotency_key: str | None = None,
    ) -> tuple[Job, bool]:
        """Submit a new job or replay an identical request matching ``idempotency_key``."""
        owner = await self._users.get_by_id(data.user_id)
        if owner is None:
            raise NotFoundError(f"Owner user {data.user_id} not found.")

        clean_key = idempotency_key.strip() if idempotency_key else None
        if clean_key == "":
            clean_key = None
        fingerprint = compute_request_fingerprint(data)

        if clean_key is not None:
            existing = await self._jobs.get_by_idempotency_key(clean_key)
            if existing is not None:
                if existing.request_fingerprint != fingerprint:
                    raise IdempotencyConflictError(
                        "Idempotency-Key was already used with a different request payload."
                    )
                return existing, True

        job = await self._jobs.create_job(
            user_id=data.user_id,
            job_type=data.job_type,
            priority=data.priority,
            payload=data.payload,
            max_retries=data.max_retries,
            idempotency_key=clean_key,
            request_fingerprint=fingerprint,
        )
        await self._jobs.add_event(
            job_id=job.id,
            previous_status=None,
            new_status=JobStatus.PENDING.value,
            attempt=0,
            reason="Job queued",
        )
        await self._session.commit()
        await self._session.refresh(job)
        return job, False

    async def get_job(self, job_id: int, *, with_events: bool = False) -> Job:
        job = await self._jobs.get_by_id(job_id, with_events=with_events)
        if job is None:
            raise NotFoundError(f"Job {job_id} not found.")
        return job

    async def list_jobs(
        self,
        *,
        status: JobStatus | None = None,
        user_id: int | None = None,
        job_type: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Job], int]:
        return await self._jobs.list_jobs(
            status=status,
            user_id=user_id,
            job_type=job_type,
            created_from=created_from,
            created_to=created_to,
            limit=limit,
            offset=offset,
        )

    def _assert_transition(self, job: Job, target: JobStatus) -> JobStatus:
        current = JobStatus(job.status)
        if target not in ALLOWED_TRANSITIONS[current]:
            raise InvalidStateTransitionError(
                f"Cannot transition job {job.id} from '{current.value}' to '{target.value}'."
            )
        return current

    async def start_job(self, job_id: int) -> Job:
        job = await self.get_job(job_id)
        prev = self._assert_transition(job, JobStatus.RUNNING)
        job.status = JobStatus.RUNNING.value
        job.attempt_count += 1
        job.started_at = utc_now()
        job.next_retry_at = None
        job.error_message = None
        await self._jobs.add_event(
            job_id=job.id,
            previous_status=prev.value,
            new_status=JobStatus.RUNNING.value,
            attempt=job.attempt_count,
            reason=f"Execution attempt #{job.attempt_count} started",
        )
        await self._session.commit()
        await self._session.refresh(job)
        return job

    async def complete_job(self, job_id: int, result: dict[str, Any]) -> Job:
        job = await self.get_job(job_id)
        prev = self._assert_transition(job, JobStatus.SUCCEEDED)
        job.status = JobStatus.SUCCEEDED.value
        job.result = result
        job.error_message = None
        job.next_retry_at = None
        job.finished_at = utc_now()
        await self._jobs.add_event(
            job_id=job.id,
            previous_status=prev.value,
            new_status=JobStatus.SUCCEEDED.value,
            attempt=job.attempt_count,
            reason="Job completed successfully",
            details={"result_keys": sorted(result.keys())},
        )
        await self._session.commit()
        await self._session.refresh(job)
        return job

    async def fail_job(self, job_id: int, error_message: str) -> Job:
        job = await self.get_job(job_id)
        prev = self._assert_transition(job, JobStatus.FAILED)
        job.error_message = error_message

        # Allow 1 initial execution + max_retries retry attempts.
        if job.attempt_count <= job.max_retries:
            delay = compute_backoff_seconds(
                job.attempt_count,
                self._settings.base_backoff_seconds,
                self._settings.max_backoff_seconds,
            )
            scheduled_at = utc_now() + timedelta(seconds=delay)
            job.status = JobStatus.PENDING.value
            job.next_retry_at = scheduled_at
            await self._jobs.add_event(
                job_id=job.id,
                previous_status=prev.value,
                new_status=JobStatus.PENDING.value,
                attempt=job.attempt_count,
                reason=f"Retry scheduled in {delay:.1f}s: {error_message}",
                details={"backoff_seconds": delay, "next_retry_at": scheduled_at.isoformat()},
            )
        else:
            job.status = JobStatus.FAILED.value
            job.next_retry_at = None
            job.finished_at = utc_now()
            await self._jobs.add_event(
                job_id=job.id,
                previous_status=prev.value,
                new_status=JobStatus.FAILED.value,
                attempt=job.attempt_count,
                reason=error_message,
            )

        await self._session.commit()
        await self._session.refresh(job)
        return job

    async def cancel_job(self, job_id: int, reason: str) -> Job:
        job = await self.get_job(job_id)
        prev = self._assert_transition(job, JobStatus.CANCELLED)
        job.status = JobStatus.CANCELLED.value
        job.next_retry_at = None
        job.finished_at = utc_now()
        await self._jobs.add_event(
            job_id=job.id,
            previous_status=prev.value,
            new_status=JobStatus.CANCELLED.value,
            attempt=job.attempt_count,
            reason=reason,
        )
        await self._session.commit()
        await self._session.refresh(job)
        return job

    async def run_job_now(self, job_id: int) -> Job:
        """Execute a pending job using built-in async handlers (for demos and tests)."""
        job = await self.start_job(job_id)
        await asyncio.sleep(0.01)

        if bool(job.payload.get("simulate_failure")):
            return await self.fail_job(job.id, "Simulated transient worker failure")

        records = int(job.payload.get("records", 100))
        handlers: dict[str, dict[str, Any]] = {
            "report_aggregation": {"records_aggregated": records, "status": "aggregated"},
            "csv_data_export": {"rows_exported": records, "format": "csv"},
            "webhook_dispatch": {"delivered": True, "http_status": 200},
            "invoice_reconciliation": {"matched_invoices": records, "discrepancies": 0},
        }
        output = handlers.get(
            job.job_type,
            {"processed": True, "job_type": job.job_type, "records": records},
        )
        return await self.complete_job(job.id, output)

    # ---------------------------- Analytics ----------------------------

    async def get_analytics_summary(self) -> AnalyticsSummaryResponse:
        return await self._jobs.get_analytics_summary()
