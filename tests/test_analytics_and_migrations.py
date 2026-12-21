"""Tests for pagination, filtering, SQL-injection safety, analytics, and Alembic."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from httpx import AsyncClient


async def test_pagination_filtering_and_sql_injection_safety(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    for idx in range(5):
        jtype = "report_aggregation" if idx < 3 else "csv_data_export"
        created = await client.post(
            "/api/v1/jobs",
            json={"user_id": sample_user["id"], "job_type": jtype, "payload": {"idx": idx}},
        )
        if idx == 0:
            await client.post(f"/api/v1/jobs/{created.json()['id']}/run")

    page1 = await client.get("/api/v1/jobs?limit=2&offset=0")
    assert page1.status_code == 200
    assert page1.json()["total"] == 5
    assert len(page1.json()["items"]) == 2

    page2 = await client.get("/api/v1/jobs?limit=2&offset=2")
    assert len(page2.json()["items"]) == 2
    ids_p1 = {item["id"] for item in page1.json()["items"]}
    ids_p2 = {item["id"] for item in page2.json()["items"]}
    assert ids_p1.isdisjoint(ids_p2)

    filtered = await client.get("/api/v1/jobs?status=pending&job_type=report_aggregation")
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2

    # Parameterized filter query safely neutralizes SQL injection attempts.
    sqli = await client.get("/api/v1/jobs", params={"job_type": "report' OR '1'='1"})
    assert sqli.status_code == 200
    assert sqli.json()["total"] == 0

    # Confirm table survived intact.
    after = await client.get("/api/v1/jobs")
    assert after.json()["total"] == 5


async def test_analytics_summary_empty_and_populated(
    client: AsyncClient,
    sample_user: dict,
) -> None:
    empty = await client.get("/api/v1/analytics/summary")
    assert empty.status_code == 200
    assert empty.json()["total_jobs"] == 0
    assert empty.json()["success_rate"] == 0.0
    assert empty.json()["avg_duration_ms"] is None

    # 2 succeeded jobs
    for _ in range(2):
        r = await client.post(
            "/api/v1/jobs",
            json={"user_id": sample_user["id"], "job_type": "report_aggregation"},
        )
        await client.post(f"/api/v1/jobs/{r.json()['id']}/run")

    # 1 failed job (max_retries=0)
    rf = await client.post(
        "/api/v1/jobs",
        json={
            "user_id": sample_user["id"],
            "job_type": "webhook_dispatch",
            "max_retries": 0,
            "payload": {"simulate_failure": True},
        },
    )
    await client.post(f"/api/v1/jobs/{rf.json()['id']}/run")

    # 1 cancelled job
    rc = await client.post(
        "/api/v1/jobs",
        json={"user_id": sample_user["id"], "job_type": "csv_data_export"},
    )
    await client.post(f"/api/v1/jobs/{rc.json()['id']}/cancel", json={"reason": "Obsolete"})

    summary = await client.get("/api/v1/analytics/summary")
    assert summary.status_code == 200
    data = summary.json()
    assert data["total_jobs"] == 4
    assert data["by_status"] == {"succeeded": 2, "failed": 1, "cancelled": 1}
    assert data["by_job_type"] == {
        "report_aggregation": 2,
        "webhook_dispatch": 1,
        "csv_data_export": 1,
    }
    assert data["success_rate"] == round(2 / 3, 4)
    assert data["avg_attempts"] == 0.75
    assert data["avg_duration_ms"] is not None
    assert data["avg_duration_ms"] >= 0.0


def test_alembic_upgrade_downgrade_cycle(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    db_file = tmp_path / "alembic_check.db"
    env = os.environ.copy()
    env["JOBHUB_DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    for cmd in [
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        [sys.executable, "-m", "alembic", "upgrade", "head"],
    ]:
        proc = subprocess.run(cmd, cwd=repo_root, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, f"{cmd} failed:\n{proc.stderr}"
    assert db_file.exists()
