from collections.abc import AsyncIterator

from google import genai
from google.genai import types

from app.config import get_settings
from app.models import ChatResponse, Usage

settings = get_settings()

# One client for the whole app, reused by every request.
# The timeout is in milliseconds.
client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(timeout=int(settings.llm_timeout_seconds * 1000)),
)


async def generate_reply(message: str) -> ChatResponse:
    """Send one message to Gemini and return the reply plus token usage."""
    response = await client.aio.models.generate_content(
        model=settings.gemini_model,
        contents=message,
    )
    usage = response.usage_metadata
    return ChatResponse(
        reply=response.text or "",
        model=settings.gemini_model,
        usage=Usage(
            input_tokens=usage.prompt_token_count or 0,
            output_tokens=usage.candidates_token_count or 0,
        ),
    )


async def stream_reply(message: str) -> AsyncIterator[str]:
    """Yield the reply from Gemini piece by piece, as soon as each piece arrives."""
    stream = await client.aio.models.generate_content_stream(
        model=settings.gemini_model,
        contents=message,
    )
    async for chunk in stream:
        if chunk.text:
            yield chunk.text
