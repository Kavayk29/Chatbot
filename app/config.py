import secrets
from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration, read from environment variables or the .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "LLM Gateway"
    gemini_api_key: str = Field(min_length=1)
    gemini_model: str = "gemini-2.5-flash"
    max_input_chars: int = 4000
    # Prices per 1M tokens in USD, from https://ai.google.dev/gemini-api/docs/pricing (paid tier).
    # Output includes the model's thinking tokens. Update both when you change GEMINI_MODEL.
    gemini_input_price_per_million: float = 0.30
    gemini_output_price_per_million: float = 2.50
    # Logs go to stdout. "json" for deployed servers (log tools read it), "text" to read in your terminal.
    log_format: Literal["text", "json"] = "text"
    log_level: str = "INFO"
    # Gemini calls. No browser waits on them (the worker makes them), so long answers get enough time.
    llm_timeout_seconds: float = 60.0  # one attempt, or the wait for the next piece of a stream
    llm_max_retries: int = 3  # extra attempts after the first one, for temporary errors only
    llm_retry_base_seconds: float = 1.0  # waits about 1, 2, 4 seconds between attempts
    llm_total_timeout_seconds: float = 120.0  # the first word of a reply, including all retries
    llm_stream_max_seconds: float = 300.0  # a whole reply
    summary_timeout_seconds: float = 20.0  # summarizing old messages, including retries
    # The message queue and its workers.
    # true: the API also runs the worker in its own process. For a single free server (the demo).
    # false: run workers separately with `python -m app.worker`, so they scale on their own.
    run_worker_in_api: bool = False
    worker_concurrency: int = Field(default=10, ge=1)  # chats that one worker answers at the same time
    worker_shutdown_seconds: float = 20.0  # a stopping worker may finish its answers for this long
    lease_seconds: float = 30.0  # a worker that is silent for this long is considered dead
    message_max_attempts: int = 3  # for answers that break off halfway or whose worker died
    queue_poll_seconds: float = 2.0  # workers are notified of new messages; this check is the safety net
    queue_max_per_user: int = 20  # unanswered messages one user may have; every one costs a Gemini call
    chat_wait_seconds: float = 300.0  # how long POST /chat and /chat/stream wait for the answer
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
    live_max_connections: int = 1000  # each open chat page holds one Redis connection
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
