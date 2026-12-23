# LLM Gateway

[![Tests](https://github.com/Kavayk29/LLM-Gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/Kavayk29/LLM-Gateway/actions/workflows/tests.yml)

**Live demo:** https://llm-gateway-vwms.onrender.com (free plan: after 15 minutes without visitors it sleeps, and the first visit takes about a minute to wake it).

A production-style FastAPI service that sits between client apps and an LLM (Google Gemini). Clients send chat messages. The gateway handles authentication, validation, conversation memory and streaming, and returns the model's reply along with token usage.

## Features

- **Web UI with Google login**: streaming replies, the list of past chats, and delete.
- **Two ways to authenticate.** Browsers use a session cookie (`HttpOnly`, `SameSite=Lax`, `Secure` when deployed). Other clients send an API key in `x-api-key`. Only hashes of sessions and keys are stored.
- **Conversation ownership.** Each chat belongs to the user who started it. Anyone else gets a 404, as if it did not exist.
- **Strict input validation.** Messages have length limits, and unknown fields are rejected with a 422 instead of being silently ignored.
- **Server-side message queue.** Users can send several messages without waiting. Each one is saved in PostgreSQL first, and separate worker processes answer them in order. Closing the page loses nothing.
- **Live on every device.** Words travel from the worker through a Redis Stream to every open page of the chat. A page that is refreshed or opened halfway still gets the whole answer.
- **Survives crashes.** Workers hold a message with a lease. If one dies, another takes over, and a late answer from the first one is rejected.
- **Simple endpoints too.** `POST /chat` returns the full reply as JSON with token counts, and `POST /chat/stream` streams it. Both use the same queue.
- **Conversation memory.** The server creates a `conversation_id`, and clients send it back to continue a chat. Both endpoints share the same memory.
- **Rolling summary.** When a chat exceeds its token budget, the oldest messages are folded into a summary by the LLM, so older context is kept as a gist. If summarizing fails, the chat continues without it.
- **Permanent storage with a cache.** PostgreSQL keeps every message. Redis caches active chats, so losing Redis loses no chats. Chats unused for 30 days are deleted.
- **Retries and time limits.** Temporary Gemini failures are retried with exponential backoff and jitter, within a total time limit. If Gemini still fails, the message is marked as failed, and the user can retry or remove it.
- **One answer at a time per chat**, guaranteed by a unique index in PostgreSQL. Different chats are answered in parallel.
- **Safe repeats.** A request sent twice because of a bad network is saved once (`client_message_id`).
- **Structured logs.** One JSON line per request and per answer, with queue wait, time to first word, total time, tokens and cost. A request id ties the API's and the worker's lines together. No message text is logged.
- **Cost per answer** saved in PostgreSQL, including the model's thinking tokens.
- **Configuration from environment variables** with fail-fast validation at startup (pydantic-settings).

## Architecture

![Production: one Render container with the API and the worker, Neon Postgres, Upstash Redis, Gemini, and GitHub Actions gating each deploy](docs/production.svg)

The API and the worker share only Postgres and Redis. On Render they run in one container (`RUN_WORKER_IN_API=true`); locally they are two programs. Browsers send a session cookie, and other clients send an API key.

## How a message flows

1. The page sends the question to `POST /messages`. The API checks the login (401), the body (422), the chat's owner (404) and the user's queue limit (429).
2. The API saves it in Postgres as `waiting` and answers 202 within milliseconds.
3. A worker claims it: `processing`. Later questions in the same chat wait.
4. The worker loads the summary and recent messages from Redis. If that copy is missing or outdated, it uses Postgres.
5. The worker asks Gemini.
6. The worker puts each piece of the reply into a Redis Stream.
7. The API reads the pieces from Redis.
8. The API sends them to every open page of the chat.
9. When the reply is complete, the worker saves it and marks the question `done`, in one transaction.
10. The worker updates the recent chat in Redis. The chat's next `waiting` question starts at step 3.

| Problem | What happens |
|---|---|
| The page is refreshed or closed | The worker continues. The page gets the whole chat and the live words when it returns |
| A worker dies | Its lease ends after `LEASE_SECONDS`, and another worker answers the message |
| The reply breaks off halfway | The half reply is thrown away, and the message is tried again, up to `MESSAGE_MAX_ATTEMPTS` times |
| Gemini stays unavailable | The message becomes `failed`. The chat pauses until the user retries or removes it |
| Redis is down | Answers are still written and saved, but without live words. Web logins need Redis, so the web page is unavailable |

## Tech stack

| Layer | Tool |
|---|---|
| API | FastAPI, Uvicorn, native SSE (`fastapi.sse`) |
| LLM | Google Gemini via `google-genai` (async client) |
| Permanent storage | PostgreSQL 17 (`asyncpg`) |
| Message queue | PostgreSQL (`FOR UPDATE SKIP LOCKED`, `LISTEN`/`NOTIFY`) |
| Cache, live words, sessions | Redis 7 (`redis.asyncio`, Streams) |
| Google login | Authlib (OAuth 2.0 / OpenID Connect with PKCE) |
| Web UI | Plain HTML, CSS and JavaScript, served by FastAPI |
| Config | pydantic-settings |
| Tests | pytest, against real Postgres and Redis |
| Local infrastructure | Docker Compose |

## Project structure

```
app/
├── worker.py         # separate process: takes messages from the queue and answers them
├── main.py           # the API: app, lifespan (connects databases on startup), /health
├── config.py         # all settings, read from env variables / .env
├── logging_setup.py  # JSON or text log lines, with the request id on each
├── request_log.py    # request id and one log line per HTTP request
├── auth.py           # session cookie or API key to user
├── create_user.py    # command: add a user and print their API key
├── models.py         # request and response shapes
├── routers/
│   ├── chat.py           # POST /messages, /chat and /chat/stream; retry and remove
│   ├── conversations.py  # list, open, watch and delete saved chats
│   └── auth.py           # Google login, logout
├── chat_service.py   # accept a question; prepare the history for the LLM
├── message_queue.py  # the queue in Postgres: enqueue, claim, lease, complete, fail
├── live.py           # live words through Redis Streams
├── history.py        # pure logic: messages, token estimates, what to summarize
├── llm.py            # Gemini calls: streamed reply, summary
├── static/           # web UI
└── storage.py        # connections, tables, users, chats, sessions and the cache
tests/                # queue, worker, API and logging tests
docker-compose.yml    # local Redis and Postgres
Dockerfile            # one image for the API and the worker
render.yaml           # Render Blueprint for the free demo
.github/workflows/    # CI: the tests on every push
```

Only the worker calls Gemini. Switching the LLM provider changes only `llm.py`.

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
uvicorn app.main:app --reload --timeout-graceful-shutdown 3

# 6. In a second terminal (with the venv active), start the worker
python -m app.worker
```

Without a worker, messages are saved but stay `waiting`. You can start several workers. The graceful shutdown limit is needed because open chat pages keep a connection that never ends by itself.

A database from an older version is upgraded automatically at the next start.

### Run the tests

```bash
pip install -r requirements-dev.txt
pytest
```

They need the containers from step 3, use their own database (`gateway_test`), and never call Gemini.

GitHub Actions runs the same tests on every push and pull request (`.github/workflows/tests.yml`), with its own Postgres and Redis. No secrets are needed. Render deploys a new commit on `main` only after these tests pass on it (`autoDeployTrigger: checksPass` in `render.yaml`).

Open http://localhost:8000 for the web UI (log in with the API key from step 4), or http://localhost:8000/docs for the API docs.

### Run it in Docker

```bash
docker build -t llm-gateway .
docker run -p 8000:8000 --env-file .env -e RUN_WORKER_IN_API=true \
  -e DATABASE_URL=postgresql://gateway:gateway_local@host.docker.internal:5432/gateway \
  -e REDIS_URL=redis://host.docker.internal:6379/0 llm-gateway
```

The same image runs the worker with `docker run ... llm-gateway python -m app.worker`.

## Deploy (free demo)

The demo runs on free plans that sleep when nobody uses them: **Render** (the app), **Neon** (Postgres) and **Upstash** (Redis).
`RUN_WORKER_IN_API=true` runs the worker inside the API process, so one free Render service is enough.
In production, leave it off and run workers as their own service, so they scale separately.

1. **Neon:** create a project and copy the **direct** connection string (the host without `-pooler`, because the worker uses `LISTEN`). Keep `?sslmode=require` and remove `&channel_binding=require`.
2. **Upstash:** create a Redis database and copy its `rediss://` address.
3. **Render:** New > Blueprint, pick this repo. `render.yaml` sets everything else. Fill in the secrets it asks for: `GEMINI_API_KEY`, `DATABASE_URL`, `REDIS_URL`, `BASE_URL` (the service's `https://...onrender.com` address) and the Google login values.
4. **Google Cloud Console:** add `https://<your-service>.onrender.com/auth/callback` to the OAuth client's authorized redirect URIs.
5. Create an API user for Postman from your PC, pointing at Neon: `DATABASE_URL=<neon url> python -m app.create_user NAME`.

The free service sleeps after 15 minutes without visitors and takes about a minute to wake, so open the link a minute before a demo.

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

If a reply breaks off and starts again, the stream sends `event: reset`: forget the words received so far.

**Send without waiting** (what the web page does):

| Endpoint | Purpose |
|---|---|
| `POST /messages` | Same body, plus an optional `client_message_id`. Returns 202 with `conversation_id` and `message_id` |
| `GET /conversations/{id}/events` | Server-Sent Events: first a `snapshot` of the chat, then `queued`, `started`, `piece`, `reset`, `done`, `failed`, `removed`, `deleted` |
| `POST /messages/{id}/retry` | Try a failed message again |
| `DELETE /messages/{id}` | Remove a waiting or failed message. The last message takes the chat with it |

**Manage saved chats** (same authentication):

| Endpoint | Purpose |
|---|---|
| `GET /conversations` | The user's chats, most recent first |
| `GET /conversations/{id}` | Every message of one chat, with its status |
| `DELETE /conversations/{id}` | Delete one chat permanently |

### Status codes

| Code | When |
|---|---|
| 200 | Reply returned (JSON or stream) |
| 202 | Message saved in the queue |
| 401 | Not logged in, expired session, or wrong `x-api-key` |
| 404 | `conversation_id` not found, expired, or owned by another user |
| 409 | `/chat` and `/chat/stream` only: an earlier message failed and pauses this conversation |
| 422 | Empty or too-long message, or unknown field |
| 429 | Too many unanswered messages |
| 503 | `/chat` only: Gemini failed, even after the retries |
| 504 | `/chat` only: no answer within `CHAT_WAIT_SECONDS`. The message stays in the queue |

If `/chat/stream` cannot get an answer, the last event is `event: error` with a message. After a failure in `/chat` or `/chat/stream`, the failed question is removed, so the client can send it again.

## Configuration

All settings come from environment variables or `.env`. See `.env.example`.

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | (required) | Google AI Studio key |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Model used for replies and summaries |
| `GEMINI_INPUT_PRICE_PER_MILLION` | `0.30` | Paid-tier USD price per 1M input tokens, for cost logs |
| `GEMINI_OUTPUT_PRICE_PER_MILLION` | `2.50` | Same for output, which includes thinking tokens |
| `LOG_FORMAT` | `text` | `text` for your terminal, `json` when deployed |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `MAX_INPUT_CHARS` | `4000` | Longest message accepted |
| `HISTORY_MAX_TOKENS` | `8000` | Token budget for summary + messages per call |
| `SUMMARY_MAX_TOKENS` | `500` | Cap on the rolling summary |
| `LLM_TIMEOUT_SECONDS` | `60` | Limit for one attempt, or for the next piece of a stream |
| `LLM_MAX_RETRIES` | `3` | Extra attempts after a temporary failure |
| `LLM_TOTAL_TIMEOUT_SECONDS` | `120` | Limit for the first words of a reply, including retries |
| `LLM_STREAM_MAX_SECONDS` | `300` | Limit for a whole reply |
| `RUN_WORKER_IN_API` | `false` | `true` runs the worker inside the API process (one free server) |
| `WORKER_CONCURRENCY` | `10` | Chats one worker answers at the same time |
| `WORKER_SHUTDOWN_SECONDS` | `20` | Time a stopping worker gets to finish its answers |
| `LEASE_SECONDS` | `30` | A worker that is silent for this long is replaced |
| `MESSAGE_MAX_ATTEMPTS` | `3` | Tries for a reply that breaks off or whose worker died |
| `QUEUE_MAX_PER_USER` | `20` | Unanswered messages one user may have |
| `CHAT_WAIT_SECONDS` | `300` | How long `/chat` and `/chat/stream` wait |
| `LIVE_MAX_CONNECTIONS` | `1000` | Open chat pages per API process |
| `REDIS_URL` | local Docker Redis | Cache, live words, sessions |
| `DATABASE_URL` | local Docker Postgres | Permanent storage |
| `HOT_TTL_SECONDS` | `86400` | How long an unused chat stays in the cache |
| `CHAT_RETENTION_DAYS` | `30` | Chats unused for this long are deleted |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | empty | Google login (off when empty) |
| `BASE_URL` | `http://localhost:8000` | Public address of the app |
| `COOKIE_SECURE` | `false` | Set to `true` when deployed over HTTPS |
| `SESSION_IDLE_SECONDS` | `604800` | Log out after this long without activity |
| `SESSION_MAX_SECONDS` | `2592000` | Longest a login can last |
| `OAUTH_STATE_SECRET` | random at startup | Set a fixed value when running several servers |

## Logs

Both processes write one line per event to stdout. Docker, Render or a log service collects them from there.
Set `LOG_FORMAT=json` when deployed, so a log tool can filter and add up the fields.

Every response has an `X-Request-ID` header. A caller may send its own (8 to 64 letters, digits, `.`, `_` or `-`).
The id is saved with the message, so the worker's lines carry it too. Search for it to follow one message:

```json
{"logger": "app.request", "event": "request", "request_id": "demo-trace-001", "method": "POST", "path": "/messages", "status": 202, "duration_ms": 21, "user_id": 1}
{"logger": "app.worker", "event": "answer", "request_id": "demo-trace-001", "result": "done", "message_id": 1, "attempt": 1, "user_id": 1, "model": "gemini-3.5-flash-lite", "queue_wait_ms": 8, "first_word_ms": 1779, "total_ms": 1935, "input_tokens": 23, "output_tokens": 47, "thinking_tokens": 0, "cost_usd": 0.0001244}
```

| Field | Meaning |
|---|---|
| `result` | `done`, `retry` (broke off, tried again), `failed` or `dropped` (chat deleted, or another worker took over) |
| `queue_wait_ms` | From sending to the start of this attempt. It includes waiting behind the chat's earlier messages, earlier tries and the time before a Retry, so compare it across many chats before adding workers |
| `first_word_ms` | From the worker taking it to Gemini's first words: what the user feels most |
| `total_ms` | The whole attempt |
| `cost_usd` | This attempt's cost, including a summary made for it (`summary_cost_usd`) and the words a broken reply sent. At the paid-tier prices in the config; on the free tier the real cost is $0 |

Summary calls write a `summary` line with their own tokens and cost. Log lines never contain message text, API keys, cookies or emails.
Costs are also saved in Postgres, so they outlive the logs. An answer's row holds what produced it, and a question's row holds what its broken or failed tries cost. So the sum is everything spent:

```sql
SELECT sum(cost_usd) FROM messages WHERE created_at > now() - interval '1 day';
```

## Design decisions

- **The server owns the history.** Clients send only the new message and the `conversation_id`, so they can't inject fake earlier messages.
- **The token budget is separate from the model's context window.** Every call resends the history, so the budget limits cost and latency, not just size. When the budget is exceeded, the history is trimmed to half the budget, so the summary call is needed only every few messages.
- **The summary is for the model, and the full chat is for the user.** Summarizing shortens what Gemini receives, but never deletes messages from Postgres.
- **Sessions instead of JWTs.** Logging out deletes the session on the server, so the old cookie stops working immediately.
- **A stranger's chat gives 404, not 403**, so nobody can find out which conversation ids exist.
- **The queue is in Postgres, not in a separate service.** The message has to be saved there anyway, so saving and queueing are one step. With two systems, a crash in between could save a message that is never answered.
- **A question and its answer enter the history together.** The half-written answer lives only in the live stream, so the model never sees broken history.
- **Leases and claim tokens instead of a lock with a timeout.** A long answer keeps renewing its lease, a dead worker is replaced quickly, and a worker that lost its lease cannot save.
- **The first live event is a snapshot of the whole chat.** Refresh, reconnect and a second device all use this one path.
- **Postgres holds the truth, and Redis only makes it fast.** Every cached chat has a version number that must match Postgres.
- **Logs go to stdout, not to files.** Deployed disks are wiped on restart, and several processes would write separate files. The platform collects stdout from every process in one place.
- **Ids in logs, never content.** Logs are kept longer and read by more people than the database, so they hold only ids, times, counts and costs.

## Roadmap

- [x] Auth, validation, `POST /chat`
- [x] SSE streaming
- [x] Conversation memory with rolling summaries, Redis and Postgres
- [x] Per-user API keys and conversation ownership
- [x] Permanent message storage, with endpoints to list, open and delete chats
- [x] Google login, sessions and web UI
- [x] Retries with backoff on 429/5xx, clean 503/504 errors
- [x] Server-side message queue with workers and live updates
- [x] Structured logging of latency, tokens and cost
- [x] pytest suite
- [x] GitHub Actions CI
- [x] Docker image
- [x] Deployment (Render + Upstash + Neon)
