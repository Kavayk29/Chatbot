"""All calls to Gemini: the streamed reply and the summary.

Temporary failures are retried. If Gemini still fails, callers get an LLMError that is safe to show to the user.
"""

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar

import httpx2
from google import genai
from google.genai import errors, types

from app.config import get_settings
from app.history import Conversation, Message
from app.models import Usage

settings = get_settings()
logger = logging.getLogger(__name__)

# Too many requests, or a problem on Google's side. Other codes (400, 401, 403...) fail the same way every time.
TEMPORARY_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# One client for the whole app, reused by every request.
# The timeout is in milliseconds.
client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(timeout=int(settings.llm_timeout_seconds * 1000)),
)


class LLMError(Exception):
    """Gemini could not answer. The message is written for the user."""

    message = "The AI service is busy. Please try again in a moment."


class LLMTimeoutError(LLMError):
    message = "The AI service took too long to answer. Please try again."


class EmptyReplyError(LLMError):
    message = "The AI service gave no answer to this message. Please try again or change it."


def cost_usd(input_tokens: int, output_tokens: int) -> float:
    """What a call costs on the paid tier. output_tokens must include the thinking tokens."""
    return (
        input_tokens * settings.gemini_input_price_per_million
        + output_tokens * settings.gemini_output_price_per_million
    ) / 1_000_000


_spend: ContextVar[list[float] | None] = ContextVar("llm_spend", default=None)


def track_spend() -> list[float]:
    """Collect the cost of every summary made from now on in this task, so the worker can add it to the answer."""
    costs: list[float] = []
    _spend.set(costs)
    return costs


# ---------- Retries ----------

def _is_temporary(error: Exception) -> bool:
    if isinstance(error, errors.APIError):
        return error.code in TEMPORARY_STATUS_CODES
    return isinstance(error, (TimeoutError, httpx2.TransportError))  # too slow, or the connection broke


def _to_llm_error(error: Exception) -> LLMError:
    is_timeout = isinstance(error, (TimeoutError, httpx2.TimeoutException))
    return LLMTimeoutError() if is_timeout else LLMError()


async def _with_retries[T](call: Callable[[], Awaitable[T]], total_seconds: float) -> T:
    """Run call(), retrying temporary errors, for at most total_seconds in all.

    Waits longer after each failure (exponential backoff) plus a random part (jitter),
    so a struggling service gets time to recover and clients do not all come back at once.
    """
    attempts = settings.llm_max_retries + 1
    try:
        async with asyncio.timeout(total_seconds):
            for attempt in range(1, attempts + 1):
                try:
                    async with asyncio.timeout(settings.llm_timeout_seconds):
                        return await call()
                except Exception as error:
                    if not _is_temporary(error):
                        raise  # our own mistake, such as a wrong key
                    logger.warning("Gemini attempt %d of %d failed: %r", attempt, attempts, error)
                    if attempt == attempts:
                        raise _to_llm_error(error) from error
                backoff = settings.llm_retry_base_seconds * 2 ** (attempt - 1)
                await asyncio.sleep(backoff * random.uniform(0.75, 1.25))
    except TimeoutError as error:
        logger.warning("Gemini gave no answer within %s seconds", total_seconds)
        raise LLMTimeoutError() from error


# ---------- Calls ----------

def _build_request(conversation: Conversation) -> tuple[list[types.Content], types.GenerateContentConfig]:
    """Turn our conversation into what Gemini expects.

    - The messages become `contents`, each with its role ("user" or "model").
    - The system instruction carries the bot's rules plus the summary of older messages,
      so the summary is always the first thing the model reads.
    """
    contents = [
        types.Content(role=m.role, parts=[types.Part(text=m.text)]) for m in conversation.messages
    ]
    system = settings.system_instruction
    if conversation.summary:
        system += "\n\nSummary of the earlier conversation:\n" + conversation.summary
    return contents, types.GenerateContentConfig(system_instruction=system)


