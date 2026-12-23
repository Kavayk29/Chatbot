"""The message queue. It is not a separate service: the queue is the `messages` rows that are not done yet.

A question moves through these states:

    waiting -> processing -> done
       ^           |
       |           +-> failed   (pauses its chat until the user retries or removes the question)
       +-----------+            (the worker stopped or the reply broke off: try again)

Rules, enforced by Postgres so that any number of workers can run:
- One chat answers one question at a time, oldest first. Different chats run in parallel.
- A worker holds a question with a lease that it keeps renewing. If the worker dies, the lease runs out
  and another worker takes over.
- Every claim gets a new token. A worker that lost its lease has an old token, so it cannot save anything.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

import asyncpg

from app import storage
from app.config import get_settings
from app.history import Conversation
from app.logging_setup import current_request_id

settings = get_settings()

CHANNEL = "new_message"  # Postgres NOTIFY channel that wakes the workers


class ChatNotFound(Exception):
    pass


class QueueFull(Exception):
    pass


@dataclass
class Queued:
    """A saved question."""

    message_id: int
    conversation_id: str
    is_new: bool  # False if this was a repeat of a request that had already arrived


@dataclass
class Job:
    """A question that this worker has claimed."""

    message_id: int
    conversation_id: str
    text: str
    attempts: int  # including this one
    token: str
    request_id: str | None = None  # of the request that sent it, for the logs
    user_id: int | None = None  # who sent it, for the logs
    queue_wait_ms: int = 0  # from sending to the start of this attempt


# ---------- For the API ----------

async def enqueue(owner_id: int, text: str, conversation_id: str | None, client_message_id: str | None) -> Queued:
    """Save a question as "waiting". Saving it and queueing it are the same step, so neither can happen alone."""
    if client_message_id and (existing := await _find_repeat(owner_id, client_message_id)):
        return existing
    try:
        async with storage.postgres().acquire() as conn, conn.transaction():
            active = await conn.fetchval(
                "SELECT count(*) FROM messages WHERE sender_id = $1 AND status IN ('waiting', 'processing')", owner_id
            )
            if active >= settings.queue_max_per_user:
                raise QueueFull()
            if conversation_id is None:
                conversation_id = str(uuid.uuid4())  # new chat: the server makes the id
                await conn.execute(
                    "INSERT INTO conversations (id, owner_id, title) VALUES ($1, $2, $3)",
                    conversation_id, owner_id, storage.make_title(text),
                )
            else:
                # This also locks the chat's row, so two questions sent at once get their ids one after the other.
                found = await conn.fetchval(
                    "UPDATE conversations SET updated_at = now() WHERE id = $1 AND owner_id = $2 RETURNING id",
                    conversation_id, owner_id,
                )
                if found is None:
                    raise ChatNotFound()
            message_id = await conn.fetchval(
                """
                INSERT INTO messages (conversation_id, role, text, status, sender_id, client_message_id, request_id)
                VALUES ($1, 'user', $2, 'waiting', $3, $4, $5) RETURNING id
                """,
                conversation_id, text, owner_id, client_message_id, current_request_id(),
            )
            await _notify(conn)
    except asyncpg.UniqueViolationError:
        # The same request arrived twice at the same moment. The other one won, and this one was rolled back.
        existing = await _find_repeat(owner_id, client_message_id)
        if existing is None:
            raise
        return existing
    return Queued(message_id, conversation_id, is_new=True)


async def _find_repeat(owner_id: int, client_message_id: str | None) -> Queued | None:
    row = await storage.postgres().fetchrow(
        "SELECT id, conversation_id FROM messages WHERE sender_id = $1 AND client_message_id = $2",
        owner_id, client_message_id,
    )
    return Queued(row["id"], row["conversation_id"], is_new=False) if row else None


async def retry(message_id: int, owner_id: int) -> str | None:
    """Put a failed question back in the queue. Returns its chat's id, or None if there is no such failed question."""
    async with storage.postgres().acquire() as conn, conn.transaction():
        conversation_id = await conn.fetchval(
            """
            UPDATE messages SET status = 'waiting', attempts = 0, error = NULL, available_at = now()
            WHERE id = $1 AND sender_id = $2 AND status = 'failed' RETURNING conversation_id
            """,
            message_id, owner_id,
        )
        await _notify(conn)
    return conversation_id


async def remove(message_id: int, owner_id: int) -> tuple[str, bool] | None:
    """Take a question that is not being answered out of the queue.

    A chat without any messages left is deleted too. Returns the chat's id and whether the chat was deleted,
    or None if there is no such question.
    """
    async with storage.postgres().acquire() as conn, conn.transaction():
        # Lock the chat first, as everywhere, so a new question cannot arrive while we check if it is empty.
        conversation_id = await conn.fetchval(
            """
            SELECT id FROM conversations
            WHERE owner_id = $2 AND id = (SELECT conversation_id FROM messages WHERE id = $1) FOR UPDATE
            """,
            message_id, owner_id,
        )
        removed = await conn.fetchval(
            "DELETE FROM messages WHERE id = $1 AND conversation_id = $2 AND status IN ('waiting', 'failed') RETURNING id",
            message_id, conversation_id,
        )
        if removed is None:
            return None
        chat_deleted = await conn.fetchval(
            """
            DELETE FROM conversations
            WHERE id = $1 AND NOT EXISTS (SELECT 1 FROM messages WHERE conversation_id = $1) RETURNING true
            """,
            conversation_id,
        )
        await _notify(conn)  # the questions behind it may start now
    return conversation_id, bool(chat_deleted)


