from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from environment variables or a .env file."""

    model_config = SettingsConfigDict(env_prefix="TECH_EDGE_", env_file=".env", extra="ignore")

    app_name: str = "Tech Edge"


@lru_cache
def get_settings() -> Settings:
    return Settings()
