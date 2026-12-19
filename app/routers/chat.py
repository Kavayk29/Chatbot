from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.auth import get_current_user
from app.chat_service import Turn, finish_turn, release_turn, start_turn
from app.config import get_settings
from app.llm import generate_reply, stream_reply
from app.models import ChatResponse

settings = get_settings()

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


@router.post("/stream", response_class=EventSourceResponse)
async def chat_stream(request: Request, turn: Turn = Depends(start_turn)):
    """Send one message to the LLM and stream the reply back as Server-Sent Events.

    The first event (event: conversation) carries the conversation_id.
    start_turn runs as a dependency, so a 404 or 409 is returned before the stream begins.
    """
    try:
        yield ServerSentEvent(event="conversation", data={"conversation_id": turn.conversation_id})
        pieces: list[str] = []
        async for piece in stream_reply(turn.conversation):
            # Stop calling Gemini if the user has closed the connection.
            if await request.is_disconnected():
                return  # the unfinished answer is not saved
            pieces.append(piece)
            # FastAPI adds "data: ", JSON-encodes the text (safe newlines) and ends the event.
            yield piece
        await finish_turn(turn, "".join(pieces))
        # Tell the client the answer is complete.
        yield ServerSentEvent(raw_data="[DONE]")
    finally:
        await release_turn(turn)
