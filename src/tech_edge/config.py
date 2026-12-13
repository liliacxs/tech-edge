from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import make_url

MIN_API_KEY_LENGTH = 16

# libpq connection options that asyncpg.connect has no keyword argument for.
LIBPQ_ONLY_PARAMS = ("channel_binding", "gssencmode", "target_session_attrs")


def asyncpg_url(url: str) -> str:
    """Rewrite a Postgres URL as hosting providers give it into one asyncpg accepts.

    Providers hand out ``postgres://…?sslmode=require``. SQLAlchemy needs the
    ``postgresql+asyncpg`` driver name, and asyncpg takes ``ssl`` rather than libpq's
    ``sslmode`` (SQLAlchemy passes query parameters straight to asyncpg.connect).
    libpq-only options asyncpg has no argument for, such as Neon's
    ``channel_binding=require``, are dropped: asyncpg.connect would reject them.
    """
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    parsed = parsed.difference_update_query(LIBPQ_ONLY_PARAMS)
    sslmode = parsed.query.get("sslmode")
    if sslmode is not None:
        mode = sslmode[-1] if isinstance(sslmode, tuple) else sslmode
        parsed = parsed.difference_update_query(["sslmode"])
        if "ssl" not in parsed.query:
            parsed = parsed.update_query_dict({"ssl": mode})
    return parsed.render_as_string(hide_password=False)


class Settings(BaseSettings):
    """Application settings, read from environment variables or a .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    app_name: str = "Tech Edge"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    user_agent: str = "TechEdgeBot/0.1"

    # Concurrency: a global cap plus a per-host cap so no single site gets hammered.
    max_concurrent_fetches: int = Field(default=10, gt=0)
    max_concurrent_fetches_per_host: int = Field(default=2, gt=0)

    # Timeouts in seconds. The total timeout bounds one whole attempt, including a slow body.
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    read_timeout_seconds: float = Field(default=15.0, gt=0)
    total_fetch_timeout_seconds: float = Field(default=30.0, gt=0)
    max_redirects: int = Field(default=5, ge=0)

    # SSRF protection: only these ports may be fetched. Private, loopback, link-local
    # and cloud metadata addresses are always refused.
    allowed_ports: list[int] = Field(default=[80, 443], min_length=1)

    # Retries for transient failures, with exponential backoff and full jitter.
    max_fetch_attempts: int = Field(default=3, gt=0)
    retry_base_delay_seconds: float = Field(default=1.0, ge=0)
    retry_max_delay_seconds: float = Field(default=10.0, ge=0)

    # Size limits. URLs per batch is read once at startup, when the API schema is built.
    max_urls_per_batch: int = Field(default=10, gt=0)
    max_response_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_extracted_chars: int = Field(default=20_000, gt=0)

    # Extraction runs in a worker pool. "auto" uses processes on a normal Python build
    # and threads on a free-threaded one. Workers default to the number of CPUs.
    extraction_executor: Literal["auto", "process", "thread"] = "auto"
    extraction_workers: int | None = Field(default=None, gt=0)

    # Analysis. "auto" uses the LLM when LLM_API_KEY is set and the offline mock
    # otherwise; "mock" and "llm" force one. LLM_PROVIDER picks the adapter
    # (see analysis/factory.py); LLM_MODEL defaults to that provider's default model.
    # LLM_BASE_URL points the provider's SDK at a gateway or proxy instead.
    analyser: Literal["auto", "mock", "llm"] = "auto"
    llm_provider: str = "anthropic"
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_max_attempts: int = Field(default=3, gt=0)
    llm_max_repair_attempts: int = Field(default=1, ge=0)
    max_concurrent_analyses: int = Field(default=4, gt=0)

    # PostgreSQL, e.g. postgresql+asyncpg://user:password@localhost:5432/tech_edge.
    # Required to run the server; optional here so tools and tests can load settings.
    database_url: SecretStr | None = None
    database_pool_size: int = Field(default=10, gt=0)

    # Job queue. A worker holds up to max_articles_in_flight articles on leases of
    # lease_seconds, extended while it works; a crashed worker's articles are claimed
    # again once its leases expire. article_timeout_seconds bounds one article's whole
    # pipeline, retries and waiting for an analysis slot included.
    max_articles_in_flight: int = Field(default=20, gt=0)
    lease_seconds: float = Field(default=60.0, gt=0)
    queue_poll_seconds: float = Field(default=2.0, gt=0)
    article_timeout_seconds: float = Field(default=600.0, gt=0)

    # How long shutdown waits for in-flight batches before cancelling them.
    shutdown_grace_seconds: float = Field(default=10.0, ge=0)

    # API access. With API_KEY set, every /api/v1 request must send it in the X-API-Key
    # header; without it the check is off (local development). REQUIRE_API_KEY=true
    # refuses to start without a key, so a deployment cannot be left open by mistake.
    api_key: SecretStr | None = None
    require_api_key: bool = False

    @field_validator("database_url")
    @classmethod
    def _asyncpg_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        return SecretStr(asyncpg_url(value.get_secret_value())) if value else None

    @model_validator(mode="after")
    def _check_api_key(self) -> Self:
        if self.api_key is None:
            if self.require_api_key:
                raise ValueError("REQUIRE_API_KEY is true but API_KEY is not set")
        elif len(self.api_key.get_secret_value()) < MIN_API_KEY_LENGTH:
            raise ValueError(f"API_KEY must be at least {MIN_API_KEY_LENGTH} characters")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
