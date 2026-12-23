"""The worker: takes questions from the queue, asks Gemini and saves the answers.

Run it next to the API:  python -m app.worker
Start as many as you need. Each one answers up to WORKER_CONCURRENCY chats at the same time.
"""

import asyncio
import logging
import signal
import time

import asyncpg

from app import live, message_queue, storage
from app.chat_service import load_history
from app.config import get_settings
from app.history import Message
from app.llm import LLMError, cost_usd, open_stream, track_spend
from app.logging_setup import request_context, setup_logging
from app.message_queue import Job

settings = get_settings()
logger = logging.getLogger("app.worker")

UNKNOWN_ERROR = "Something went wrong while answering. Please try again."
DATABASE_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
DATABASE_RETRY_SECONDS = 2


# ---------- One question ----------

async def answer(job: Job) -> None:
    """Ask Gemini, pass the words on live, then save the complete answer."""
    log = AnswerLog(job, time.perf_counter())
    if job.attempts > settings.message_max_attempts:  # earlier workers died while answering it
        return await _fail(job, UNKNOWN_ERROR, log, "WorkerDied")

    summary_costs = track_spend()  # a summary made while loading the history is part of this attempt's cost
    stream = None
    await live.publish_started(job.conversation_id, job.message_id)
    try:
        conversation = await load_history(job.conversation_id, Message(role="user", text=job.text))
        if conversation is None:
            return log.write("dropped", error_type="ChatDeleted")
        try:
            stream = await open_stream(conversation)
        except LLMError as error:  # llm.py has already retried this several times
            await _record_waste(job, log, None, summary_costs)
            return await _fail(job, error.message, log, type(error).__name__)
        log.first_word()
        pieces: list[str] = []
        async for piece in stream:
            pieces.append(piece)
            await live.publish(job.conversation_id, "piece", job.message_id, text=piece)
        reply = "".join(pieces)
        spend = log.add_usage(stream, summary_costs)
        version = await message_queue.complete(
            job, conversation, reply, stream.usage.input_tokens, stream.usage.output_tokens,
            spend["thinking_tokens"], spend["cost_usd"],
        )
    except Exception as error:
        known = isinstance(error, LLMError)
        logger.warning("answer broke off", extra={"message_id": job.message_id}, exc_info=not known)
        await _record_waste(job, log, stream, summary_costs)
        if job.attempts >= settings.message_max_attempts:
            return await _fail(job, error.message if known else UNKNOWN_ERROR, log, type(error).__name__)
        if await message_queue.put_back(job, delay_seconds=settings.llm_retry_base_seconds * 2 ** (job.attempts - 1)):
            await live.publish(job.conversation_id, "reset", job.message_id)
        return log.write("retry", error_type=type(error).__name__)

    if version is None:
        return log.write("dropped", error_type="ClaimLost")  # another worker took over, or the chat was deleted
    log.write("done")
    # Everything is saved now. Only then tell the pages and refresh the cache.
    # "done" carries the whole text, in case a page missed some of the live words.
    await live.publish(job.conversation_id, "done", job.message_id, text=reply)
    conversation.messages.append(Message(role="model", text=reply))
    conversation.version = version
    await storage.save_hot(job.conversation_id, conversation)


async def _record_waste(job: Job, log: "AnswerLog", stream, summary_costs: list[float]) -> None:
    """Gemini bills a reply that broke off for the words it did send. Save that, so no spending goes missing."""
    spend = log.add_usage(stream, summary_costs)
    if spend["cost_usd"] > 0:
        try:
            await message_queue.add_cost(job, spend["cost_usd"])
        except DATABASE_ERRORS as error:
            logger.warning("could not save the cost", extra={"message_id": job.message_id, "error": repr(error)})


class AnswerLog:
    """Collects the times of one attempt and writes its log line: how long the user waited, and what it cost."""

    def __init__(self, job: Job, started: float) -> None:
        self.job, self.started = job, started
        self.first_word_ms: int | None = None
        self.usage: dict = {}

    def _ms(self) -> int:
        return round((time.perf_counter() - self.started) * 1000)

    def first_word(self) -> None:
        self.first_word_ms = self._ms()

    def add_usage(self, stream, summary_costs: list[float]) -> dict:
        """Tokens and cost of this attempt so far: the reply (even a broken one) plus any summary."""
        fields: dict = {}
        cost = sum(summary_costs)
        if summary_costs:
            fields["summary_cost_usd"] = round(cost, 8)
        if stream is not None:
            usage, thinking = stream.usage, getattr(stream, "thinking_tokens", 0)
            cost += cost_usd(usage.input_tokens, usage.output_tokens + thinking)
            fields |= {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens, "thinking_tokens": thinking}
        fields["cost_usd"] = round(cost, 8)
        self.usage = fields
        return {"thinking_tokens": fields.get("thinking_tokens", 0), "cost_usd": cost}

    def write(self, result: str, **fields) -> None:
        level = logging.INFO if result == "done" else logging.WARNING
        logger.log(
            level,
            "answer",
            extra={
                "result": result,
                "message_id": self.job.message_id,
                "conversation_id": self.job.conversation_id,
                "attempt": self.job.attempts,
                "user_id": self.job.user_id,
                "model": settings.gemini_model,
                "queue_wait_ms": self.job.queue_wait_ms,
                "first_word_ms": self.first_word_ms,
                "total_ms": self._ms(),
                **self.usage,
                **fields,
            },
        )


async def _fail(job: Job, error: str, log: AnswerLog, error_type: str) -> None:
    log.write("failed", error_type=error_type)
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
            logger.warning("could not renew the lease", extra={"message_id": job.message_id, "error": repr(error)})


async def process(job: Job) -> None:
    """Answer one question while keeping its lease alive."""
    # This task's log lines carry the id of the request that sent the question.
    request_context.set({"request_id": job.request_id, "user_id": None})
    work = asyncio.create_task(answer(job))
    lease = asyncio.create_task(_keep_lease(job))
    try:
        await asyncio.wait({work, lease}, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            work.result()  # raises if even the error handling failed
        else:
            logger.warning("lease lost, stopping", extra={"message_id": job.message_id})
    except asyncio.CancelledError:  # the worker is shutting down: hand the question to another worker
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        if await message_queue.put_back(job, count_attempt=False):
            await live.publish(job.conversation_id, "reset", job.message_id)
        raise
    except Exception:
        # For example, Postgres is down. The lease runs out and the question is picked up again.
        logger.exception("could not save the result", extra={"message_id": job.message_id})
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
    setup_logging()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK exists only on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: loop.call_soon_threadsafe(stop.set))
    await storage.connect()
    logger.info("worker ready", extra={"concurrency": settings.worker_concurrency})
    try:
        await run(stop)
    finally:
        await storage.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
