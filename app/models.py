from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings


class User(BaseModel):
    """The person or app making the request."""

    id: int
    name: str


class Session(BaseModel):
    """One login on one browser, stored in Redis."""

    user: User
    created_at: float  # unix time


class ApiKeyLogin(BaseModel):
    api_key: str


class Me(BaseModel):
    """What GET /auth/me returns."""

    user: User | None  # None = not logged in
    google_login: bool
    max_input_chars: int


class ChatMessage(BaseModel):
    id: int
    role: str
    text: str
    created_at: datetime
    status: str  # questions: waiting, processing, done or failed; replies: always done
    error: str | None  # why it failed, written for the user
    reply_to: int | None  # replies only: the id of the question
    client_message_id: str | None


class ConversationItem(BaseModel):
    """One line in the list of chats."""

    id: str
    title: str
    updated_at: datetime


class ConversationDetail(ConversationItem):
    messages: list[ChatMessage]


class ChatRequest(BaseModel):
    """What the client sends to POST /chat."""

    # Reject unknown fields: a typo like "conversationId" gives a clear 422 instead of being silently ignored.
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=get_settings().max_input_chars)
    # Leave out to start a new conversation; send the id from an earlier response to continue it.
    conversation_id: str | None = None
    # A random id made by the client. If the same request is sent again after a network problem,
    # the server recognizes it and does not save the message twice.
    client_message_id: str | None = Field(default=None, min_length=8, max_length=64)


class QueuedMessage(BaseModel):
    """What POST /messages returns."""

    conversation_id: str
    message_id: int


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
