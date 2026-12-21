# fastapi-async-job-hub

[![CI](https://github.com/Dottyl/fastapi-async-job-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/Dottyl/fastapi-async-job-hub/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-3776ab)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.0%20async-d71f00)
![License](https://img.shields.io/badge/license-MIT-green)

Production-style **Async Task Orchestration & SQL Analytics REST API** built with **Python 3.11+**, **FastAPI**, **SQLAlchemy 2.0 (async)**, **MySQL 8.0** (with SQLite/aiosqlite for fast local testing), **Alembic**, and **Pydantic v2**.

Designed to showcase clean layered backend architecture (`Router → Service → Repository → ORM`), safe idempotent writes via `Idempotency-Key`, exponential backoff retries, append-only audit trails, structured JSON logging, and automated CI (`ruff` + Alembic roundtrip + `pytest`).

## Key Features

- **Idempotent Job Submission (`Idempotency-Key`):** SHA-256 request fingerprinting ensures identical retries replay the original job (`200 OK` + `X-Idempotent-Replayed: true`) with zero duplicate rows, while reusing a key with a mismatched payload fails loudly (`409 Conflict`).
- **Explicit State Machine & Exponential Backoff Retries:** Enforces valid lifecycle transitions (`pending → running → succeeded | failed | cancelled`) with capped exponential retry scheduling `min(max_backoff, base * 2^(attempt - 1))`.
- **Append-Only Audit Trail (`job_events`):** Every status change records `previous_status`, `new_status`, `attempt`, `reason`, and structured `details`.
- **SQL Analytics & Safe Filtering:** Parameterized SQLAlchemy 2.0 queries for paginated listing, status/type/date filters, SQL-injection resistance, and `/api/v1/analytics/summary` aggregations.
- **Cross-Dialect UTC Consistency:** Custom `UTCDateTime` SQLAlchemy `TypeDecorator` guarantees timezone-aware UTC timestamps across both MySQL 8.0 and SQLite.
- **Observability & Error Handling:** Request correlation via `X-Request-ID`, structured JSON logs, centralized error envelopes (`ErrorResponse`), and database-verified `/health`.

## Database Schema

```mermaid
erDiagram
    USERS ||--o{ JOBS : owns
    JOBS ||--o{ JOB_EVENTS : records

    USERS {
        int id PK
        string email UK
        string full_name
        string role
        bool is_active
        datetime created_at
    }

    JOBS {
        int id PK
        int user_id FK
        string job_type
        string status
        int priority
        json payload
        json result
        string error_message
        string idempotency_key UK
        string request_fingerprint
        int attempt_count
        int max_retries
        datetime next_retry_at
        datetime started_at
        datetime finished_at
        datetime created_at
        datetime updated_at
    }

    JOB_EVENTS {
        int id PK
        int job_id FK
        string previous_status
        string new_status
        int attempt
        string reason
        json details
        datetime created_at
    }
```

## Job Lifecycle & Retry Flow

```mermaid
stateDiagram-v2
    [*] --> pending : POST /api/v1/jobs
    pending --> running : start / run
    pending --> cancelled : cancel
    running --> succeeded : complete
    running --> pending : fail (attempts <= max_retries, backoff)
    running --> failed : fail (retries exhausted)
    running --> cancelled : cancel
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

## Quickstart with Docker Compose (FastAPI + MySQL 8.0)

```bash
docker compose up --build
```

The container automatically applies `alembic upgrade head` once MySQL is healthy and serves:
- **Interactive OpenAPI Docs:** http://localhost:8000/docs
- **Healthcheck:** http://localhost:8000/health

## Local Development & Testing (SQLite / aiosqlite)

```bash
python -m pip install -r requirements.txt
python -m pip install -e . --no-build-isolation
alembic upgrade head
uvicorn app.main:app --reload
```

Run lint, migration roundtrip, and tests:

```bash
ruff check .
JOBHUB_DATABASE_URL=sqlite+aiosqlite:///./tmp_mig.db alembic upgrade head
JOBHUB_DATABASE_URL=sqlite+aiosqlite:///./tmp_mig.db alembic downgrade base
JOBHUB_DATABASE_URL=sqlite+aiosqlite:///./tmp_mig.db alembic upgrade head
pytest -v
```

## Example `curl` Workflow

```bash
# 1. Create a user
curl -s -X POST http://localhost:8000/api/v1/users \
  -H "Content-Type: application/json" \
  -d '{"email":"alice@example.com","full_name":"Alice Martin","role":"analyst"}'

# 2. Submit a job idempotently
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: batch-2026-12-21-001" \
  -d '{"user_id":1,"job_type":"report_aggregation","priority":7,"payload":{"records":1200}}'

# 3. Replay the exact request (returns HTTP 200 + X-Idempotent-Replayed: true)
curl -i -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: batch-2026-12-21-001" \
  -d '{"user_id":1,"job_type":"report_aggregation","priority":7,"payload":{"records":1200}}'

# 4. Run the job & inspect audit events
curl -s -X POST http://localhost:8000/api/v1/jobs/1/run
curl -s http://localhost:8000/api/v1/jobs/1

# 5. Filter paginated jobs & fetch SQL analytics summary
curl -s "http://localhost:8000/api/v1/jobs?status=succeeded&limit=10&offset=0"
curl -s http://localhost:8000/api/v1/analytics/summary
```

## Project Layout

```text
├── .github/workflows/ci.yml           # Ruff + Alembic roundtrip + pytest (Python 3.11 & 3.12)
├── alembic/
│   ├── env.py                         # Async SQLAlchemy 2.0 migration runner
│   └── versions/0001_initial_schema.py
├── app/
│   ├── config.py                      # Environment-driven Pydantic Settings
│   ├── database.py                    # Async engine, FK enforcement, session lifecycle
│   ├── main.py                        # FastAPI routes, middleware, JSON logs, error handlers
│   ├── models.py                      # users, jobs, job_events + UTCDateTime
│   ├── repository.py                  # Parameterized SQL queries & analytics aggregations
│   ├── schemas.py                     # Strict Pydantic v2 contracts
│   └── service.py                     # State machine, idempotency & retry backoff
├── tests/
│   ├── conftest.py
│   ├── test_analytics_and_migrations.py
│   ├── test_idempotency_and_retries.py
│   └── test_users_and_jobs.py
├── Dockerfile
├── docker-compose.yml                 # FastAPI + MySQL 8.0 stack
├── alembic.ini
├── pyproject.toml
└── requirements.txt
```

## License

MIT License — © 2026 Danila Domchenkov.
