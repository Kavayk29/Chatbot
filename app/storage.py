"""All database access.

Postgres is the permanent record: users, conversations and every message.
Redis holds short-lived data: the recent part of active chats (a cache), live words and login sessions.

This file opens the connections and holds everything about users, sessions and chats.
message_queue.py (Postgres) and live.py (Redis) use the same connections.
"""

import logging

import asyncpg
import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import ConstantBackoff
from redis.exceptions import RedisError

from app.config import get_settings
from app.history import Conversation, Message
from app.models import ChatMessage, ConversationDetail, ConversationItem, Session, Usage, User

settings = get_settings()
logger = logging.getLogger(__name__)

# Created once at startup by connect(), closed at shutdown by disconnect().
_redis: redis.Redis | None = None
_live_redis: redis.Redis | None = None
_pg_pool: asyncpg.Pool | None = None

TITLE_MAX_CHARS = 60
# The app can work without Redis for a while, so give up quickly instead of making an answer wait.
REDIS_LIMITS = {"socket_connect_timeout": 2, "socket_timeout": 5, "retry": Retry(ConstantBackoff(0.1), 1)}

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

-- The queue (see message_queue.py). ALTER, so that databases from before the queue are upgraded too.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 0;  -- +1 per saved answer
ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS status            TEXT NOT NULL DEFAULT 'done'
        CHECK (status IN ('waiting', 'processing', 'done', 'failed')),
    ADD COLUMN IF NOT EXISTS reply_to          BIGINT REFERENCES messages (id) ON DELETE CASCADE,  -- replies only
    ADD COLUMN IF NOT EXISTS sender_id         INTEGER REFERENCES users (id) ON DELETE CASCADE,  -- questions only
    ADD COLUMN IF NOT EXISTS client_message_id TEXT,         -- recognizes a request that was sent twice
    ADD COLUMN IF NOT EXISTS attempts          INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS available_at      TIMESTAMPTZ NOT NULL DEFAULT now(),  -- not before this time
    ADD COLUMN IF NOT EXISTS claim_token       TEXT,         -- which claim holds it
    ADD COLUMN IF NOT EXISTS lease_until       TIMESTAMPTZ,  -- the claim ends then, unless renewed
    ADD COLUMN IF NOT EXISTS error             TEXT,
    ADD COLUMN IF NOT EXISTS input_tokens      INTEGER,
    ADD COLUMN IF NOT EXISTS output_tokens     INTEGER,
    ADD COLUMN IF NOT EXISTS thinking_tokens   INTEGER,        -- replies only; billed as output
    ADD COLUMN IF NOT EXISTS cost_usd          NUMERIC(14, 8), -- Gemini spend: the answer's on replies, wasted tries' on questions
    ADD COLUMN IF NOT EXISTS request_id        TEXT;           -- questions only: ties the API and worker logs together
