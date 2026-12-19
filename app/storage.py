"""All database access.

Postgres is the permanent record: users, conversations and every message.
Redis holds short-lived data: the recent part of active chats (a cache), chat locks and login sessions.

The rest of the app only calls the functions in this file, so the databases can be
swapped (for example Upstash and Neon when deployed) without changing any other file.
"""

import asyncpg
import redis.asyncio as redis

from app.config import get_settings
from app.history import Conversation, Message
from app.models import ChatMessage, ConversationDetail, ConversationItem, Session, User

settings = get_settings()

# Created once at startup by connect(), closed at shutdown by disconnect().
_redis: redis.Redis | None = None
_pg_pool: asyncpg.Pool | None = None

TITLE_MAX_CHARS = 60

CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id         SERIAL PRIMARY KEY,
    name       TEXT        NOT NULL,
    email      TEXT,
    google_sub TEXT UNIQUE,  -- set for people who sign in with Google
    key_hash   TEXT UNIQUE,  -- set for API users (Postman, other apps)
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Two Google users may share a name, but API users are created by name, so those must be unique.
CREATE UNIQUE INDEX IF NOT EXISTS users_api_name ON users (name) WHERE key_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS conversations (
    id               TEXT PRIMARY KEY,
    owner_id         INTEGER     NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    title            TEXT        NOT NULL,
    summary          TEXT        NOT NULL DEFAULT '',
    summarized_count INTEGER     NOT NULL DEFAULT 0,  -- the first N messages are covered by the summary
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conversations_by_owner ON conversations (owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id TEXT        NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    role            TEXT        NOT NULL,
    text            TEXT        NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages (conversation_id, id);
"""


# ---------- connect / disconnect ----------

async def connect() -> None:
    """Open the Redis client and the Postgres connection pool, and make sure the tables exist."""
    global _redis, _pg_pool
    _redis = redis.from_url(settings.redis_url, decode_responses=True)
    await _redis.ping()  # fail fast if Redis is not reachable
    _pg_pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=5)
    await _pg_pool.execute(CREATE_TABLES_SQL)


async def disconnect() -> None:
    if _redis is not None:
        await _redis.aclose()
    if _pg_pool is not None:
        await _pg_pool.close()


# ---------- Users: Postgres ----------

async def create_api_user(name: str, key_hash: str) -> User | None:
    """Add a user who calls the API with a key. Returns None if the name is already taken."""
    row = await _pg_pool.fetchrow(
        """
        INSERT INTO users (name, key_hash) VALUES ($1, $2)
        ON CONFLICT (name) WHERE key_hash IS NOT NULL DO NOTHING
        RETURNING id, name
        """,
        name, key_hash,
    )
    return User(**row) if row else None


async def find_user_by_key_hash(key_hash: str) -> User | None:
    row = await _pg_pool.fetchrow("SELECT id, name FROM users WHERE key_hash = $1", key_hash)
    return User(**row) if row else None


async def find_or_create_google_user(google_sub: str, email: str | None, name: str) -> User:
    """Return the user with this Google id. A first login adds them; later logins refresh name and email."""
    row = await _pg_pool.fetchrow(
        """
        INSERT INTO users (google_sub, email, name) VALUES ($1, $2, $3)
        ON CONFLICT (google_sub) DO UPDATE SET email = EXCLUDED.email, name = EXCLUDED.name
        RETURNING id, name
        """,
        google_sub, email, name,
    )
    return User(**row)


# ---------- Login sessions: Redis ----------

def _session_key(session_hash: str) -> str:
    return f"session:{session_hash}"


async def save_session(session_hash: str, session: Session, ttl_seconds: int) -> None:
    await _redis.set(_session_key(session_hash), session.model_dump_json(), ex=ttl_seconds)


async def load_session(session_hash: str) -> Session | None:
    raw = await _redis.get(_session_key(session_hash))
    return Session.model_validate_json(raw) if raw else None


async def extend_session(session_hash: str, ttl_seconds: int) -> None:
    await _redis.expire(_session_key(session_hash), ttl_seconds)


async def delete_session(session_hash: str) -> None:
    await _redis.delete(_session_key(session_hash))


# ---------- What the LLM needs: summary + recent messages ----------

def _conversation_key(conversation_id: str) -> str:
    return f"conv:{conversation_id}"


async def load_hot(conversation_id: str) -> Conversation | None:
    """Return the chat from the Redis cache, or None if it is not there."""
    raw = await _redis.get(_conversation_key(conversation_id))
    return Conversation.model_validate_json(raw) if raw else None


async def save_hot(conversation_id: str, conversation: Conversation) -> None:
    """Put the chat in the cache. Redis deletes it after hot_ttl_seconds without activity."""
    await _redis.set(_conversation_key(conversation_id), conversation.model_dump_json(), ex=settings.hot_ttl_seconds)


async def load_from_postgres(conversation_id: str) -> Conversation | None:
    """Rebuild the same Conversation from the permanent record: the summary plus the messages after it."""
    row = await _pg_pool.fetchrow(
        "SELECT owner_id, summary, summarized_count FROM conversations WHERE id = $1", conversation_id
    )
    if row is None:
        return None
    messages = await _pg_pool.fetch(
        "SELECT role, text FROM messages WHERE conversation_id = $1 ORDER BY id OFFSET $2",
        conversation_id, row["summarized_count"],
    )
    return Conversation(**row, messages=[Message(**m) for m in messages])


async def save_turn(conversation_id: str, conversation: Conversation) -> None:
    """Save the last two messages (the user's message and the reply) permanently, then refresh the cache."""
    user_message, reply = conversation.messages[-2:]
    async with _pg_pool.acquire() as conn, conn.transaction():  # all of it is saved, or none of it
        await conn.execute(
            """
            INSERT INTO conversations (id, owner_id, title, summary, summarized_count)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (id) DO UPDATE
            SET summary = EXCLUDED.summary, summarized_count = EXCLUDED.summarized_count, updated_at = now()
            """,
            conversation_id, conversation.owner_id, _make_title(user_message.text),
            conversation.summary, conversation.summarized_count,
        )
        await conn.executemany(
            "INSERT INTO messages (conversation_id, role, text) VALUES ($1, $2, $3)",
            [(conversation_id, m.role, m.text) for m in (user_message, reply)],
        )
    await save_hot(conversation_id, conversation)


def _make_title(first_message: str) -> str:
    title = " ".join(first_message.split())  # one line, single spaces
    return title if len(title) <= TITLE_MAX_CHARS else title[: TITLE_MAX_CHARS - 1].rstrip() + "…"


# ---------- What the user sees: chat list and full chats ----------

async def list_conversations(owner_id: int, limit: int) -> list[ConversationItem]:
    """The user's chats, most recently used first."""
    rows = await _pg_pool.fetch(
        "SELECT id, title, updated_at FROM conversations WHERE owner_id = $1 ORDER BY updated_at DESC LIMIT $2",
        owner_id, limit,
    )
    return [ConversationItem(**r) for r in rows]


async def get_conversation(conversation_id: str, owner_id: int) -> ConversationDetail | None:
    """Every message of one chat, word for word. None if it does not exist or belongs to someone else."""
    row = await _pg_pool.fetchrow(
        "SELECT id, title, updated_at FROM conversations WHERE id = $1 AND owner_id = $2", conversation_id, owner_id
    )
    if row is None:
        return None
    messages = await _pg_pool.fetch(
        "SELECT role, text, created_at FROM messages WHERE conversation_id = $1 ORDER BY id", conversation_id
    )
    return ConversationDetail(**row, messages=[ChatMessage(**m) for m in messages])


async def delete_conversation(conversation_id: str, owner_id: int) -> bool:
    """Delete a chat everywhere. Returns False if it does not exist or belongs to someone else."""
    result = await _pg_pool.execute(
        "DELETE FROM conversations WHERE id = $1 AND owner_id = $2", conversation_id, owner_id
    )
    if result == "DELETE 0":
        return False
    await _redis.delete(_conversation_key(conversation_id))
    return True


async def delete_old_conversations() -> int:
    """Delete chats not used for chat_retention_days. Returns how many were deleted."""
    result = await _pg_pool.execute(
        "DELETE FROM conversations WHERE updated_at < now() - make_interval(days => $1)", settings.chat_retention_days
    )
    return int(result.split()[-1])  # asyncpg returns e.g. "DELETE 3"


# ---------- Locks: Redis ----------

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
