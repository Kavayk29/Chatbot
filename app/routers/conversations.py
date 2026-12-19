"""The user's saved chats: list them, open one, delete one."""

from fastapi import APIRouter, Depends, HTTPException, status

from app import storage
from app.auth import get_current_user
from app.chat_service import CHAT_BUSY, CHAT_NOT_FOUND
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


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: str, user: User = Depends(get_current_user)) -> None:
    """Delete one chat permanently."""
    # The ownership check comes first, so a stranger cannot learn that the chat exists or is busy.
    if await storage.get_conversation(conversation_id, user.id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHAT_NOT_FOUND)
    # Without the lock, a reply that is still being written would bring the deleted chat back.
    if not await storage.acquire_lock(conversation_id):
        raise HTTPException(status.HTTP_409_CONFLICT, CHAT_BUSY)
    try:
        await storage.delete_conversation(conversation_id, user.id)
    finally:
        await storage.release_lock(conversation_id)
