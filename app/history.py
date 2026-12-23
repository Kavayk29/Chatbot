"""Conversation history logic: message format, token estimates and trimming.

This file knows nothing about Gemini or Redis, so it stays easy to test and reuse.
"""

import math
from typing import Literal

from pydantic import BaseModel, Field

# Rough rule for English text: 1 token is about 4 characters.
CHARS_PER_TOKEN = 4


class Message(BaseModel):
    """One turn in a conversation."""

    role: Literal["user", "model"]  # "user" = the human, "model" = the LLM's reply
    text: str


class Conversation(BaseModel):
    """What the LLM gets: the rolling summary of old messages plus the recent messages, word for word.

    Postgres keeps every message, including the summarized ones, so the user can still read them.
    """

    owner_id: int  # the user this chat belongs to
    summary: str = ""
    summarized_count: int = 0  # how many of the oldest messages the summary replaces
    version: int = 0  # goes up with every saved answer; shows whether the cached copy is up to date
    messages: list[Message] = Field(default_factory=list)


def estimate_tokens(text: str) -> int:
    """Cheap token estimate without calling the provider (exact counting costs an API call)."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def total_tokens(messages: list[Message]) -> int:
    return sum(estimate_tokens(m.text) for m in messages)


def split_for_summary(
    messages: list[Message],
    summary: str,
    max_tokens: int,
    target_tokens: int,
) -> tuple[list[Message], list[Message]]:
    """Decide which old messages to fold into the summary.

    Returns (to_fold, to_keep):
    - If summary + messages fit max_tokens, nothing is folded: ([], messages).
    - Otherwise the oldest pairs are moved to to_fold until summary + to_keep fit target_tokens.
      Trimming below the limit (to the target) means the next summary is needed only after
      several more messages, not on every message.
    The newest message is always kept, and pairs (user + model reply) stay together.
    """
    if estimate_tokens(summary) + total_tokens(messages) <= max_tokens:
        return [], list(messages)

    to_fold: list[Message] = []
    to_keep = list(messages)
    while len(to_keep) > 1 and estimate_tokens(summary) + total_tokens(to_keep) > target_tokens:
        to_fold.append(to_keep.pop(0))
        if to_keep and to_keep[0].role == "model":
            to_fold.append(to_keep.pop(0))
    return to_fold, to_keep
