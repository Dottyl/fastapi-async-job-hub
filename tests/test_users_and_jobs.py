"""Tests covering healthcheck, users CRUD, job lifecycle, validation, and cascade deletes."""

from __future__ import annotations

from httpx import AsyncClient


async def test_health_and_request_id_header(client: AsyncClient) -> None:
    resp = await client.get("/health", headers={"X-Request-ID": "trace-abc-123"})
    assert resp.status_code == 200
    assert resp.headers["X-Request-ID"] == "trace-abc-123"
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"


async def test_openapi_schema_exposed(client: AsyncClient) -> None:
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json()["paths"]
    assert "/api/v1/users" in paths
    assert "/api/v1/jobs" in paths
    assert "/api/v1/analytics/summary" in paths


async def test_user_normalization_and_duplicate_conflict(client: AsyncClient) -> None:
    first = await client.post(
        "/api/v1/users",
        json={"email": "  Bob@Example.COM ", "full_name": "  Bob Stone  ", "role": "operator"},
    )
    assert first.status_code == 201
    data = first.json()
    assert data["email"] == "bob@example.com"
    assert data["full_name"] == "Bob Stone"

    dup = await client.post(
        "/api/v1/users",
        json={"email": "bob@example.com", "full_name": "Bobby", "role": "operator"},
    )
    assert dup.status_code == 409
    assert dup.json()["error_code"] == "CONFLICT"


async def test_user_not_found_and_validation_errors(client: AsyncClient) -> None:
    missing = await client.get("/api/v1/users/99999")
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "NOT_FOUND"
    assert missing.json()["request_id"] is not None

    bad_email = await client.post(
        "/api/v1/users",
        json={"email": "not-an-email", "full_name": "Eve", "role": "operator"},
    )
    assert bad_email.status_code == 422
    assert bad_email.json()["error_code"] == "VALIDATION_ERROR"


async def test_job_submit_requires_existing_user(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/jobs",
        json={"user_id": 40404, "job_type": "report_aggregation", "payload": {"records": 10}},
    )
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "NOT_FOUND"


async def test_job_validation_rejects_invalid_priority_and_type(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    bad_prio = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "report_aggregation", "priority": 99},
    )
    assert bad_prio.status_code == 422

    bad_type = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "'; DROP TABLE jobs; --"},
    )
    assert bad_type.status_code == 422
    assert bad_type.json()["error_code"] == "VALIDATION_ERROR"


async def test_job_full_lifecycle_and_audit_events(client: AsyncClient, sample_user: dict) -> None:
    created = await client.post(
        "/api/v1/jobs",
        json={
            "user_id": sample_user["id"],
            "job_type": "csv_data_export",
            "priority": 8,
            "payload": {"records": 500},
        },
    )
    assert created.status_code == 201
    job_id = created.json()["id"]
    assert created.json()["status"] == "pending"

    started = await client.post(f"/api/v1/jobs/{job_id}/start")
    assert started.status_code == 200
    assert started.json()["status"] == "running"
    assert started.json()["attempt_count"] == 1

    completed = await client.post(
        f"/api/v1/jobs/{job_id}/complete",
        json={"result": {"rows_exported": 500}},
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "succeeded"
    assert completed.json()["finished_at"] is not None

    detail = await client.get(f"/api/v1/jobs/{job_id}")
    assert detail.status_code == 200
    events = detail.json()["events"]
    assert [e["new_status"] for e in events] == ["pending", "running", "succeeded"]


async def test_illegal_state_transitions_return_409(client: AsyncClient, sample_user: dict) -> None:
    created = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "webhook_dispatch"},
    )
    job_id = created.json()["id"]

    # Cannot complete a pending job before starting it.
    early_complete = await client.post(f"/api/v1/jobs/{job_id}/complete", json={"result": {}})
    assert early_complete.status_code == 409
    assert early_complete.json()["error_code"] == "INVALID_STATE_TRANSITION"

    cancelled = await client.post(
        f"/api/v1/jobs/{job_id}/cancel",
        json={"reason": "No longer needed"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    restart = await client.post(f"/api/v1/jobs/{job_id}/start")
    assert restart.status_code == 409
    assert restart.json()["error_code"] == "INVALID_STATE_TRANSITION"


async def test_deleting_user_cascades_jobs_and_events(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    created = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "invoice_reconciliation"},
    )
    job_id = created.json()["id"]

    deleted = await client.delete(f"/api/v1/users/{sample_user['id']}")
    assert deleted.status_code == 204

    missing_job = await client.get(f"/api/v1/jobs/{job_id}")
    assert missing_job.status_code == 404
