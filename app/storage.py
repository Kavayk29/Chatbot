"""Storage for conversations.

HOT  = Redis: chats in progress (full messages + rolling summary), fast, auto-expiring.
COLD = Postgres: archived chats (summary + messages), kept for `archive_days`.

The rest of the app only calls the functions in this file, so the databases can be
swapped (for example Upstash and Neon when deployed) without changing any other file.
"""

import json
import time
import asyncpg
import redis.asyncio as redis

from app.config import get_settings
from app.history import Conversation, Message

settings = get_settings()

# Created once at startup by connect(), closed at shutdown by disconnect().
_redis: redis.Redis | None = None
_pg_pool: asyncpg.Pool | None = None

# Redis keys
ACTIVE_INDEX = "active_conversations"  # sorted set: conversation_id -> last activity (unix time)


def _messages_key(conversation_id: str) -> str:
    return f"conv:{conversation_id}:messages"


def _summary_key(conversation_id: str) -> str:
    return f"conv:{conversation_id}:summary"


CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    summary     TEXT        NOT NULL DEFAULT '',
    messages    JSONB       NOT NULL DEFAULT '[]',
    archived_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL
)
"""


# ---------- connect / disconnect ----------

async def connect() -> None:
    """Open the Redis client and the Postgres connection pool, and make sure the table exists."""
    global _redis, _pg_pool
    _redis = redis.from_url(settings.redis_url, decode_responses=True)
    await _redis.ping()  # fail fast if Redis is not reachable
    _pg_pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=5)
    async with _pg_pool.acquire() as conn:
        await conn.execute(CREATE_TABLE_SQL)


async def disconnect() -> None:
    if _redis is not None:
        await _redis.aclose()
    if _pg_pool is not None:
        await _pg_pool.close()


# ---------- HOT: Redis ----------

async def load_hot(conversation_id: str) -> Conversation | None:
    """Return the chat from Redis, or None if it is not there."""
    raw_messages = await _redis.lrange(_messages_key(conversation_id), 0, -1)
    summary = await _redis.get(_summary_key(conversation_id))
    if not raw_messages and summary is None:
        return None
    return Conversation(
        summary=summary or "",
        messages=[Message.model_validate_json(m) for m in raw_messages],
    )


async def save_hot(conversation_id: str, conversation: Conversation) -> None:
    """Replace the chat in Redis with this summary and these messages, and mark it active now."""
    messages_key = _messages_key(conversation_id)
    summary_key = _summary_key(conversation_id)
    # A pipeline sends all commands in one round trip; transaction=True applies them all together.
    async with _redis.pipeline(transaction=True) as pipe:
        pipe.delete(messages_key)
        if conversation.messages:
            pipe.rpush(messages_key, *[m.model_dump_json() for m in conversation.messages])
        pipe.set(summary_key, conversation.summary)
        pipe.expire(messages_key, settings.hot_ttl_seconds)
        pipe.expire(summary_key, settings.hot_ttl_seconds)
        pipe.zadd(ACTIVE_INDEX, {conversation_id: time.time()})
        await pipe.execute()


async def delete_hot(conversation_id: str) -> None:
    async with _redis.pipeline(transaction=True) as pipe:
        pipe.delete(_messages_key(conversation_id), _summary_key(conversation_id))
        pipe.zrem(ACTIVE_INDEX, conversation_id)
        await pipe.execute()


async def idle_conversation_ids() -> list[str]:
    """IDs of hot chats with no activity for at least hot_idle_seconds."""
    cutoff = time.time() - settings.hot_idle_seconds
    return await _redis.zrangebyscore(ACTIVE_INDEX, min=0, max=cutoff)


def _lock_key(conversation_id: str) -> str:
    return f"lock:conv:{conversation_id}"


async def acquire_lock(conversation_id: str) -> bool:
    """Take the conversation's lock. Returns False if another request already holds it.

    NX = only set if the key does not exist yet; EX = the lock expires by itself,
    so a crashed request cannot block the conversation forever.
    """
    return bool(await _redis.set(_lock_key(conversation_id), "1", nx=True, ex=settings.lock_ttl_seconds))


async def release_lock(conversation_id: str) -> None:
    await _redis.delete(_lock_key(conversation_id))


# ---------- COLD: Postgres ----------

async def save_archived(conversation_id: str, conversation: Conversation) -> None:
    """Insert the chat into the archive, or update it if it is already there (upsert)."""
    messages_json = json.dumps([m.model_dump() for m in conversation.messages])
    async with _pg_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO conversations (id, summary, messages, archived_at, expires_at)
            VALUES ($1, $2, $3::jsonb, now(), now() + make_interval(days => $4))
            ON CONFLICT (id) DO UPDATE
            SET summary = EXCLUDED.summary,
                messages = EXCLUDED.messages,
                archived_at = EXCLUDED.archived_at,
                expires_at = EXCLUDED.expires_at
            """,
            conversation_id, conversation.summary, messages_json, settings.archive_days,
        )


async def load_archived(conversation_id: str) -> Conversation | None:
    """Return the archived chat, or None if it does not exist or has expired."""
    async with _pg_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT summary, messages FROM conversations WHERE id = $1 AND expires_at > now()",
            conversation_id,
        )
    if row is None:
        return None
    return Conversation(
        summary=row["summary"],
        messages=[Message(**m) for m in json.loads(row["messages"])],
    )


async def delete_archived(conversation_id: str) -> None:
    async with _pg_pool.acquire() as conn:
        await conn.execute("DELETE FROM conversations WHERE id = $1", conversation_id)


async def purge_expired_archives() -> int:
    """Delete archived chats past their expiry date. Returns how many were deleted."""
    async with _pg_pool.acquire() as conn:
        result = await conn.execute("DELETE FROM conversations WHERE expires_at <= now()")
    return int(result.split()[-1])  # asyncpg returns e.g. "DELETE 3"
