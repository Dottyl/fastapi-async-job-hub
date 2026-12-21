"""Repository layer encapsulating parameterized SQLAlchemy 2.0 queries."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .models import Job, JobEvent, JobStatus, User
from .schemas import AnalyticsSummaryResponse


class UserRepository:
    """Data access operations for the ``users`` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, email: str, full_name: str, role: str) -> User:
        user = User(email=email, full_name=full_name, role=role)
        self._session.add(user)
        await self._session.flush()
        await self._session.refresh(user)
        return user

    async def get_by_id(self, user_id: int) -> User | None:
        stmt = select(User).where(User.id == user_id)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        stmt = select(User).where(User.email == email)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def delete(self, user: User) -> None:
        await self._session.delete(user)
        await self._session.flush()


class JobRepository:
    """Data access operations for ``jobs`` and ``job_events``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_job(
        self,
        *,
        user_id: int,
        job_type: str,
        priority: int,
        payload: dict[str, Any],
        max_retries: int,
        idempotency_key: str | None,
        request_fingerprint: str | None,
    ) -> Job:
        job = Job(
            user_id=user_id,
            job_type=job_type,
            status=JobStatus.PENDING.value,
            priority=priority,
            payload=payload,
            max_retries=max_retries,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        self._session.add(job)
        await self._session.flush()
        return job

    async def add_event(
        self,
        *,
        job_id: int,
        previous_status: str | None,
        new_status: str,
        attempt: int,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> JobEvent:
        event = JobEvent(
            job_id=job_id,
            previous_status=previous_status,
            new_status=new_status,
            attempt=attempt,
            reason=reason,
            details=details,
        )
        self._session.add(event)
        await self._session.flush()
        return event

    async def get_by_id(self, job_id: int, *, with_events: bool = False) -> Job | None:
        stmt = select(Job).where(Job.id == job_id)
        if with_events:
            stmt = stmt.options(selectinload(Job.events))
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_idempotency_key(self, idempotency_key: str) -> Job | None:
        stmt = select(Job).where(Job.idempotency_key == idempotency_key)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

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
        filters: list[Any] = []
        if status is not None:
            filters.append(Job.status == status.value)
        if user_id is not None:
            filters.append(Job.user_id == user_id)
        if job_type is not None:
            filters.append(Job.job_type == job_type)
        if created_from is not None:
            filters.append(Job.created_at >= created_from)
        if created_to is not None:
            filters.append(Job.created_at <= created_to)

        count_stmt = select(func.count(Job.id)).where(*filters)
        total = int((await self._session.execute(count_stmt)).scalar_one())

        items_stmt = (
            select(Job)
            .where(*filters)
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(items_stmt)).scalars().all()
        return list(rows), total

    async def get_analytics_summary(self) -> AnalyticsSummaryResponse:
        status_stmt = select(Job.status, func.count(Job.id)).group_by(Job.status)
        status_rows = (await self._session.execute(status_stmt)).all()
        by_status: dict[str, int] = {status_val: int(cnt) for status_val, cnt in status_rows}
        total_jobs = sum(by_status.values())

        type_stmt = select(Job.job_type, func.count(Job.id)).group_by(Job.job_type)
        type_rows = (await self._session.execute(type_stmt)).all()
        by_job_type: dict[str, int] = {jtype: int(cnt) for jtype, cnt in type_rows}

        succeeded = by_status.get(JobStatus.SUCCEEDED.value, 0)
        failed = by_status.get(JobStatus.FAILED.value, 0)
        terminal_runs = succeeded + failed
        success_rate = round(succeeded / terminal_runs, 4) if terminal_runs > 0 else 0.0

        avg_attempts_val = (
            await self._session.execute(select(func.avg(Job.attempt_count)))
        ).scalar_one()
        avg_attempts = round(float(avg_attempts_val or 0.0), 2)

        # Compute cross-dialect duration in Python to avoid MySQL/SQLite epoch quirks.
        dur_stmt = select(Job.started_at, Job.finished_at).where(
            Job.started_at.is_not(None),
            Job.finished_at.is_not(None),
        )
        dur_rows = (await self._session.execute(dur_stmt)).all()
        if dur_rows:
            durations_ms = [
                max(0.0, (finished - started).total_seconds() * 1000.0)
                for started, finished in dur_rows
                if started is not None and finished is not None
            ]
            avg_duration_ms: float | None = round(sum(durations_ms) / len(durations_ms), 2)
        else:
            avg_duration_ms = None

        return AnalyticsSummaryResponse(
            total_jobs=total_jobs,
            by_status=by_status,
            by_job_type=by_job_type,
            success_rate=success_rate,
            avg_attempts=avg_attempts,
            avg_duration_ms=avg_duration_ms,
        )
