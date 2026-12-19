import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import storage
from app.config import get_settings
from app.llm import LLMError
from app.routers import auth, chat, conversations

settings = get_settings()
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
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
            logger.info("Cleanup: deleted %d old chats", deleted)
        except Exception:
            logger.exception("Cleanup failed; trying again tomorrow")
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once when the server starts: open the database connections.
    await storage.connect()
    cleanup = asyncio.create_task(_delete_old_chats_daily())
    yield  # the app serves requests while paused here
    # Runs once when the server stops: close them cleanly.
    cleanup.cancel()
    await storage.disconnect()


app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan)
# Used only by the Google login, to remember the request for the few minutes the user is on Google's page.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.oauth_state_secret,
    session_cookie="oauth_state",
    max_age=10 * 60,
    same_site="lax",
    https_only=settings.cookie_secure,
)
app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(conversations.router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(LLMError)
async def llm_error(request: Request, error: LLMError) -> JSONResponse:
    """Gemini failed even after the retries: 503 (busy) or 504 (too slow) with a clear message."""
    return JSONResponse({"detail": error.message}, status_code=error.status_code)


@app.get("/", include_in_schema=False)
def web_page():
    return FileResponse(STATIC_DIR / "index.html", headers=PAGE_HEADERS)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok"}
