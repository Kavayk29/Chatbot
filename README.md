# LLM Gateway

A production-style FastAPI service that sits between client apps and an LLM (Google Gemini). Clients send chat messages. The gateway handles authentication, validation, conversation memory and streaming, and returns the model's reply along with token usage.

## Features

- **Web UI with Google login**: streaming replies, the list of past chats, and delete.
- **Two ways to authenticate.** Browsers use a session cookie (`HttpOnly`, `SameSite=Lax`, `Secure` when deployed). Other clients send an API key in `x-api-key`. Only hashes of sessions and keys are stored.
- **Conversation ownership.** Each chat belongs to the user who started it. Anyone else gets a 404, as if it did not exist.
- **Strict input validation.** Messages have length limits, and unknown fields are rejected with a 422 instead of being silently ignored.
- **`POST /chat`** returns the full reply as JSON, with input and output token counts.
- **`POST /chat/stream`** streams the reply as Server-Sent Events while the model writes it.
- **Conversation memory.** The server creates a `conversation_id`, and clients send it back to continue a chat. Both endpoints share the same memory.
- **Rolling summary.** When a chat exceeds its token budget, the oldest messages are folded into a summary by the LLM, so older context is kept as a gist. If summarizing fails, the chat continues without it.
- **Permanent storage with a cache.** PostgreSQL keeps every message. Redis caches active chats, so losing Redis loses no chats. Chats unused for 30 days are deleted.
- **Retries and time limits.** Temporary Gemini failures are retried with exponential backoff and jitter, within a total time limit. If Gemini still fails, the user gets a clear 503 or 504.
- **Per-conversation lock.** Two requests can't write to the same chat at the same time; the second one gets a 409.
- **Configuration from environment variables** with fail-fast validation at startup (pydantic-settings).

## Architecture

![Architecture: client, FastAPI app, Gemini API, Redis and Postgres](docs/architecture.png)

Dashed arrows with a status code are early exits. Browsers send a session cookie, and other clients send an API key.

## How a request flows

```
Client ──► auth.py        session cookie or API key: which user? (401)
       ──► models.py      validate the JSON body           (422)
       ──► chat_service   find or create this user's chat  (404)
                          lock it                          (409)
                          load memory: Redis, then Postgres
                          add the message, fold old ones into the summary if over budget
       ──► llm.py         ask Gemini: system rules + summary + recent messages
       ──► chat_service   save to Postgres, refresh Redis, release the lock (always, in finally)
       ──► Client         JSON reply, or an SSE stream
```

The cheap checks run first. The paid Gemini call runs only when every check has passed.

## Tech stack

| Layer | Tool |
|---|---|
| API | FastAPI, Uvicorn, native SSE (`fastapi.sse`) |
| LLM | Google Gemini via `google-genai` (async client) |
| Permanent storage | PostgreSQL 17 (`asyncpg`) |
| Cache, sessions, locks | Redis 7 (`redis.asyncio`) |
| Google login | Authlib (OAuth 2.0 / OpenID Connect with PKCE) |
| Web UI | Plain HTML, CSS and JavaScript, served by FastAPI |
| Config | pydantic-settings |
| Local infrastructure | Docker Compose |

## Project structure

```
app/
├── main.py           # app, lifespan (connects databases on startup), /health
├── config.py         # all settings, read from env variables / .env
├── auth.py           # session cookie or API key to user
├── create_user.py    # command: add a user and print their API key
├── models.py         # request and response shapes
├── routers/
│   ├── chat.py           # POST /chat and POST /chat/stream
│   ├── conversations.py  # list, open and delete saved chats
│   └── auth.py           # Google login, logout
├── chat_service.py   # one chat turn: lock, load, summarize, save, unlock
├── history.py        # pure logic: messages, token estimates, what to summarize
├── llm.py            # Gemini calls: reply, stream, summarize
├── static/           # web UI
└── storage.py        # Postgres (users, every message) and Redis (cache, sessions, locks)
docker-compose.yml    # local Redis and Postgres
```

The router calls `llm.py` for the reply, and `chat_service.py` calls it only to summarize old messages. Switching the LLM provider changes only `llm.py`, and switching databases changes only `storage.py`.

## Run locally

