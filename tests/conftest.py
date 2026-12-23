"""The tests use the real Postgres and Redis from docker-compose.yml, but separate databases. Gemini is faked."""

import os

LOCAL_POSTGRES = "postgresql://gateway:gateway_local@localhost:5432"
TEST_DATABASE = os.environ.get("TEST_DATABASE", "gateway_test")
# Set before the app is imported, so a test can never touch the databases named in .env.
os.environ.update(
    DATABASE_URL=f"{LOCAL_POSTGRES}/{TEST_DATABASE}",
    REDIS_URL=os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/1"),
    GEMINI_API_KEY="not-a-real-key",
    LEASE_SECONDS="1.5",
    QUEUE_POLL_SECONDS="0.2",
    LLM_RETRY_BASE_SECONDS="0.05",
    WORKER_SHUTDOWN_SECONDS="0.2",
    QUEUE_MAX_PER_USER="5",
    CHAT_WAIT_SECONDS="10",
)

import asyncio  # noqa: E402

import asyncpg  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from app import live, storage, worker  # noqa: E402
from app.models import Usage  # noqa: E402


@pytest_asyncio.fixture
async def db():
    """Empty databases for each test."""
    admin = await asyncpg.connect(f"{LOCAL_POSTGRES}/gateway")
    if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", TEST_DATABASE):
        await admin.execute(f'CREATE DATABASE "{TEST_DATABASE}"')
    await admin.close()
    await storage.connect()
    live._paused_until = 0
    await storage.postgres().execute("TRUNCATE users, conversations, messages RESTART IDENTITY CASCADE")
    await storage.cache().flushdb()
    yield storage.postgres()
    await storage.disconnect()


@pytest_asyncio.fixture
async def user(db):
    return await storage.create_api_user("tester", "tester-hash")


class FakeGemini:
    """Answers "re: <question>" in small pieces, and records what it was asked."""

    def __init__(self):
        self.calls = []  # the conversation of every call
        self.delay = 0.01  # seconds before each piece
        self.plan = []  # for the next calls: an exception to raise at the start, or "break" to stop halfway
        self.running = {}  # by the chat's first message
        self.overlap = False  # True if one chat was answered twice at the same time

    async def open_stream(self, conversation):
        self.calls.append([m.text for m in conversation.messages])
        step = self.plan.pop(0) if self.plan else None
        if isinstance(step, Exception):
            raise step
        return FakeStream(self, conversation.messages, step)


class FakeStream:
    usage = Usage(input_tokens=3, output_tokens=4)

    def __init__(self, gemini, messages, step):
        self.gemini, self.messages, self.step = gemini, messages, step

    async def __aiter__(self):
        chat = self.messages[0].text
        if self.gemini.running.get(chat):
            self.gemini.overlap = True
        self.gemini.running[chat] = True
        try:
            for piece in ("re", ": ", self.messages[-1].text):
                await asyncio.sleep(self.gemini.delay)
                yield piece
                if self.step == "break":
                    raise worker.LLMError()
        finally:
            self.gemini.running[chat] = False


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(worker, "open_stream", fake.open_stream)
    return fake


@pytest_asyncio.fixture
async def start_worker(db, gemini):
    """Call it to start a worker; call it twice for two workers."""
    stops, tasks = [], []

    def start():
        stop = asyncio.Event()
        stops.append(stop)
        tasks.append(asyncio.create_task(worker.run(stop)))
        return stop, tasks[-1]

    yield start
    for stop in stops:
        stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
