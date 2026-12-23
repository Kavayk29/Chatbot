"""The log lines: request ids, the per-answer numbers, the saved cost, and that no message text leaks."""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx2
import pytest_asyncio

from app import llm, storage
from app.auth import hash_secret
from app.history import Message
from app.llm import cost_usd
from app.logging_setup import JsonFormatter, TextFormatter
from app.main import app

KEY = "gw_logs"
SECRET_TEXT = "my bank pin is 4321"


@pytest_asyncio.fixture
async def client(db):
    await storage.create_api_user("logs", hash_secret(KEY))
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test", headers={"x-api-key": KEY}) as client:
        yield client


def lines(caplog, event):
    return [record for record in caplog.records if record.getMessage() == event]


async def wait_for_reply(db, question_id):
    async with asyncio.timeout(5):
        while not await db.fetchval("SELECT 1 FROM messages WHERE reply_to = $1", question_id):
            await asyncio.sleep(0.05)


async def test_every_request_gets_an_id(client, caplog):
    caplog.set_level(logging.INFO)
    made = await client.get("/conversations")
    kept = await client.get("/conversations", headers={"x-request-id": "from-the-load-balancer"})
    replaced = await client.get("/conversations", headers={"x-request-id": "bad id\n"})

    assert len(made.headers["x-request-id"]) == 32
    assert kept.headers["x-request-id"] == "from-the-load-balancer"
    assert replaced.headers["x-request-id"] != "bad id\n"
    request = lines(caplog, "request")[0]
    assert (request.method, request.path, request.status) == ("GET", "/conversations", 200)
    assert request.request_id == made.headers["x-request-id"]
    assert request.user_id is not None and request.duration_ms >= 0


async def test_answer_line_follows_the_request_id(client, db, start_worker, caplog):
    caplog.set_level(logging.INFO)
    start_worker()
    sent = await client.post("/messages", json={"message": SECRET_TEXT}, headers={"x-request-id": "trace-me-123"})
    question_id = sent.json()["message_id"]
    await wait_for_reply(db, question_id)
    await asyncio.sleep(0.1)  # the line is written right after the save

    answer = lines(caplog, "answer")[0]
    assert answer.request_id == "trace-me-123"  # same id as the API's line
    assert (answer.result, answer.message_id, answer.attempt) == ("done", question_id, 1)
    assert answer.user_id == await db.fetchval("SELECT sender_id FROM messages WHERE id = $1", question_id)
    assert (answer.input_tokens, answer.output_tokens) == (3, 4)  # from the fake Gemini
    assert answer.cost_usd == round(cost_usd(3, 4), 8)
    assert answer.total_ms >= answer.first_word_ms >= 0 and answer.queue_wait_ms >= 0
    saved = await db.fetchval("SELECT cost_usd FROM messages WHERE reply_to = $1", question_id)
    assert float(saved) == round(cost_usd(3, 4), 8)


async def test_failed_answer_is_logged(client, db, gemini, start_worker, caplog):
    caplog.set_level(logging.INFO)
    gemini.plan = ["break", "break", "break"]  # every attempt breaks off halfway
    start_worker()
    question_id = (await client.post("/messages", json={"message": "hi"})).json()["message_id"]
    async with asyncio.timeout(8):
        while await db.fetchval("SELECT status FROM messages WHERE id = $1", question_id) != "failed":
            await asyncio.sleep(0.05)

    results = [record.result for record in lines(caplog, "answer")]
    assert results == ["retry", "retry", "failed"]
    # Each broken try sent words, which Gemini bills. Their cost is kept on the question, so no spend is lost.
    wasted = await db.fetchval("SELECT cost_usd FROM messages WHERE id = $1", question_id)
    assert float(wasted) == round(3 * cost_usd(3, 4), 8)


async def test_summary_is_logged_and_counted(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=5)

    async def fake_generate(**_):
        return SimpleNamespace(text=" The user is Kavay. ", usage_metadata=usage)

    monkeypatch.setattr(llm.client.aio.models, "generate_content", fake_generate)
    costs = llm.track_spend()
    summary = await llm.summarize("", [Message(role="user", text="My name is Kavay")])

    assert summary == "The user is Kavay."
    line = lines(caplog, "summary")[0]
    assert (line.input_tokens, line.output_tokens, line.folded_messages) == (100, 25, 1)  # thinking counts as output
    assert line.cost_usd == round(cost_usd(100, 25), 8)
    assert costs == [cost_usd(100, 25)]  # the worker adds this to the answer's cost


async def test_no_message_text_in_any_line(client, db, start_worker, caplog):
    caplog.set_level(logging.DEBUG)
    start_worker()
    question_id = (await client.post("/messages", json={"message": SECRET_TEXT})).json()["message_id"]
    await wait_for_reply(db, question_id)
    await asyncio.sleep(0.1)

    for formatter in (JsonFormatter(), TextFormatter()):
        for record in caplog.records:
            line = formatter.format(record)
            assert SECRET_TEXT not in line
            assert KEY not in line


def test_json_line_is_one_object():
    record = logging.LogRecord("app.worker", logging.INFO, "", 0, "answer", None, None)
    record.result, record.cost_usd = "done", 0.0004
    line = json.loads(JsonFormatter().format(record))
    assert (line["event"], line["result"], line["cost_usd"], line["level"]) == ("answer", "done", 0.0004, "INFO")
