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
