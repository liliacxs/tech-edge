import pytest
from pydantic import SecretStr

from tech_edge.analysis.factory import LLM_PROVIDERS, build_analyser
from tech_edge.analysis.llm import LLMAnalyser
from tech_edge.analysis.mock import MockAnalyser
from tech_edge.config import Settings


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_without_a_key_the_mock_is_used() -> None:
    assert isinstance(build_analyser(settings()), MockAnalyser)


def test_with_a_key_the_llm_is_used() -> None:
    analyser = build_analyser(settings(llm_api_key=SecretStr("sk-test")))
    assert isinstance(analyser, LLMAnalyser)


def test_mock_can_be_forced_even_with_a_key() -> None:
    forced = settings(analyser="mock", llm_api_key=SecretStr("sk-test"))
    assert isinstance(build_analyser(forced), MockAnalyser)


def test_forcing_the_llm_without_a_key_fails_at_startup() -> None:
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        build_analyser(settings(analyser="llm"))


def test_unknown_provider_fails_at_startup() -> None:
    with pytest.raises(ValueError, match="available: anthropic"):
        build_analyser(settings(llm_provider="nope", llm_api_key=SecretStr("sk-test")))


def test_claude_is_registered_as_the_default_provider() -> None:
    assert settings().llm_provider == "anthropic"
    assert "anthropic" in LLM_PROVIDERS
