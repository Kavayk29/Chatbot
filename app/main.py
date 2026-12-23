import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import storage
from app.config import get_settings
from app.logging_setup import setup_logging
from app.request_log import RequestLogMiddleware
from app.routers import auth, chat, conversations

settings = get_settings()
setup_logging()
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60  # this is 24 hours in seconds, which is the interval for deleting old chats
# The page may only run our own script, so injected code in a message cannot run.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "Cache-Control": "no-cache",
}


async def _delete_old_chats_daily() -> None:
    while True:
        try:
            deleted = await storage.delete_old_conversations()
            logger.info("cleanup", extra={"deleted_chats": deleted})
        except Exception:
            logger.exception("Cleanup failed; trying again tomorrow")
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once when the server starts: open the database connections.
    await storage.connect()
    cleanup = asyncio.create_task(_delete_old_chats_daily())
    stop_worker, worker_task = asyncio.Event(), None
    if settings.run_worker_in_api:
        from app import worker  # only needed in this mode

        worker_task = asyncio.create_task(worker.run(stop_worker))
        logger.info("worker running inside the API", extra={"concurrency": settings.worker_concurrency})
    yield  # the app serves requests while paused here
    # Runs once when the server stops: let the worker finish or hand back its answers, then close the connections.
    if worker_task is not None:
        stop_worker.set()
        await asyncio.gather(worker_task, return_exceptions=True)
    cleanup.cancel()
    await storage.disconnect()


app = FastAPI(title=settings.app_name, version="0.3.0", lifespan=lifespan)
# Used only by the Google login, to remember the request for the few minutes the user is on Google's page.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.oauth_state_secret,
    session_cookie="oauth_state",
    max_age=10 * 60,
    same_site="lax",
    https_only=settings.cookie_secure,
)
# Added last, so it runs first and its log line covers the whole request.
app.add_middleware(RequestLogMiddleware)
app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(conversations.router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def web_page():
    return FileResponse(STATIC_DIR / "index.html", headers=PAGE_HEADERS)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok"}
