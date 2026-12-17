from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration, read from environment variables or the .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "LLM Gateway"
    # Key that clients must send in the X-API-Key header.
    gateway_api_key: str = Field(min_length=8)
    # Key for the LLM provider (Google AI Studio).
    gemini_api_key: str = Field(min_length=1)
    gemini_model: str = "gemini-2.5-flash"
    # Production limits.
    max_input_chars: int = 4000
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 3


@lru_cache
def get_settings() -> Settings:
    """Build Settings once and reuse it (the .env file is read only on the first call)."""
    return Settings()
