"""Application settings, read from environment variables (see docker-compose.yml)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./vantrace.db"
    scoring_model_url: str = "http://localhost:8001"
    # Shared rate-limit counters. If unset, an in-memory limiter is used (one API process only).
    redis_url: str | None = None

    # Latency budget. The whole POST /v1/transactions must answer within 150 ms,
    # so we only wait this long (measured from the start of the request) for the model.
    model_sync_timeout_ms: int = 120
    # Timeout for one model call made in the background, after we have already responded.
    model_background_timeout_s: float = 6.0
    # How many times the background retries a model call before giving up.
    model_max_attempts: int = 5
    # Decision used when the model cannot answer in time and no rule declined.
    # "review" is the fail-safe default for a compliance product.
    model_fallback_decision: str = "review"

    webhook_timeout_s: float = 5.0
    webhook_max_attempts: int = 8

    worker_poll_interval_s: float = 1.0
    run_worker: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()