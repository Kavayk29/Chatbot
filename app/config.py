import secrets
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration, read from environment variables or the .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "LLM Gateway"
    gemini_api_key: str = Field(min_length=1)
    gemini_model: str = "gemini-2.5-flash"
    max_input_chars: int = 4000
    # Reliability. The time limits must add up to less than lock_ttl_seconds, or a slow chat would lose its lock.
    llm_timeout_seconds: float = 30.0  # one attempt, or the wait for the next piece of a stream
    llm_max_retries: int = 3  # extra attempts after the first one, for temporary errors only
    llm_retry_base_seconds: float = 1.0  # waits about 1, 2, 4 seconds between attempts
    llm_total_timeout_seconds: float = 60.0  # a full reply (or a stream's first word), including all retries
    llm_stream_max_seconds: float = 90.0  # a whole streamed reply
    summary_timeout_seconds: float = 20.0  # summarizing old messages, including retries
    # Conversation history.
    history_max_tokens: int = 8000
    system_instruction: str = "You are a helpful assistant. Answer clearly and concisely."
    # Rolling summary of old messages: its size cap, and how far to trim once the budget is exceeded.
    summary_max_tokens: int = 500
    history_trim_target_ratio: float = 0.5  # trim down to 50% of the budget, so summaries are rare
    # Storage. Local defaults match docker-compose.yml; deployed values come from env variables.
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://gateway:gateway_local@localhost:5432/gateway"
    hot_ttl_seconds: int = 24 * 60 * 60  # an unused chat leaves the Redis cache after this; Postgres still has it
    chat_retention_days: int = 30  # chats not used for this many days are deleted
    lock_ttl_seconds: int = 120  # longest a single message may hold its conversation's lock
    # Web login. Google login is on when both Google values are set (Google Cloud Console > OAuth client).
    base_url: str = "http://localhost:8000"  # the address users open; Google returns them to {base_url}/auth/callback
    google_client_id: str = ""
    google_client_secret: str = ""
    cookie_secure: bool = False  # must be true when deployed (HTTPS)
    session_idle_seconds: int = 7 * 24 * 60 * 60  # logged out after this long without activity
    session_max_seconds: int = 30 * 24 * 60 * 60  # must log in again after this, even if active
    # Signs the short-lived cookie that protects the trip to Google. Set a fixed value when running several servers.
    oauth_state_secret: str = Field(default_factory=lambda: secrets.token_urlsafe(32))

    @property
    def google_login_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)


@lru_cache
def get_settings() -> Settings:
    """Build Settings once and reuse it (the .env file is read only on the first call)."""
    return Settings()
