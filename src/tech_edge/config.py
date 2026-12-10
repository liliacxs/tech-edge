from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from environment variables or a .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Tech Edge"
    user_agent: str = "TechEdgeBot/0.1"

    # Concurrency: a global cap plus a per-host cap so no single site gets hammered.
    max_concurrent_fetches: int = Field(default=10, gt=0)
    max_concurrent_fetches_per_host: int = Field(default=2, gt=0)

    # Timeouts in seconds. The total timeout bounds one whole attempt, including a slow body.
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    read_timeout_seconds: float = Field(default=15.0, gt=0)
    total_fetch_timeout_seconds: float = Field(default=30.0, gt=0)
    max_redirects: int = Field(default=5, ge=0)

    # Retries for transient failures, with exponential backoff and full jitter.
    max_fetch_attempts: int = Field(default=3, gt=0)
    retry_base_delay_seconds: float = Field(default=1.0, ge=0)
    retry_max_delay_seconds: float = Field(default=10.0, ge=0)

    # Size limits.
    max_response_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_extracted_chars: int = Field(default=20_000, gt=0)

    # How long shutdown waits for in-flight batches before cancelling them.
    shutdown_grace_seconds: float = Field(default=10.0, ge=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
