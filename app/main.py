from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import storage
from app.config import get_settings
from app.routers import chat

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once when the server starts: open the database connections.
    await storage.connect()
    yield  # the app serves requests while paused here
    # Runs once when the server stops: close them cleanly.
    await storage.disconnect()


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.include_router(chat.router)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok"}


