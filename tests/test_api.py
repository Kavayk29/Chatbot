"""The HTTP endpoints, the live updates and the upgrade of an old database."""

import asyncio

import httpx2
import pytest_asyncio

from app import live, message_queue, storage
from app.auth import hash_secret
from app.llm import LLMError
from app.main import app

KEY = "gw_test"


@pytest_asyncio.fixture
async def client(db):
    await storage.create_api_user("api", hash_secret(KEY))
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test", headers={"x-api-key": KEY}) as client:
        yield client


async def collect(chat, owner_id, until="done"):
    events = []
    async with asyncio.timeout(8):
        async for event, data in live.watch(chat, owner_id):
            events.append((event, data))
            if event == until:
                return events


async def test_chat_waits_for_the_reply(client, gemini, start_worker):
    start_worker()
    first = (await client.post("/chat", json={"message": "one"})).json()
    assert first["reply"] == "re: one"
    assert first["usage"] == {"input_tokens": 3, "output_tokens": 4}
    second = await client.post("/chat", json={"message": "two", "conversation_id": first["conversation_id"]})
    assert second.json()["reply"] == "re: two"


async def test_chat_reports_a_failure_and_leaves_the_chat_usable(client, gemini, start_worker):
    gemini.plan = [LLMError()]
    start_worker()
    chat = (await client.post("/messages", json={"message": "one"})).json()["conversation_id"]
    await asyncio.sleep(0.5)
    paused = await client.post("/chat", json={"message": "two", "conversation_id": chat})
    assert paused.status_code == 409

    gemini.plan = [LLMError()]
    failed = await client.post("/chat", json={"message": "new chat"})
    assert (failed.status_code, failed.json()["detail"]) == (503, LLMError.message)
    assert [c["id"] for c in (await client.get("/conversations")).json()] == [chat]  # no empty chat is left behind


async def test_removing_messages(client):
    first = (await client.post("/messages", json={"message": "one"})).json()
    chat = first["conversation_id"]
    second = (await client.post("/messages", json={"message": "two", "conversation_id": chat})).json()
    assert (await client.delete(f"/messages/{second['message_id']}")).status_code == 204
    assert len((await client.get(f"/conversations/{chat}")).json()["messages"]) == 1
    assert (await client.delete(f"/messages/{first['message_id']}")).status_code == 204
    assert (await client.get(f"/conversations/{chat}")).status_code == 404  # the last message takes the chat with it


async def test_stream_format_and_restart(client, gemini, start_worker):
    gemini.plan = ["break"]
    start_worker()
    body = (await client.post("/chat/stream", json={"message": "one"})).text
    assert body.startswith("event: conversation\n")
    before, after = body.split("event: reset\n")
    assert 'data: "re"' in before
    assert [line for line in after.splitlines() if line.startswith("data: ")][1:] == [
        'data: "re"', 'data: ": "', 'data: "one"', "data: [DONE]",
    ]


async def test_errors(client):
    assert (await client.post("/messages", json={"message": ""})).status_code == 422
    assert (await client.post("/messages", json={"message": "x", "conversation_id": "none"})).status_code == 404
    assert (await client.get("/conversations/none/events")).status_code == 404
    assert (await client.delete("/conversations/none")).status_code == 404
    assert (await client.post("/messages/99/retry")).status_code == 404
    assert (await client.post("/messages", json={"message": "x"}, headers={"x-api-key": "bad"})).status_code == 401


async def test_page_opened_during_an_answer_gets_all_of_it(user, gemini, start_worker):
    gemini.delay = 0.3
    queued = await message_queue.enqueue(user.id, "one", None, None)
    start_worker()
    await asyncio.sleep(0.8)  # some words are already gone by
    late, later = await asyncio.gather(*(collect(queued.conversation_id, user.id) for _ in range(2)))
    for events in (late, later):  # two devices
        assert events[0][0] == "snapshot"
        assert "".join(data["text"] for event, data in events if event == "piece") == "re: one"


async def test_answers_are_saved_while_redis_is_down(user, gemini, start_worker, monkeypatch):
    broken = storage.redis.from_url("redis://localhost:1/0", decode_responses=True, **storage.REDIS_LIMITS)
    monkeypatch.setattr(storage, "_redis", broken)
    monkeypatch.setattr(storage, "_live_redis", broken)
    first = await message_queue.enqueue(user.id, "one", None, None)
    second = await message_queue.enqueue(user.id, "two", first.conversation_id, None)
    start_worker()
    async with asyncio.timeout(40):
        while not (await storage.postgres().fetchval("SELECT status FROM messages WHERE id = $1", second.message_id)) == "done":
            await asyncio.sleep(0.1)
    assert gemini.calls[-1] == ["one", "re: one", "two"]
    event, data = await anext(live.watch(first.conversation_id, user.id))
    assert event == "snapshot" and len(data["messages"]) == 4


async def test_old_database_is_upgraded(db, user, gemini, start_worker):
    # Tables as they were before the queue, with two chats whose rows are mixed.
    await db.execute("DROP TABLE messages, conversations CASCADE")
    old_tables = storage.CREATE_TABLES_SQL.split("-- The queue (see")[0]
    await db.execute(old_tables)
    for chat in ("a", "b"):
        await db.execute("INSERT INTO conversations (id, owner_id, title) VALUES ($1, $2, 'old')", chat, user.id)
    for chat, role, text in [("a", "user", "a1"), ("b", "user", "b1"), ("a", "model", "A1"), ("b", "model", "B1")]:
        await db.execute("INSERT INTO messages (conversation_id, role, text) VALUES ($1, $2, $3)", chat, role, text)
    await storage.disconnect()
    await storage.connect()

    chat = await storage.get_conversation("b", user.id)
    assert [(m.text, m.status) for m in chat.messages] == [("b1", "done"), ("B1", "done")]
    assert chat.messages[1].reply_to == chat.messages[0].id
    queued = await message_queue.enqueue(user.id, "b2", "b", None)
    start_worker()
    events = await collect("b", user.id)
    assert events[-1][1]["message_id"] == queued.message_id
    assert gemini.calls == [["b1", "B1", "b2"]]
