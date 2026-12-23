"""The user's saved chats: list them, open one, watch one live, delete one."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app import live, storage
from app.auth import get_current_user
from app.chat_service import CHAT_NOT_FOUND
from app.models import ConversationDetail, ConversationItem, User

router = APIRouter(prefix="/conversations", tags=["conversations"])

MAX_LISTED = 100


@router.get("", response_model=list[ConversationItem])
async def list_conversations(user: User = Depends(get_current_user)):
    """The user's chats, most recently used first."""
    return await storage.list_conversations(user.id, MAX_LISTED)


@router.get("/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(conversation_id: str, user: User = Depends(get_current_user)):
    """Every message of one chat."""
    conversation = await storage.get_conversation(conversation_id, user.id)
    if conversation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHAT_NOT_FOUND)
    return conversation


async def _check_owner(conversation_id: str, user: User = Depends(get_current_user)) -> None:
    """Runs before the stream starts, so a missing chat is a real 404."""
    if await storage.get_conversation(conversation_id, user.id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHAT_NOT_FOUND)


@router.get("/{conversation_id}/events", response_class=EventSourceResponse, dependencies=[Depends(_check_owner)])
async def watch_conversation(conversation_id: str, user: User = Depends(get_current_user)):
    """Follow one chat live, on any number of devices.

    The first event is a snapshot of the whole chat, so after a lost connection the client simply connects again.
    """
    async for event, data in live.watch(conversation_id, user.id):
        yield ServerSentEvent(event=event, data=data, retry=1000 if event == "snapshot" else None)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: str, user: User = Depends(get_current_user)) -> None:
    """Delete one chat permanently, including its waiting messages. An answer in progress is dropped."""
    if not await storage.delete_conversation(conversation_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHAT_NOT_FOUND)
    await live.publish(conversation_id, "deleted")