class ReplyStream:
    """The pieces of a reply. `usage` and `thinking_tokens` are complete once the last piece was read."""

    def __init__(self, deadline: float) -> None:
        self.usage = Usage(input_tokens=0, output_tokens=0)
        self.thinking_tokens = 0  # the model's hidden reasoning, billed as output but not in the reply
        self._deadline = deadline
        self.first = ""
        self._texts: AsyncIterator[str] | None = None

    async def open(self, contents: list[types.Content], config: types.GenerateContentConfig) -> None:
        """Start the reply and wait for its first words."""
        chunks = await client.aio.models.generate_content_stream(
            model=settings.gemini_model,
            contents=contents,
            config=config,
        )
        self._texts = self._read(chunks)
        self.first = await anext(self._texts, "")

    async def _read(self, chunks: AsyncIterator[types.GenerateContentResponse]) -> AsyncIterator[str]:
        async for chunk in chunks:
            if usage := chunk.usage_metadata:  # each chunk reports the totals so far
                self.usage = Usage(
                    input_tokens=usage.prompt_token_count or 0,
                    output_tokens=usage.candidates_token_count or 0,
                )
                self.thinking_tokens = usage.thoughts_token_count or 0
            if chunk.text:
                yield chunk.text

    async def __aiter__(self) -> AsyncIterator[str]:
        """Yield the first piece and then the rest. Raises LLMError if the stream breaks or gets stuck."""
        yield self.first
        while True:
            seconds_left = self._deadline - asyncio.get_running_loop().time()
            try:
                async with asyncio.timeout(min(settings.llm_timeout_seconds, seconds_left)):
                    piece = await anext(self._texts, None)
            except Exception as error:
                logger.warning("Gemini stream broke: %r", error)
                raise _to_llm_error(error) from error
            if piece is None:
                return
            yield piece


async def open_stream(conversation: Conversation) -> ReplyStream:
    """Ask Gemini and wait for the first words. Until they arrive, temporary failures are retried here."""
    contents, config = _build_request(conversation)
    stream = ReplyStream(asyncio.get_running_loop().time() + settings.llm_stream_max_seconds)
    await _with_retries(lambda: stream.open(contents, config), settings.llm_total_timeout_seconds)
    if not stream.first:  # for example, blocked by Gemini's safety filter
        raise EmptyReplyError()
    return stream


SUMMARY_PROMPT = """You maintain the running summary of a conversation between a user and an AI assistant.

Current summary (may be empty):
{summary}

Older messages to add to the summary:
{transcript}

Write the updated summary. Rules:
- Keep facts that may matter later: names, numbers, decisions, preferences, open questions.
- Drop greetings and small talk.
- Write in the third person ("The user ...").
- Keep it under {max_words} words."""


async def summarize(old_summary: str, messages: list[Message]) -> str:
    """Fold old messages into the running summary with one LLM call."""
    transcript = "\n".join(f"{m.role}: {m.text}" for m in messages)
    prompt = SUMMARY_PROMPT.format(
        summary=old_summary or "(empty)",
        transcript=transcript,
        max_words=settings.summary_max_tokens * 3 // 4,  # ~0.75 words per token
    )
    started = time.perf_counter()
    response = await _with_retries(
        lambda: client.aio.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                max_output_tokens=settings.summary_max_tokens,
            ),
        ),
        settings.summary_timeout_seconds,
    )
    usage = response.usage_metadata
    input_tokens = (usage.prompt_token_count or 0) if usage else 0
    output_tokens = ((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)) if usage else 0
    cost = cost_usd(input_tokens, output_tokens)
    if (costs := _spend.get()) is not None:
        costs.append(cost)
    logger.info(
        "summary",
        extra={
            "folded_messages": len(messages),
            "duration_ms": round((time.perf_counter() - started) * 1000),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": round(cost, 8),
        },
    )
    return (response.text or "").strip()
