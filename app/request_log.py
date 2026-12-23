"""Gives every HTTP request an id and writes one log line when it ends.

A plain ASGI middleware, not BaseHTTPMiddleware, so streamed answers and live updates pass through unchanged.
"""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.logging_setup import request_context

logger = logging.getLogger("app.request")

HEADER = b"x-request-id"
# A caller may send its own id (for example a load balancer), but only a short, plain one.
VALID_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
QUIET_PATHS = ("/static/", "/health", "/favicon")  # too many lines and nothing to learn from them


class RequestLogMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        sent = dict(scope["headers"]).get(HEADER, b"").decode("latin-1")
        request_id = sent if VALID_ID.fullmatch(sent) else uuid.uuid4().hex
        context = {"request_id": request_id, "user_id": None}
        token = request_context.set(context)
        status = 500  # if the app fails before it answers
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (HEADER, request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            path = scope["path"]
            if not path.startswith(QUIET_PATHS):
                level = logging.ERROR if status >= 500 else logging.INFO
                logger.log(
                    level,
                    "request",
                    extra={
                        "method": scope["method"],
                        "path": path,
                        "status": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000),
                        "user_id": context["user_id"],
                    },
                )
            request_context.reset(token)