-- One answer per question, one question at a time per chat, and one row per client request.
CREATE UNIQUE INDEX IF NOT EXISTS messages_one_reply ON messages (reply_to);
CREATE UNIQUE INDEX IF NOT EXISTS messages_one_processing ON messages (conversation_id) WHERE status = 'processing';
CREATE UNIQUE INDEX IF NOT EXISTS messages_client_id ON messages (sender_id, client_message_id);
CREATE INDEX IF NOT EXISTS messages_unfinished ON messages (conversation_id, id) WHERE status <> 'done';
"""

# Replies from before the queue: each one belongs to the question just before it.
LINK_OLD_REPLIES_SQL = """
UPDATE messages reply SET reply_to = (
    SELECT max(question.id) FROM messages question
    WHERE question.conversation_id = reply.conversation_id AND question.role = 'user' AND question.id < reply.id
)
WHERE role = 'model' AND reply_to IS NULL
"""

# Questions are answered in order, but several can be sent before the first answer is saved.
# So a reply is sorted right after its question, not by its own id.
IN_ORDER = "ORDER BY coalesce(reply_to, id), id"


# ---------- connect / disconnect ----------

async def connect() -> None:
    """Open the Redis client and the Postgres connection pool, and make sure the tables exist."""
    global _redis, _live_redis, _pg_pool
    _redis = redis.from_url(settings.redis_url, decode_responses=True, **REDIS_LIMITS)
    await _redis.ping()  # fail fast if Redis is not reachable
    # Reading live words blocks a connection, so it gets its own pool and cannot use up the one for sessions.
    _live_redis = redis.from_url(
        settings.redis_url, decode_responses=True, max_connections=settings.live_max_connections,
        **REDIS_LIMITS | {"socket_timeout": None},  # these reads wait on purpose
    )
    _pg_pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=10)
    async with _pg_pool.acquire() as conn, conn.transaction():
        # The API and the workers may start together, so only one of them at a time sets up the tables.
        await conn.execute("SELECT pg_advisory_xact_lock(7230)")
        await conn.execute(CREATE_TABLES_SQL)
        await conn.execute(LINK_OLD_REPLIES_SQL)


async def disconnect() -> None:
    for client in (_redis, _live_redis):
        if client is not None:
            await client.aclose()
    if _pg_pool is not None:
        await _pg_pool.close()


def postgres() -> asyncpg.Pool:
    return _pg_pool


def cache() -> redis.Redis:
    return _redis


def live_cache() -> redis.Redis:
    """For reads that wait for new data."""
    return _live_redis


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


async def load_conversation(conversation_id: str) -> Conversation | None:
    """Return what the LLM needs, from the cache if it is up to date, otherwise from Postgres."""
    row = await _pg_pool.fetchrow(
        "SELECT owner_id, summary, summarized_count, version FROM conversations WHERE id = $1", conversation_id
    )
    if row is None:
        return None
    cached = await _load_hot(conversation_id)
    if cached is not None and cached.version == row["version"]:
        return cached
    messages = await _pg_pool.fetch(
        f"SELECT role, text FROM messages WHERE conversation_id = $1 AND status = 'done' {IN_ORDER} OFFSET $2",
        conversation_id, row["summarized_count"],
    )
    return Conversation(**row, messages=[Message(**m) for m in messages])


async def _load_hot(conversation_id: str) -> Conversation | None:
    try:
        raw = await _redis.get(_conversation_key(conversation_id))
    except RedisError as error:
        logger.warning("The cache could not be read: %r", error)
        return None
    return Conversation.model_validate_json(raw) if raw else None


async def save_hot(conversation_id: str, conversation: Conversation) -> None:
    """Put the chat in the cache. Redis deletes it after hot_ttl_seconds without activity."""
    key = _conversation_key(conversation_id)
    try:
        await _redis.set(key, conversation.model_dump_json(), ex=settings.hot_ttl_seconds)
        if not await _pg_pool.fetchval("SELECT 1 FROM conversations WHERE id = $1", conversation_id):
            await _redis.delete(key)  # the user deleted the chat a moment ago
    except RedisError as error:
        logger.warning("The cache could not be updated: %r", error)  # its version is old now, so it is not used


def make_title(first_message: str) -> str:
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
        f"""
        SELECT id, role, text, created_at, status, error, reply_to, client_message_id
        FROM messages WHERE conversation_id = $1 {IN_ORDER}
        """,
        conversation_id,
    )
    return ConversationDetail(**row, messages=[ChatMessage(**m) for m in messages])


async def get_reply(question_id: int) -> tuple[str, Usage]:
    """The saved answer to a question, with its token usage."""
    row = await _pg_pool.fetchrow(
        "SELECT text, input_tokens, output_tokens FROM messages WHERE reply_to = $1", question_id
    )
    return row["text"], Usage(input_tokens=row["input_tokens"] or 0, output_tokens=row["output_tokens"] or 0)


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
