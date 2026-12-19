import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.auth import get_current_user
from app.chat_service import Turn, finish_turn, release_turn, start_turn
from app.config import get_settings
from app.llm import LLMError, generate_reply, open_stream
from app.models import ChatResponse

settings = get_settings()
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/chat",
    tags=["chat"],
    dependencies=[Depends(get_current_user)],
)


@router.post("", response_model=ChatResponse)
async def chat(turn: Turn = Depends(start_turn)) -> ChatResponse:
    """Send one message to the LLM and return the reply plus token usage.

    Leave out conversation_id to start a new conversation; send it back to continue one.
    """
    try:
        reply, usage = await generate_reply(turn.conversation)
        await finish_turn(turn, reply)
    finally:
        await release_turn(turn)
    return ChatResponse(
        conversation_id=turn.conversation_id,
        reply=reply,
        model=settings.gemini_model,
        usage=usage,
    )


async def start_reply(turn: Turn = Depends(start_turn)) -> AsyncIterator[str]:
    """Wait for the first words. Runs before the response starts, so a failure here is a real 503 or 504."""
    try:
        return await open_stream(turn.conversation)
    except BaseException:
        await release_turn(turn)  # never leave the chat locked after an error
        raise


@router.post("/stream", response_class=EventSourceResponse)
async def chat_stream(
    request: Request,
    turn: Turn = Depends(start_turn),
    reply: AsyncIterator[str] = Depends(start_reply),
):
    """Send one message to the LLM and stream the reply back as Server-Sent Events.

    The first event (event: conversation) carries the conversation_id.
    The dependencies run first, so a 404, 409, 503 or 504 is returned before the stream begins.
    If something fails later, the last event is "event: error" and the turn is not saved.
    """
    try:
        yield ServerSentEvent(event="conversation", data={"conversation_id": turn.conversation_id})
        pieces: list[str] = []
        async for piece in reply:
            # Stop calling Gemini if the user has closed the connection.
            if await request.is_disconnected():
                return  # the unfinished answer is not saved
            pieces.append(piece)
            # FastAPI adds "data: ", JSON-encodes the text (safe newlines) and ends the event.
            yield piece
        await finish_turn(turn, "".join(pieces))
        # Tell the client the answer is complete.
        yield ServerSentEvent(raw_data="[DONE]")
    except Exception as error:
        # The 200 was already sent, so the only way to report the problem is an event in the stream.
        if not isinstance(error, LLMError):
            logger.exception("Streaming a reply failed")
        detail = error.message if isinstance(error, LLMError) else "Something went wrong. Please try again."
        yield ServerSentEvent(event="error", data={"detail": detail})
    finally:
        await release_turn(turn)
