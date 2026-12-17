from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration, read from environment variables or the .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "LLM Gateway"
    gateway_api_key: str = Field(min_length=8)
    gemini_api_key: str = Field(min_length=1)
    gemini_model: str = "gemini-2.5-flash"
    max_input_chars: int = 4000
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 3
    # Conversation history.
    history_max_tokens: int = 8000
    system_instruction: str = "You are a helpful assistant. Answer clearly and concisely."
    # Rolling summary of old messages: its size cap, and how far to trim once the budget is exceeded.
    summary_max_tokens: int = 500
    history_trim_target_ratio: float = 0.5  # trim down to 50% of the budget, so summaries are rare
    # Storage. Local defaults match docker-compose.yml; deployed values come from env variables.
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://gateway:gateway_local@localhost:5432/gateway"
    hot_idle_seconds: int = 30 * 60  # a chat idle this long is moved to the archive
    hot_ttl_seconds: int = 24 * 60 * 60  # safety net: Redis deletes hot keys after this, even if archiving failed
    archive_days: int = 30  # archived chats are kept this many days
    lock_ttl_seconds: int = 120  # longest a single message may hold its conversation's lock


@lru_cache
def get_settings() -> Settings:
    """Build Settings once and reuse it (the .env file is read only on the first call)."""
    return Settings()
