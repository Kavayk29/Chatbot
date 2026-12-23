"""Logging for the API and the worker: one line per event, as JSON when deployed or as readable text locally.

Log lines never contain message text, API keys, cookies or emails. Only ids, times, counts and costs.

Usage:
    logger.info("answer", extra={"message_id": 42, "total_ms": 6400})

Every line also gets the request id of the request (or the queued message) it belongs to, so one search
for that id shows the message's whole path through the API and the worker.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

from app.config import get_settings

# The request (or message) being handled. A dict, so code deeper down can add the user id to it,
# even from a task that got a copy of this context.
request_context: ContextVar[dict | None] = ContextVar("request_context", default=None)

# Attributes every LogRecord has. Anything else on a record came from `extra=` and is logged as a field.
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "taskName", "color_message"}


def current_request_id() -> str | None:
    context = request_context.get()
    return context.get("request_id") if context else None


def set_user(user_id: int) -> None:
    """Remember who made the current request, for its log line."""
    if (context := request_context.get()) is not None:
        context["user_id"] = user_id


def _fields(record: logging.LogRecord) -> dict:
    return {key: value for key, value in vars(record).items() if key not in _STANDARD and value is not None}


_make_record = logging.getLogRecordFactory()


def _record_with_request_id(*args, **kwargs) -> logging.LogRecord:
    """Stamp the request id on each line when it is created, while the request's context is still active."""
    record = _make_record(*args, **kwargs)
    record.request_id = current_request_id()
    return record


class JsonFormatter(logging.Formatter):
    """One JSON object per line, which log tools can filter and add up."""

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
            **_fields(record),
        }
        if record.exc_info:
            line["error"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


class TextFormatter(logging.Formatter):
    """Readable lines for your own terminal: the event, then its fields as key=value."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        if fields := _fields(record):
            line += "  " + " ".join(f"{key}={value}" for key, value in fields.items())
        return line


def setup_logging() -> None:
    """Send all logs to stdout, where the terminal, Docker or Render picks them up."""
    settings = get_settings()
    logging.setLogRecordFactory(_record_with_request_id)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if settings.log_format == "json" else TextFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level.upper())
    # Uvicorn's own lines use the same format. Its access lines are replaced by ours, which have more fields.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("httpx", "httpx2", "httpcore", "google_genai"):  # one line per HTTP call is too much
        logging.getLogger(name).setLevel(logging.WARNING)
