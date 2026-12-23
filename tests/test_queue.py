"""The queue and the workers: order, one at a time, crashes, retries, repeats."""

import asyncio

import pytest

from app import message_queue, storage
from app.history import Conversation
from app.llm import LLMError
from app.message_queue import ChatNotFound, QueueFull


async def ask(user, text, chat=None, client_id=None):
    return await message_queue.enqueue(user.id, text, chat, client_id)


async def wait_until(check, seconds=8):
    async with asyncio.timeout(seconds):
        while not await check():
            await asyncio.sleep(0.02)


async def wait_for_status(db, message_id, status):
    async def check():
        return await db.fetchval("SELECT status FROM messages WHERE id = $1", message_id) == status
    await wait_until(check)


async def texts(chat, user):
    return [m.text for m in (await storage.get_conversation(chat, user.id)).messages]


async def test_messages_sent_quickly_are_answered_in_order_with_full_context(db, user, gemini, start_worker):
    first = await ask(user, "one")
    chat = first.conversation_id
    await ask(user, "two", chat)
    last = await ask(user, "three", chat)
    start_worker()
    await wait_for_status(db, last.message_id, "done")

    assert gemini.calls == [
        ["one"],
        ["one", "re: one", "two"],  # "three" is not sent before its turn
        ["one", "re: one", "two", "re: two", "three"],
    ]
    # Each answer is shown under its question, although all questions were saved first.
    assert await texts(chat, user) == ["one", "re: one", "two", "re: two", "three", "re: three"]


async def test_history_is_the_same_without_the_cache(db, user, gemini, start_worker):
    first = await ask(user, "one")
    second = await ask(user, "two", first.conversation_id)
    start_worker()
    await wait_for_status(db, second.message_id, "done")
    await storage.cache().flushdb()
    third = await ask(user, "three", first.conversation_id)
    await wait_for_status(db, third.message_id, "done")
    assert gemini.calls[-1] == ["one", "re: one", "two", "re: two", "three"]


async def test_outdated_cache_is_not_used(db, user, gemini, start_worker):
    first = await ask(user, "one")
    start_worker()
    await wait_for_status(db, first.message_id, "done")
    await asyncio.sleep(0.1)
    stale = Conversation(owner_id=user.id, version=0)
    await storage.save_hot(first.conversation_id, stale)
    second = await ask(user, "two", first.conversation_id)
    await wait_for_status(db, second.message_id, "done")
    assert gemini.calls[-1] == ["one", "re: one", "two"]


async def test_many_workers_never_answer_one_chat_twice_at_once(db, user, gemini, start_worker):
    gemini.delay = 0.03
    chats = {}
    for name in ("a", "b"):
        first = await ask(user, name)
        chats[first.conversation_id] = first
    last = [await ask(user, "next", chat) for chat in chats]
    for _ in range(4):
        start_worker()
    for queued in last:
        await wait_for_status(db, queued.message_id, "done")
    assert not gemini.overlap
    assert len(gemini.calls) == 4  # nothing was answered twice


async def test_simultaneous_claims_get_one_message(db, user):
    first = await ask(user, "one")
    await ask(user, "two", first.conversation_id)
    jobs = await asyncio.gather(*(message_queue.claim() for _ in range(8)))
    assert [job.text for job in jobs if job] == ["one"]


async def test_dead_worker_is_replaced_and_cannot_save_later(db, user, gemini, start_worker):
    queued = await ask(user, "one")
    dead = await message_queue.claim()  # this worker never renews its lease
    assert await message_queue.claim() is None
    start_worker()
    await wait_for_status(db, queued.message_id, "done")

    # The "dead" worker was only slow and now wants to save its own answer.
    late = Conversation(owner_id=user.id)
    assert await message_queue.complete(dead, late, "late answer", 1, 1) is None
    assert not await message_queue.renew_lease(dead)
    assert await texts(queued.conversation_id, user) == ["one", "re: one"]


async def test_slow_answer_keeps_its_lease(db, user, gemini, start_worker):
    gemini.delay = 1  # three pieces: twice as long as the lease
    queued = await ask(user, "one")
    start_worker()
    start_worker()
    await wait_for_status(db, queued.message_id, "done")
    assert len(gemini.calls) == 1


async def test_answer_that_breaks_off_is_tried_again(db, user, gemini, start_worker):
    gemini.plan = ["break"]
    queued = await ask(user, "one")
    start_worker()
    await wait_for_status(db, queued.message_id, "done")
    assert await texts(queued.conversation_id, user) == ["one", "re: one"]  # no half answer


async def test_message_that_always_breaks_off_fails(db, user, gemini, start_worker):
    gemini.plan = ["break"] * 3
    queued = await ask(user, "one")
    start_worker()
    await wait_for_status(db, queued.message_id, "failed")
    assert len(gemini.calls) == 3


async def test_failed_message_pauses_the_chat_until_retry(db, user, gemini, start_worker):
    gemini.plan = [LLMError()]
    first = await ask(user, "one")
    second = await ask(user, "two", first.conversation_id)
    start_worker()
    await wait_for_status(db, first.message_id, "failed")
    await asyncio.sleep(0.5)
    assert len(gemini.calls) == 1  # "two" waits

    assert await message_queue.retry(first.message_id, user.id) == first.conversation_id
    await wait_for_status(db, second.message_id, "done")
    assert gemini.calls[-1] == ["one", "re: one", "two"]


async def test_removing_a_failed_message_continues_the_chat(db, user, gemini, start_worker):
    gemini.plan = [LLMError()]
    first = await ask(user, "one")
    second = await ask(user, "two", first.conversation_id)
    start_worker()
    await wait_for_status(db, first.message_id, "failed")
    assert await message_queue.remove(first.message_id, user.id)
    await wait_for_status(db, second.message_id, "done")
    assert gemini.calls[-1] == ["two"]


async def test_stopping_worker_hands_its_message_back(db, user, gemini, start_worker):
    gemini.delay = 1
    queued = await ask(user, "one")
    stop, task = start_worker()
    await wait_for_status(db, queued.message_id, "processing")
    stop.set()
    await task
    row = await db.fetchrow("SELECT status, attempts FROM messages WHERE id = $1", queued.message_id)
    assert tuple(row) == ("waiting", 0)


async def test_deleting_a_chat_during_an_answer(db, user, gemini, start_worker):
    gemini.delay = 0.2
    queued = await ask(user, "one")
    start_worker()
    await wait_for_status(db, queued.message_id, "processing")
    assert await storage.delete_conversation(queued.conversation_id, user.id)
    await asyncio.sleep(1)
    assert await db.fetchval("SELECT count(*) FROM messages") == 0
    assert not await storage.cache().exists(f"conv:{queued.conversation_id}")


async def test_same_request_twice_is_saved_once(db, user):
    results = await asyncio.gather(*(ask(user, "one", client_id="same-client-id") for _ in range(5)))
    assert len({r.message_id for r in results}) == 1
    assert sum(r.is_new for r in results) == 1
    assert await db.fetchval("SELECT count(*) FROM conversations") == 1


async def test_limits_and_ownership(db, user):
    first = await ask(user, "one")
    stranger = await storage.create_api_user("stranger", "stranger-hash")
    with pytest.raises(ChatNotFound):
        await ask(stranger, "hello", first.conversation_id)
    assert await message_queue.remove(first.message_id, stranger.id) is None
    for _ in range(4):
        await ask(user, "more")
    with pytest.raises(QueueFull):
        await ask(user, "one too many")
