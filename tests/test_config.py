from pathlib import Path

import pytest

from tech_edge.config import Settings


def test_empty_values_fall_back_to_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("EXTRACTION_WORKERS=\nLLM_PROVIDER=\nLLM_API_KEY=\nMAX_FETCH_ATTEMPTS=5\n")
    monkeypatch.delenv("EXTRACTION_WORKERS", raising=False)
    settings = Settings(_env_file=env_file)
    assert settings.extraction_workers is None
    assert settings.llm_provider == "anthropic"
    assert settings.llm_api_key is None
    assert settings.max_fetch_attempts == 5


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (
            "postgres://u:p@db.example:5432/app?sslmode=require",
            "postgresql+asyncpg://u:p@db.example:5432/app?ssl=require",
        ),
        ("postgresql://u:p@db:5432/app", "postgresql+asyncpg://u:p@db:5432/app"),
        ("postgresql+asyncpg://u:p@db:5432/app", "postgresql+asyncpg://u:p@db:5432/app"),
        (
            "postgresql+asyncpg://u:p@db/app?sslmode=disable&ssl=require",
            "postgresql+asyncpg://u:p@db/app?ssl=require",
        ),
        (
            "postgresql://u:p@ep-x.aws.neon.tech/neondb?sslmode=require&channel_binding=require",
            "postgresql+asyncpg://u:p@ep-x.aws.neon.tech/neondb?ssl=require",
        ),
    ],
)
def test_provider_database_urls_are_made_asyncpg_ready(given: str, expected: str) -> None:
    settings = Settings(_env_file=None, database_url=given)
    assert settings.database_url is not None
    assert settings.database_url.get_secret_value() == expected
