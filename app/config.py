"""Application settings loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration controlled via ``JOBHUB_*`` environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="JOBHUB_",
        extra="ignore",
    )

    app_name: str = "FastAPI Async Job Hub"
    environment: str = "development"
    database_url: str = "sqlite+aiosqlite:///./jobhub.db"
    default_max_retries: int = 3
    base_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 300.0
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
