"""Shared async fixtures with isolated per-test SQLite databases."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import DatabaseManager, get_session
from app.main import app


@pytest.fixture
async def db_mgr(tmp_path: Path) -> AsyncIterator[DatabaseManager]:
    db_file = tmp_path / "test_jobhub.db"
    manager = DatabaseManager(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await manager.create_schema()
    yield manager
    await manager.dispose()


@pytest.fixture
async def client(db_mgr: DatabaseManager) -> AsyncIterator[AsyncClient]:
    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        async with db_mgr.session_factory() as session:
            yield session

    def _override_get_settings() -> Settings:
        return Settings(
            environment="test",
            database_url=str(db_mgr.engine.url),
            base_backoff_seconds=2.0,
            max_backoff_seconds=30.0,
        )

    app.dependency_overrides[get_session] = _override_get_session
    app.dependency_overrides[get_settings] = _override_get_settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
    app.dependency_overrides.clear()


@pytest.fixture
async def sample_user(client: AsyncClient) -> dict:
    resp = await client.post(
        "/api/v1/users",
        json={"email": "Alice@Example.com", "full_name": "Alice Martin", "role": "analyst"},
    )
    assert resp.status_code == 201
    return resp.json()
