"""Asking questions.

The web page uses POST /messages: it returns immediately, and the answer arrives through
GET /conversations/{id}/events. POST /chat and POST /chat/stream are for simple clients that want
the answer in the same request. All three put the question in the same queue.
"""

import asyncio
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app import live, message_queue, storage
from app.auth import get_current_user
from app.chat_service import ask
from app.config import get_settings
from app.message_queue import Queued
from app.models import ChatRequest, ChatResponse, QueuedMessage, User

settings = get_settings()
router = APIRouter(tags=["chat"], dependencies=[Depends(get_current_user)])

CHAT_PAUSED = (
    "An earlier message in this conversation failed. Retry it (POST /messages/{id}/retry) "
    "or remove it (DELETE /messages/{id}) first."
)
STILL_WAITING = "The answer is taking long. It will be saved in the conversation when it is ready."
WAS_REMOVED = "The message was removed before it was answered."


# ---------- The queue ----------

@router.post("/messages", response_model=QueuedMessage, status_code=status.HTTP_202_ACCEPTED)
async def send_message(queued: Queued = Depends(ask)) -> QueuedMessage:
    """Save a question and return at once. A worker answers it, even if the client goes away."""
    return QueuedMessage(conversation_id=queued.conversation_id, message_id=queued.message_id)


@router.post("/messages/{message_id}/retry", status_code=status.HTTP_204_NO_CONTENT)
async def retry_message(message_id: int, user: User = Depends(get_current_user)) -> None:
    """Try a failed question again."""
    conversation_id = await message_queue.retry(message_id, user.id)
    if conversation_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no failed message with this id.")
    await live.publish(conversation_id, "reset", message_id)


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_message(message_id: int, user: User = Depends(get_current_user)) -> None:
    """Remove a question that is waiting or failed."""
    if not await _remove(message_id, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no waiting or failed message with this id.")


async def _remove(message_id: int, user: User) -> bool:
    removed = await message_queue.remove(message_id, user.id)
    if removed is None:
        return False
    conversation_id, chat_deleted = removed
    await live.publish(conversation_id, "deleted" if chat_deleted else "removed", message_id)
    return True


# ---------- Ask and wait ----------

async def ask_and_wait(chat_request: ChatRequest, user: User = Depends(get_current_user)) -> Queued:
    """Like ask(), but refuses a paused chat, because the client would wait for nothing."""
    if chat_request.conversation_id and await message_queue.is_paused(chat_request.conversation_id, user.id):
        raise HTTPException(status.HTTP_409_CONFLICT, CHAT_PAUSED)
    return await ask(chat_request, user)


async def _follow(queued: Queued, user: User) -> AsyncIterator[tuple[str, dict]]:
    """Yield what happens to one question. The last event is done, failed or removed, unless the time runs out."""
    stop_at = time.monotonic() + settings.chat_wait_seconds
    while time.monotonic() < stop_at:  # watch() ends after a while, or if Redis has a problem; then watch again
        async for event, data in live.watch(queued.conversation_id, user.id):
            if event == "snapshot":
                question = next((m for m in data["messages"] if m["id"] == queued.message_id), None)
                if question is None:
                    event = "removed"
                elif question["status"] in ("done", "failed"):
                    event, data = question["status"], question
            elif event == "deleted":
                event = "removed"
            elif data["message_id"] != queued.message_id:
                continue
            yield event, data
            if event in ("done", "failed", "removed") or time.monotonic() > stop_at:
                return


# for post /chat and /chat/stream, which wait for the answer in the same request
@router.post("/chat", response_model=ChatResponse)
async def chat(queued: Queued = Depends(ask_and_wait), user: User = Depends(get_current_user)) -> ChatResponse:
    """Send one message and wait for the full reply, with token usage.

    Leave out conversation_id to start a new conversation; send it back to continue one.
    """
    event, data = "", {}
    try:
        async with asyncio.timeout(settings.chat_wait_seconds):
            async for event, data in _follow(queued, user):
                pass
    except TimeoutError:
        pass
    if event == "failed":
        # This client is told about it and can send the question again, so do not leave the chat paused.
        await _remove(queued.message_id, user)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, data["error"])
    if event == "removed":
        raise HTTPException(status.HTTP_404_NOT_FOUND, WAS_REMOVED)
    if event != "done":
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, STILL_WAITING)
    reply, usage = await storage.get_reply(queued.message_id)
    return ChatResponse(
        conversation_id=queued.conversation_id, reply=reply, model=settings.gemini_model, usage=usage
    )


@router.post("/chat/stream", response_class=EventSourceResponse)
async def chat_stream(queued: Queued = Depends(ask_and_wait), user: User = Depends(get_current_user)):
    """Send one message and stream the reply back as Server-Sent Events.

    The first event (event: conversation) carries the conversation_id. The last one is [DONE] or event: error.
    "event: reset" means the reply starts again from the beginning: forget the words received so far.
    """
    yield ServerSentEvent(event="conversation", data={"conversation_id": queued.conversation_id})
    has_words = False
    problem = STILL_WAITING
    async for event, data in _follow(queued, user):
        if event == "piece":
            has_words = True
            # FastAPI adds "data: ", JSON-encodes the text (safe newlines) and ends the event.
            yield data["text"]
        elif event == "done":
            if not has_words:  # it was answered before we could watch, or the live words were lost
                yield (await storage.get_reply(queued.message_id))[0]
            yield ServerSentEvent(raw_data="[DONE]")
            return
        elif event == "failed":
            await _remove(queued.message_id, user)
            problem = data["error"]
        elif event == "removed":
            problem = WAS_REMOVED
        elif has_words:  # started, reset, or a new snapshot: the words come again
            has_words = False
            yield ServerSentEvent(event="reset", data={})
    yield ServerSentEvent(event="error", data={"detail": problem})