async def is_paused(conversation_id: str, owner_id: int) -> bool:
    """True if a failed question is holding up this chat."""
    return await storage.postgres().fetchval(
        "SELECT EXISTS (SELECT 1 FROM messages WHERE conversation_id = $1 AND sender_id = $2 AND status = 'failed')",
        conversation_id, owner_id,
    )


async def is_active(conversation_id: str) -> bool:
    """True if a worker is answering this chat, or is about to."""
    return await storage.postgres().fetchval(
        """
        SELECT count(*) > 0 AND count(*) FILTER (WHERE status = 'failed') = 0
        FROM messages WHERE conversation_id = $1 AND status <> 'done'
        """,
        conversation_id,
    )


async def _notify(conn: asyncpg.Connection) -> None:
    await conn.execute(f"NOTIFY {CHANNEL}")  # delivered only when the transaction commits


# ---------- For the workers ----------

async def claim() -> Job | None:
    """Take the oldest question that may be answered now, or None.

    SKIP LOCKED: workers asking at the same moment get different questions instead of waiting for each other.
    NOT EXISTS: a question is skipped while an earlier one in its chat is waiting, processing or failed.
    The unique index messages_one_processing is the final guard behind both.
    """
    token = str(uuid.uuid4())
    row = await storage.postgres().fetchrow(
        """
        WITH next AS MATERIALIZED (
            SELECT m.id FROM messages m
            WHERE m.status <> 'done'
              AND (m.status = 'waiting' AND m.available_at <= now()
                   OR m.status = 'processing' AND m.lease_until < now())
              AND NOT EXISTS (
                  SELECT 1 FROM messages earlier
                  WHERE earlier.conversation_id = m.conversation_id AND earlier.id < m.id AND earlier.status <> 'done'
              )
            ORDER BY m.id LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        UPDATE messages SET status = 'processing', attempts = attempts + 1, claim_token = $1,
                            lease_until = now() + make_interval(secs => $2)
        FROM next WHERE messages.id = next.id
        RETURNING messages.id, conversation_id, text, attempts, request_id, sender_id,
                  (extract(epoch FROM now() - created_at) * 1000)::int AS queue_wait_ms
        """,
        token, settings.lease_seconds,
    )
    if row is None:
        return None
    return Job(
        row["id"], row["conversation_id"], row["text"], row["attempts"], token,
        row["request_id"], row["sender_id"], row["queue_wait_ms"],
    )


async def renew_lease(job: Job) -> bool:
    """Say "I am still working on it". False if the question was given to another worker or deleted."""
    return await _update_claimed(job, "lease_until = now() + make_interval(secs => $3)", settings.lease_seconds)


async def put_back(job: Job, delay_seconds: float = 0, count_attempt: bool = True) -> bool:
    """Let any worker answer this question again, after delay_seconds."""
    return await _update_claimed(
        job,
        "status = 'waiting', claim_token = NULL, lease_until = NULL, "
        "available_at = now() + make_interval(secs => $3), attempts = attempts - $4::int",
        delay_seconds, 0 if count_attempt else 1,
    )


async def fail(job: Job, error: str) -> bool:
    return await _update_claimed(job, "status = 'failed', claim_token = NULL, lease_until = NULL, error = $3", error)


async def add_cost(job: Job, cost_usd: float) -> None:
    """Record Gemini spending that produced no saved answer (an attempt that broke off or failed).

    It goes on the question's row, so the sum of messages.cost_usd is everything that was spent.
    No claim check: the money was spent either way.
    """
    await storage.postgres().execute(
        "UPDATE messages SET cost_usd = coalesce(cost_usd, 0) + $2 WHERE id = $1",
        job.message_id, Decimal(f"{cost_usd:.8f}"),
    )


async def _update_claimed(job: Job, assignments: str, *values) -> bool:
    """Change a question only if this worker still holds it."""
    result = await storage.postgres().execute(
        f"UPDATE messages SET {assignments} WHERE id = $1 AND claim_token = $2 AND status = 'processing'",
        job.message_id, job.token, *values,
    )
    return result != "UPDATE 0"


async def complete(
    job: Job, conversation: Conversation, reply: str,
    input_tokens: int, output_tokens: int, thinking_tokens: int = 0, cost_usd: float = 0.0,
) -> int | None:
    """Save the reply and mark the question done, together. Returns the chat's new version.

    None means this worker no longer holds the question (or the chat was deleted), and nothing was saved.
    """
    async with storage.postgres().acquire() as conn, conn.transaction():
        # Lock the chat before the message, the same order as deleting a chat, so the two cannot deadlock.
        if not await conn.fetchval("SELECT 1 FROM conversations WHERE id = $1 FOR UPDATE", job.conversation_id):
            return None
        updated = await conn.execute(
            """
            UPDATE messages SET status = 'done', claim_token = NULL, lease_until = NULL
            WHERE id = $1 AND claim_token = $2 AND status = 'processing'
            """,
            job.message_id, job.token,
        )
        if updated == "UPDATE 0":
            return None
        await conn.execute(
            """
            INSERT INTO messages
                (conversation_id, role, text, reply_to, input_tokens, output_tokens, thinking_tokens, cost_usd)
            VALUES ($1, 'model', $2, $3, $4, $5, $6, $7)
            """,
            job.conversation_id, reply, job.message_id, input_tokens, output_tokens, thinking_tokens,
            Decimal(f"{cost_usd:.8f}"),
        )
        version = await conn.fetchval(
            """
            UPDATE conversations
            SET summary = $2, summarized_count = $3, version = version + 1, updated_at = now()
            WHERE id = $1 RETURNING version
            """,
            job.conversation_id, conversation.summary, conversation.summarized_count,
        )
        await _notify(conn)  # the next question of this chat may start now
    return version
