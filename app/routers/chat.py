from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from app.auth import verify_api_key
from app.llm import generate_reply, stream_reply
from app.models import ChatRequest, ChatResponse

router = APIRouter(
    prefix="/chat",
    tags=["chat"],
    dependencies=[Depends(verify_api_key)],
)

@router.post("", response_model=ChatResponse)
async def chat(chat_request: ChatRequest) -> ChatResponse:
    """Send one message to the LLM and return the reply plus token usage."""
    return await generate_reply(chat_request.message)

@router.post("/stream", response_class=EventSourceResponse)
async def chat_stream(chat_request_: ChatRequest, request: Request):
    """Send one message to the LLM and stream the reply piece by piece."""
    async for chunk in stream_reply(chat_request_.message):
        if await request.is_disconnected():
            break
        yield chunk
    yield  ServerSentEvent(raw_data="[DONE]")