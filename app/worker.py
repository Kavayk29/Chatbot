"""The worker: takes questions from the queue, asks Gemini and saves the answers.

Run it next to the API:  python -m app.worker
Start as many as you need. Each one answers up to WORKER_CONCURRENCY chats at the same time.
"""

import asyncio
import logging
import signal

import asyncpg

from app import live, message_queue, storage
from app.chat_service import load_history
from app.config import get_settings
from app.history import Message
from app.llm import LLMError, open_stream
from app.message_queue import Job

settings = get_settings()
logger = logging.getLogger("app.worker")

UNKNOWN_ERROR = "Something went wrong while answering. Please try again."
DATABASE_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
DATABASE_RETRY_SECONDS = 2


# ---------- One question ----------

async def answer(job: Job) -> None:
    """Ask Gemini, pass the words on live, then save the complete answer."""
    if job.attempts > settings.message_max_attempts:  # earlier workers died while answering it
        return await _fail(job, UNKNOWN_ERROR)

    await live.publish_started(job.conversation_id, job.message_id)
    try:
        conversation = await load_history(job.conversation_id, Message(role="user", text=job.text))
        if conversation is None:
            return  # the chat was deleted
        try:
            stream = await open_stream(conversation)
        except LLMError as error:  # llm.py has already retried this several times
            return await _fail(job, error.message)
        pieces: list[str] = []
        async for piece in stream:
            pieces.append(piece)
            await live.publish(job.conversation_id, "piece", job.message_id, text=piece)
        reply = "".join(pieces)
        version = await message_queue.complete(
            job, conversation, reply, stream.usage.input_tokens, stream.usage.output_tokens
        )
    except Exception as error:
        known = isinstance(error, LLMError)
        logger.warning("Message %d, attempt %d broke off: %r", job.message_id, job.attempts, error, exc_info=not known)
        if job.attempts >= settings.message_max_attempts:
            return await _fail(job, error.message if known else UNKNOWN_ERROR)
        if await message_queue.put_back(job, delay_seconds=settings.llm_retry_base_seconds * 2 ** (job.attempts - 1)):
            await live.publish(job.conversation_id, "reset", job.message_id)
        return

    if version is None:
        logger.warning("Message %d: another worker took over or the chat was deleted; answer dropped", job.message_id)
        return
    # Everything is saved now. Only then tell the pages and refresh the cache.
    # "done" carries the whole text, in case a page missed some of the live words.
    await live.publish(job.conversation_id, "done", job.message_id, text=reply)
    conversation.messages.append(Message(role="model", text=reply))
    conversation.version = version
    await storage.save_hot(job.conversation_id, conversation)


async def _fail(job: Job, error: str) -> None:
    if await message_queue.fail(job, error):
        await live.publish(job.conversation_id, "failed", job.message_id, error=error)


async def _keep_lease(job: Job) -> None:
    """Renew the lease regularly. Returns when it is lost, so this worker must stop working on the question."""
    while True:
        await asyncio.sleep(settings.lease_seconds / 3)
        try:
            if not await message_queue.renew_lease(job):
                return
        except DATABASE_ERRORS as error:
            logger.warning("Could not renew the lease of message %d: %r", job.message_id, error)


async def process(job: Job) -> None:
    """Answer one question while keeping its lease alive."""
    work = asyncio.create_task(answer(job))
    lease = asyncio.create_task(_keep_lease(job))
    try:
        await asyncio.wait({work, lease}, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            work.result()  # raises if even the error handling failed
        else:
            logger.warning("Message %d: lease lost, stopping", job.message_id)
    except asyncio.CancelledError:  # the worker is shutting down: hand the question to another worker
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        if await message_queue.put_back(job, count_attempt=False):
            await live.publish(job.conversation_id, "reset", job.message_id)
        raise
    except Exception:
        # For example, Postgres is down. The lease runs out and the question is picked up again.
        logger.exception("Message %d: could not save the result", job.message_id)
    finally:
        work.cancel()
        lease.cancel()
        await asyncio.gather(work, lease, return_exceptions=True)


# ---------- The loop ----------

async def _listen(wake: asyncio.Event) -> None:
    """Wake up as soon as a message is queued. Without this connection, the regular check still finds it."""
    while True:
        try:
            conn = await asyncpg.connect(settings.database_url)
            try:
                await conn.add_listener(message_queue.CHANNEL, lambda *_: wake.set())
                while not conn.is_closed():
                    await asyncio.sleep(DATABASE_RETRY_SECONDS)
            finally:
                await conn.close()
        except DATABASE_ERRORS as error:
            logger.warning("Lost the queue notifications: %r", error)
        await asyncio.sleep(DATABASE_RETRY_SECONDS)


async def run(stop: asyncio.Event) -> None:
    """Claim and answer questions until stop is set. Then finish the running answers, within a time limit."""
    wake = asyncio.Event()
    running: set[asyncio.Task] = set()

    def finished(task: asyncio.Task) -> None:
        running.discard(task)
        wake.set()

    async def wake_on_stop() -> None:
        await stop.wait()
        wake.set()

    helpers = [asyncio.create_task(_listen(wake)), asyncio.create_task(wake_on_stop())]
    try:
        while not stop.is_set():
            wake.clear()  # before looking, so a message that arrives while we look is not missed
            job = None
            if len(running) < settings.worker_concurrency:
                try:
                    job = await message_queue.claim()
                except DATABASE_ERRORS as error:
                    logger.warning("Cannot read the queue: %r", error)
            if job is not None:
                task = asyncio.create_task(process(job))
                running.add(task)
                task.add_done_callback(finished)
                continue
            try:
                # The regular check also finds questions whose worker died.
                await asyncio.wait_for(wake.wait(), settings.queue_poll_seconds)
            except TimeoutError:
                pass
        if running:
            logger.info("Stopping: finishing %d answers", len(running))
            await asyncio.wait(running, timeout=settings.worker_shutdown_seconds)
    finally:
        left = [*running, *helpers]
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK exists only on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: loop.call_soon_threadsafe(stop.set))
    await storage.connect()
    logger.info("Worker ready, up to %d chats at once", settings.worker_concurrency)
    try:
        await run(stop)
    finally:
        await storage.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
