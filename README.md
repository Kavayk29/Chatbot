# LLM Gateway

A production-style FastAPI service that sits between client apps and an LLM (Google Gemini). Clients send chat messages. The gateway handles authentication, validation, conversation memory and streaming, and returns the model's reply along with token usage.

## Features

- **API-key authentication** with the `x-api-key` header. Keys are compared in constant time.
- **Strict input validation.** Messages have length limits, and unknown fields are rejected with a 422 instead of being silently ignored.
- **`POST /chat`** returns the full reply as JSON, with input and output token counts.
- **`POST /chat/stream`** streams the reply as Server-Sent Events while the model writes it.
- **Conversation memory.** The server creates a `conversation_id`, and clients send it back to continue a chat. Both endpoints share the same memory.
- **Rolling summary.** When a chat exceeds its token budget, the oldest messages are folded into a summary by the LLM, so older context is kept as a gist. If summarizing fails, the chat continues without it.
- **Hot and cold storage.** Active chats live in Redis with a TTL. Archived chats live in PostgreSQL.
- **Per-conversation lock.** Two requests can't write to the same chat at the same time; the second one gets a 409.
- **Configuration from environment variables** with fail-fast validation at startup (pydantic-settings).

## Architecture

![Architecture: client, FastAPI app, Gemini API, Redis and Postgres](docs/architecture.png)

Dashed arrows with a status code are early exits. The web UI and the archive job are also dashed because they are not built yet.

## How a request flows

```
Client ──► auth.py        check x-api-key                  (401 / 422)
       ──► models.py      validate the JSON body           (422)
       ──► chat_service   find or create the conversation  (404)
                          lock it                          (409)
                          load memory: Redis, then Postgres
                          add the message, fold old ones into the summary if over budget
       ──► llm.py         ask Gemini: system rules + summary + recent messages
       ──► chat_service   save to Redis, release the lock (always, in finally)
       ──► Client         JSON reply, or an SSE stream
```

The cheap checks run first. The paid Gemini call runs only when every check has passed.

## Tech stack

| Layer | Tool |
|---|---|
| API | FastAPI, Uvicorn, native SSE (`fastapi.sse`) |
| LLM | Google Gemini via `google-genai` (async client) |
| Hot storage | Redis 7 (`redis.asyncio`) |
| Cold storage | PostgreSQL 17 (`asyncpg`) |
| Config | pydantic-settings |
| Local infrastructure | Docker Compose |

## Project structure

```
app/
├── main.py           # app, lifespan (connects databases on startup), /health
├── config.py         # all settings, read from env variables / .env
├── auth.py           # x-api-key check
├── models.py         # request and response shapes
├── routers/chat.py   # POST /chat and POST /chat/stream
├── chat_service.py   # one chat turn: lock, load, summarize, save, unlock
├── history.py        # pure logic: messages, token estimates, what to summarize
├── llm.py            # Gemini calls: reply, stream, summarize
└── storage.py        # Redis (hot chats, locks) and Postgres (archive)
docker-compose.yml    # local Redis and Postgres
```

The router calls `llm.py` for the reply, and `chat_service.py` calls it only to summarize old messages. Switching the LLM provider changes only `llm.py`, and switching databases changes only `storage.py`.

## Run locally

Requirements: Python 3.11+, Docker Desktop, and a Gemini API key from [Google AI Studio](https://aistudio.google.com).

```bash
# 1. Install
python -m venv .venv
.venv\Scripts\activate            # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt

# 2. Configure
copy .env.example .env            # macOS/Linux: cp .env.example .env
#    then set GEMINI_API_KEY, and set GATEWAY_API_KEY to a long random string:
python -c "import secrets; print(secrets.token_urlsafe(32))"

# 3. Start Redis and Postgres
docker compose up -d

# 4. Start the API
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs for the interactive API docs.

## Using the API

**Start a conversation.** Leave out `conversation_id`:

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "x-api-key: YOUR_GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"message": "My name is Kavay."}'
```

```json
{
  "conversation_id": "5ec22807-bcb1-418a-8001-77f73738d96e",
  "reply": "Hello Kavay, it's great to meet you!",
  "model": "gemini-2.5-flash",
  "usage": {"input_tokens": 14, "output_tokens": 10}
}
```

**Continue it.** Send the `conversation_id` back in the body:

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "x-api-key: YOUR_GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"message": "What is my name?", "conversation_id": "5ec22807-bcb1-418a-8001-77f73738d96e"}'
```

**Stream it.** Same body, different endpoint (`-N` turns off curl's buffering):

```bash
curl -N -X POST http://127.0.0.1:8000/chat/stream \
  -H "x-api-key: YOUR_GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"message": "Explain Redis in two sentences.", "conversation_id": "5ec22807-..."}'
```

```
event: conversation
data: {"conversation_id": "5ec22807-..."}

data: "Redis is an in-memory"

data: " data store..."

data: [DONE]
```

### Status codes

| Code | When |
|---|---|
| 200 | Reply returned (JSON or stream) |
| 401 | Wrong `x-api-key` |
| 404 | `conversation_id` not found or expired |
| 409 | The conversation is already answering a message |
| 422 | Missing key, empty or too-long message, or unknown field |

## Configuration

All settings come from environment variables or `.env`. See `.env.example`.

| Variable | Default | Purpose |
|---|---|---|
| `GATEWAY_API_KEY` | (required) | Key clients must send in `x-api-key` |
| `GEMINI_API_KEY` | (required) | Google AI Studio key |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Model used for replies and summaries |
| `MAX_INPUT_CHARS` | `4000` | Longest message accepted |
| `HISTORY_MAX_TOKENS` | `8000` | Token budget for summary + messages per call |
| `SUMMARY_MAX_TOKENS` | `500` | Cap on the rolling summary |
| `REDIS_URL` | local Docker Redis | Hot storage |
| `DATABASE_URL` | local Docker Postgres | Archive |
| `HOT_IDLE_SECONDS` | `1800` | Idle time before a chat counts as finished |
| `HOT_TTL_SECONDS` | `86400` | Safety-net expiry for chats in Redis |
| `ARCHIVE_DAYS` | `30` | How long archived chats are kept |

## Design decisions

- **The server owns the history.** Clients send only the new message and the `conversation_id`, so they can't inject fake earlier messages.
- **The token budget is separate from the model's context window.** Every call resends the history, so the budget limits cost and latency, not just size. When the budget is exceeded, the history is trimmed to half the budget, so the summary call is needed only every few messages.
- **The Redis TTL is longer than the idle timeout.** An archiving job can move idle chats to Postgres before Redis expires them, and the TTL is only a safety net.
- **Errors happen before streaming starts.** Lookups and locks run as a FastAPI dependency, so a 404 or 409 is a real status code, not an error inside a 200 stream.

## Roadmap

- [x] Auth, validation, `POST /chat`
- [x] SSE streaming
- [x] Conversation memory with rolling summaries, Redis and Postgres
- [ ] Background job that archives idle chats to Postgres
- [ ] `GET /chat/{id}` and `DELETE /chat/{id}`
- [ ] Per-client API keys and conversation ownership
- [ ] Retries with backoff on 429/5xx, clean 503/504 errors
- [ ] Structured logging of latency, tokens and cost
- [ ] pytest suite and GitHub Actions CI
- [ ] Docker image and deployment (Render + Upstash + Neon)
