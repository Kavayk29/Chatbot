from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings


class ChatRequest(BaseModel):
    """What the client sends to POST /chat."""

    # Reject unknown fields: a typo like "conversationId" gives a clear 422 instead of being silently ignored.
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=get_settings().max_input_chars)
    # Leave out to start a new conversation; send the id from an earlier response to continue it.
    conversation_id: str | None = None


class Usage(BaseModel):
    """Token counts reported by the LLM provider (tokens = what we pay for)."""

    input_tokens: int
    output_tokens: int


class ChatResponse(BaseModel):
    """What POST /chat returns."""

    conversation_id: str
    reply: str
    model: str
    usage: Usage
