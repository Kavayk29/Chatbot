"""One chat turn from start to finish: load memory, lock, summarize if needed, save.

The routers stay thin: they call start_turn() before asking the LLM and finish_turn()
after it, and release_turn() always, even when something fails.
"""

import logging
import math
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, status

from app import storage
from app.config import get_settings
from app.history import Conversation, Message, split_for_summary
from app.llm import summarize
from app.models import ChatRequest

settings = get_settings()
logger = logging.getLogger(__name__)


@dataclass
class Turn:
    """Everything one request needs: which conversation, and the memory to send to the LLM."""

    conversation_id: str
    conversation: Conversation


async def start_turn(chat_request: ChatRequest) -> Turn:
    """Load (or create) the conversation, lock it, add the new message and fold old ones if needed."""
    if chat_request.conversation_id is None:
        conversation_id = str(uuid.uuid4())  # new chat: the server makes the id
        conversation: Conversation | None = Conversation()
    else:
        conversation_id = chat_request.conversation_id
        conversation = None  # loaded below, after the lock is held

    if not await storage.acquire_lock(conversation_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This conversation is already answering a message. Try again when it finishes.",
        )

    try:
        if conversation is None:
            # Hot first (chat in progress), then the archive (resuming an older chat).
            conversation = await storage.load_hot(conversation_id) or await storage.load_archived(conversation_id)
            if conversation is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Conversation not found. It may have expired; start a new one without conversation_id.",
                )

        conversation.messages.append(Message(role="user", text=chat_request.message))
        conversation = await _fold_old_messages(conversation)
        return Turn(conversation_id=conversation_id, conversation=conversation)
    except BaseException:
        await storage.release_lock(conversation_id)  # never leave the chat locked after an error
        raise


async def _fold_old_messages(conversation: Conversation) -> Conversation:
    """If the history is over budget, fold the oldest messages into the summary."""
    target = math.floor(settings.history_max_tokens * settings.history_trim_target_ratio)
    to_fold, to_keep = split_for_summary(
        conversation.messages, conversation.summary, settings.history_max_tokens, target
    )
    if not to_fold:
        return conversation
    try:
        new_summary = await summarize(conversation.summary, to_fold)
    except Exception:
        # Graceful degradation: without a summary we still answer, we just forget the folded messages.
        logger.exception("Summarizing failed; dropping %d old messages without a summary", len(to_fold))
        new_summary = conversation.summary
    return Conversation(summary=new_summary, messages=to_keep)


async def finish_turn(turn: Turn, reply: str) -> None:
    """Save the model's reply and the updated memory to Redis."""
    turn.conversation.messages.append(Message(role="model", text=reply))
    await storage.save_hot(turn.conversation_id, turn.conversation)


async def release_turn(turn: Turn) -> None:
    await storage.release_lock(turn.conversation_id)