Requirements: Python 3.12+, Docker Desktop, and a Gemini API key from [Google AI Studio](https://aistudio.google.com).

```bash
# 1. Install
python -m venv .venv
.venv\Scripts\activate            # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt

# 2. Configure
copy .env.example .env            # macOS/Linux: cp .env.example .env
#    then set GEMINI_API_KEY

# 3. Start Redis and Postgres
docker compose up -d

# 4. Create a user. This prints their API key once, so copy it
python -m app.create_user rahul

# 5. Start the API
uvicorn app.main:app --reload
```

Open http://localhost:8000 for the web UI (log in with the API key from step 4), or http://localhost:8000/docs for the API docs.

### Turn on Google login

1. In [Google Cloud Console](https://console.cloud.google.com/auth/clients), create an OAuth client of type **Web application**.
2. Add `http://localhost:8000/auth/callback` as an authorized redirect URI.
3. Put the client ID and secret in `.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, then restart the server.

The web UI then shows "Sign in with Google" instead of the API key form. API keys keep working for other clients.

## Using the API

**Start a conversation.** Leave out `conversation_id`:

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "x-api-key: YOUR_API_KEY" -H "Content-Type: application/json" \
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
  -H "x-api-key: YOUR_API_KEY" -H "Content-Type: application/json" \
  -d '{"message": "What is my name?", "conversation_id": "5ec22807-bcb1-418a-8001-77f73738d96e"}'
```

**Stream it.** Same body, different endpoint (`-N` turns off curl's buffering):

```bash
curl -N -X POST http://127.0.0.1:8000/chat/stream \
  -H "x-api-key: YOUR_API_KEY" -H "Content-Type: application/json" \
  -d '{"message": "Explain Redis in two sentences.", "conversation_id": "5ec22807-..."}'
```

```
event: conversation
data: {"conversation_id": "5ec22807-..."}

data: "Redis is an in-memory"

data: " data store..."

data: [DONE]
```

**Manage saved chats** (same authentication):

| Endpoint | Purpose |
|---|---|
| `GET /conversations` | The user's chats, most recent first |
| `GET /conversations/{id}` | Every message of one chat |
| `DELETE /conversations/{id}` | Delete one chat permanently |

### Status codes

| Code | When |
|---|---|
| 200 | Reply returned (JSON or stream) |
| 401 | Not logged in, expired session, or wrong `x-api-key` |
| 404 | `conversation_id` not found, expired, or owned by another user |
| 409 | The conversation is already answering a message |
| 422 | Empty or too-long message, or unknown field |
| 503 | Gemini is still unavailable after the retries |
| 504 | Gemini did not answer within the time limit |

If a stream breaks after it has started, the last event is `event: error` with a message, and the turn is not saved.

## Configuration

All settings come from environment variables or `.env`. See `.env.example`.

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | (required) | Google AI Studio key |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Model used for replies and summaries |
| `MAX_INPUT_CHARS` | `4000` | Longest message accepted |
| `HISTORY_MAX_TOKENS` | `8000` | Token budget for summary + messages per call |
| `SUMMARY_MAX_TOKENS` | `500` | Cap on the rolling summary |
| `LLM_TIMEOUT_SECONDS` | `30` | Limit for one attempt, or for the next piece of a stream |
| `LLM_MAX_RETRIES` | `3` | Extra attempts after a temporary failure |
| `LLM_TOTAL_TIMEOUT_SECONDS` | `60` | Limit for a reply, or a stream's first words, including retries |
| `LLM_STREAM_MAX_SECONDS` | `90` | Limit for a whole streamed reply |
| `REDIS_URL` | local Docker Redis | Cache, sessions, locks |
| `DATABASE_URL` | local Docker Postgres | Permanent storage |
| `HOT_TTL_SECONDS` | `86400` | How long an unused chat stays in the cache |
| `CHAT_RETENTION_DAYS` | `30` | Chats unused for this long are deleted |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | empty | Google login (off when empty) |
| `BASE_URL` | `http://localhost:8000` | Public address of the app |
| `COOKIE_SECURE` | `false` | Set to `true` when deployed over HTTPS |
| `SESSION_IDLE_SECONDS` | `604800` | Log out after this long without activity |
| `SESSION_MAX_SECONDS` | `2592000` | Longest a login can last |
| `OAUTH_STATE_SECRET` | random at startup | Set a fixed value when running several servers |

## Design decisions

- **The server owns the history.** Clients send only the new message and the `conversation_id`, so they can't inject fake earlier messages.
- **The token budget is separate from the model's context window.** Every call resends the history, so the budget limits cost and latency, not just size. When the budget is exceeded, the history is trimmed to half the budget, so the summary call is needed only every few messages.
- **The summary is for the model, and the full chat is for the user.** Summarizing shortens what Gemini receives, but never deletes messages from Postgres.
- **Sessions instead of JWTs.** Logging out deletes the session on the server, so the old cookie stops working immediately.
- **A stranger's chat gives 404, not 403**, so nobody can find out which conversation ids exist.
- **Errors happen before streaming starts.** Lookups, locks and the wait for Gemini's first words run as FastAPI dependencies, so a 404, 409 or 503 is a real status code, not an error inside a 200 stream.
- **Only temporary failures are retried.** A wrong key or a bad request fails the same way every time. A stream is never retried after its first words, because the text would repeat.

## Roadmap

- [x] Auth, validation, `POST /chat`
- [x] SSE streaming
- [x] Conversation memory with rolling summaries, Redis and Postgres
- [x] Per-user API keys and conversation ownership
- [x] Permanent message storage, with endpoints to list, open and delete chats
- [x] Google login, sessions and web UI
- [x] Retries with backoff on 429/5xx, clean 503/504 errors
- [ ] Structured logging of latency, tokens and cost
- [ ] pytest suite and GitHub Actions CI
- [ ] Docker image and deployment (Render + Upstash + Neon)
