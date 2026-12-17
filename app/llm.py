from collections.abc import AsyncIterator

from google import genai
from google.genai import types

from app.config import get_settings
from app.history import Conversation, Message
from app.models import Usage

settings = get_settings()

# One client for the whole app, reused by every request.
# The timeout is in milliseconds.
client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(timeout=int(settings.llm_timeout_seconds * 1000)),
)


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


async def generate_reply(conversation: Conversation) -> tuple[str, Usage]:
    """Send the conversation to Gemini and return the reply plus token usage."""
    contents, config = _build_request(conversation)
    response = await client.aio.models.generate_content(
        model=settings.gemini_model,
        contents=contents,
        config=config,
    )
    usage = response.usage_metadata
    return response.text or "", Usage(
        input_tokens=usage.prompt_token_count or 0,
        output_tokens=usage.candidates_token_count or 0,
    )


async def stream_reply(conversation: Conversation) -> AsyncIterator[str]:
    """Yield the reply from Gemini piece by piece, as soon as each piece arrives."""
    contents, config = _build_request(conversation)
    stream = await client.aio.models.generate_content_stream(
        model=settings.gemini_model,
        contents=contents,
        config=config,
    )
    async for chunk in stream:
        if chunk.text:
            yield chunk.text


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
    response = await client.aio.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=settings.summary_max_tokens,
        ),
    )
    return (response.text or "").strip()
