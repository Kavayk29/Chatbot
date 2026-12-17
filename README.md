# LLM Gateway

A production-style FastAPI service that sits between clients and an LLM (Google Gemini).

Planned features: API-key auth, input limits, `POST /chat`, SSE streaming, conversation history, timeouts and retries, latency/token logging, tests, CI and Docker.

## Run locally

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
copy .env.example .env          # then fill in your keys
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs
