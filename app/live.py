"""Live updates: how the words travel from the worker to every open page.

The worker writes events to a Redis Stream, one per chat, and the API reads them from there. A stream keeps
recent events, so a page that opens in the middle of an answer can still get its beginning.

Redis is only the fast path. Postgres holds the truth, so a lost event never loses a message.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator

from redis.exceptions import RedisError

from app import message_queue, storage

logger = logging.getLogger(__name__)

STREAM_TTL_SECONDS = 10 * 60  # the live words are deleted this long after the last event
STREAM_MAX_EVENTS = 5000
QUIET_SECONDS = 15  # after this long without events, check that none was lost
REDIS_PAUSE_SECONDS = 5  # after a Redis error, do not try to send live words for this long
MAX_WATCH_SECONDS = 10 * 60  # then the page reconnects, which also checks that the user is still logged in

_paused_until = 0.0


def _stream_key(conversation_id: str) -> str:
    return f"live:{conversation_id}"


def _start_key(conversation_id: str) -> str:
    return f"live-start:{conversation_id}"


# ---------- Writing ----------

async def publish(conversation_id: str, event: str, message_id: int | None = None, **data) -> None:
    """Tell open pages what happened. Never raises: a Redis problem must not stop the answer.

    Events: queued, started (forget earlier words of this answer), piece, reset (waiting again), done, failed,
    removed, and deleted (the whole chat).
    """
    global _paused_until
    if time.monotonic() < _paused_until:
        return  # an answer has hundreds of pieces; waiting for a broken Redis at each one would take minutes
    key = _stream_key(conversation_id)
    body = json.dumps({"message_id": message_id, **data})
    try:
        async with storage.cache().pipeline(transaction=False) as pipe:
            pipe.xadd(key, {"event": event, "data": body}, maxlen=STREAM_MAX_EVENTS, approximate=True)
            pipe.expire(key, STREAM_TTL_SECONDS)
            pipe.expire(_start_key(conversation_id), STREAM_TTL_SECONDS)
            await pipe.execute()
    except RedisError as error:
        _paused_until = time.monotonic() + REDIS_PAUSE_SECONDS
        logger.warning("Live event %s was not sent: %r", event, error)


async def publish_started(conversation_id: str, message_id: int) -> None:
    """Announce a new answer, and remember where in the stream it begins."""
    global _paused_until
    if time.monotonic() < _paused_until:
        return
    try:
        last = await storage.cache().xrevrange(_stream_key(conversation_id), count=1)
        await storage.cache().set(_start_key(conversation_id), last[0][0] if last else "0-0", ex=STREAM_TTL_SECONDS)
    except RedisError as error:
        _paused_until = time.monotonic() + REDIS_PAUSE_SECONDS
        logger.warning("The start of the answer was not saved: %r", error)
    await publish(conversation_id, "started", message_id)


# ---------- Reading ----------

async def watch(conversation_id: str, owner_id: int) -> AsyncIterator[tuple[str, dict]]:
    """Yield (event, data): first a snapshot of the whole chat, then everything that happens to it.

    The position in the stream is read BEFORE the snapshot, so nothing can fall between the two. Some events may
    describe what the snapshot already shows, so readers ignore events about questions that are done.
    """
    stop_at = time.monotonic() + MAX_WATCH_SECONDS
    try:
        while time.monotonic() < stop_at:
            position = await storage.cache().get(_start_key(conversation_id)) or "0-0"
            snapshot = await _snapshot(conversation_id, owner_id)
            yield snapshot
            if snapshot[0] == "deleted":
                return

            while time.monotonic() < stop_at:
                streams = await storage.live_cache().xread(
                    {_stream_key(conversation_id): position}, block=QUIET_SECONDS * 1000
                )
                if not streams:
                    if await message_queue.is_active(conversation_id):
                        break  # something should be happening: take a new snapshot in case an event was lost
                    continue
                for position, fields in streams[0][1]:
                    yield fields["event"], json.loads(fields["data"])
                    if fields["event"] == "deleted":
                        return
    except RedisError as error:
        # Without Redis there are no live words, but the page reconnects and gets each finished answer from Postgres.
        logger.warning("Live updates stopped: %r", error)
        yield await _snapshot(conversation_id, owner_id)
        await asyncio.sleep(1)


async def _snapshot(conversation_id: str, owner_id: int) -> tuple[str, dict]:
    chat = await storage.get_conversation(conversation_id, owner_id)
    return ("snapshot", chat.model_dump(mode="json")) if chat else ("deleted", {"message_id": None})
