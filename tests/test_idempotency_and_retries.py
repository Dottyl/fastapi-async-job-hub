"""Tests covering Idempotency-Key deduplication, retry backoff, and async execution."""

from __future__ import annotations

from datetime import datetime

from httpx import AsyncClient

from app.service import compute_backoff_seconds


def test_backoff_formula_caps_properly() -> None:
    assert compute_backoff_seconds(1, base=2.0, cap=30.0) == 2.0
    assert compute_backoff_seconds(2, base=2.0, cap=30.0) == 4.0
    assert compute_backoff_seconds(3, base=2.0, cap=30.0) == 8.0
    assert compute_backoff_seconds(10, base=2.0, cap=30.0) == 30.0


async def test_idempotency_key_replays_same_job(client: AsyncClient, sample_user: dict) -> None:
    payload = {
        "user_id": sample_user["id"],
        "job_type": "report_aggregation",
        "priority": 7,
        "payload": {"records": 250, "region": "APAC"},
    }
    headers = {"Idempotency-Key": "batch-2026-12-21-001"}

    first = await client.post("/api/v1/jobs", json=payload, headers=headers)
    assert first.status_code == 201
    assert "X-Idempotent-Replayed" not in first.headers

    replay = await client.post("/api/v1/jobs", json=payload, headers=headers)
    assert replay.status_code == 200
    assert replay.headers["X-Idempotent-Replayed"] == "true"
    assert replay.json()["id"] == first.json()["id"]

    listing = await client.get("/api/v1/jobs")
    assert listing.json()["total"] == 1


async def test_idempotency_key_with_different_payload_returns_409(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    headers = {"Idempotency-Key": "dedupe-key-conflict"}
    first = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "report_aggregation", "payload": {"n": 1}},
        headers=headers,
    )
    assert first.status_code == 201

    conflict = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "report_aggregation", "payload": {"n": 2}},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "IDEMPOTENCY_KEY_CONFLICT"


async def test_retry_exponential_backoff_and_terminal_failure(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    created = await client.post(
        "/api/v1/jobs",
        json={
            "user_id": sample_user["id"],
            "job_type": "webhook_dispatch",
            "max_retries": 2,
        },
    )
    job_id = created.json()["id"]

    # Attempt 1 fails -> rescheduled to pending with ~2s backoff
    await client.post(f"/api/v1/jobs/{job_id}/start")
    f1 = await client.post(f"/api/v1/jobs/{job_id}/fail", json={"error_message": "502 Bad Gateway"})
    assert f1.status_code == 200
    body1 = f1.json()
    assert body1["status"] == "pending"
    assert body1["attempt_count"] == 1
    assert body1["next_retry_at"] is not None
    t1 = datetime.fromisoformat(body1["next_retry_at"])

    # Attempt 2 fails -> rescheduled to pending with ~4s backoff (later than attempt 1)
    await client.post(f"/api/v1/jobs/{job_id}/start")
    f2 = await client.post(f"/api/v1/jobs/{job_id}/fail", json={"error_message": "503 Unavailable"})
    assert f2.status_code == 200
    body2 = f2.json()
    assert body2["status"] == "pending"
    assert body2["attempt_count"] == 2
    t2 = datetime.fromisoformat(body2["next_retry_at"])
    assert t2 > t1

    # Attempt 3 fails -> retries exhausted, terminal FAILED
    await client.post(f"/api/v1/jobs/{job_id}/start")
    f3 = await client.post(f"/api/v1/jobs/{job_id}/fail", json={"error_message": "Timeout"})
    assert f3.status_code == 200
    body3 = f3.json()
    assert body3["status"] == "failed"
    assert body3["attempt_count"] == 3
    assert body3["next_retry_at"] is None
    assert body3["finished_at"] is not None

    detail = await client.get(f"/api/v1/jobs/{job_id}")
    statuses = [e["new_status"] for e in detail.json()["events"]]
    assert statuses == ["pending", "running", "pending", "running", "pending", "running", "failed"]


async def test_run_endpoint_executes_success_and_simulated_failure(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    ok_job = await client.post(
        "/api/v1/jobs",
        json={
            "user_id": sample_user["id"],
            "job_type": "report_aggregation",
            "payload": {"records": 420},
        },
    )
    run_ok = await client.post(f"/api/v1/jobs/{ok_job.json()['id']}/run")
    assert run_ok.status_code == 200
    assert run_ok.json()["status"] == "succeeded"
    assert run_ok.json()["result"] == {"records_aggregated": 420, "status": "aggregated"}

    flaky_job = await client.post(
        "/api/v1/jobs",
        json={
            "user_id": sample_user["id"],
            "job_type": "csv_data_export",
            "max_retries": 1,
            "payload": {"simulate_failure": True},
        },
    )
    run_fail = await client.post(f"/api/v1/jobs/{flaky_job.json()['id']}/run")
    assert run_fail.status_code == 200
    assert run_fail.json()["status"] == "pending"
    assert run_fail.json()["attempt_count"] == 1
    assert run_fail.json()["next_retry_at"] is not None
