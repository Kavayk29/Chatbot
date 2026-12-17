from pydantic import BaseModel, Field

from app.config import get_settings


class ChatRequest(BaseModel):
    """What the client sends to POST /chat."""

    message: str = Field(min_length=1, max_length=get_settings().max_input_chars)


class Usage(BaseModel):
    """Token counts reported by the LLM provider (tokens = what we pay for)."""

    input_tokens: int
    output_tokens: int


class ChatResponse(BaseModel):
    """What POST /chat returns."""

    reply: str
    model: str
    usage: Usage
