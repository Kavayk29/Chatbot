from fastapi import FastAPI

from app.config import get_settings
from app.routers import chat

settings = get_settings()

app = FastAPI(title=settings.app_name, version="0.1.0")
app.include_router(chat.router)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok"}


