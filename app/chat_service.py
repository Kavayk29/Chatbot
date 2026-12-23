"""Chat logic: accept a question, and prepare what the LLM needs to answer it.

The API calls ask(). The worker calls load_history().
"""

import logging
import math

from fastapi import Depends, HTTPException, status

from app import live, message_queue, storage
from app.auth import get_current_user
from app.config import get_settings
from app.history import Conversation, Message, split_for_summary
from app.llm import summarize
from app.message_queue import ChatNotFound, Queued, QueueFull
from app.models import ChatRequest, User

settings = get_settings()
logger = logging.getLogger(__name__)

CHAT_NOT_FOUND = "Conversation not found. It may have expired; start a new one without conversation_id."
QUEUE_FULL = "Too many messages are waiting for an answer. Please wait for some of them to finish."


async def ask(chat_request: ChatRequest, user: User = Depends(get_current_user)) -> Queued:
    """Save the question in the queue and show it on the chat's open pages."""
    try:
        queued = await message_queue.enqueue(
            user.id, chat_request.message, chat_request.conversation_id, chat_request.client_message_id
        )
    except ChatNotFound:
        # Someone else's chat also gives 404, not 403: a stranger should not learn that the id exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHAT_NOT_FOUND)
    except QueueFull:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, QUEUE_FULL)
    if queued.is_new:
        await live.publish(
            queued.conversation_id, "queued", queued.message_id,
            text=chat_request.message, client_message_id=chat_request.client_message_id,
        )
    return queued


async def load_history(conversation_id: str, question: Message) -> Conversation | None:
    """What the LLM gets: the summary, the finished messages before this question, and the question."""
    conversation = await storage.load_conversation(conversation_id)
    if conversation is None:
        return None
    conversation.messages.append(question)
    return await _fold_old_messages(conversation)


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
    return conversation.model_copy(
        update={
            "summary": new_summary,
            "summarized_count": conversation.summarized_count + len(to_fold),
            "messages": to_keep,
        }
    )
