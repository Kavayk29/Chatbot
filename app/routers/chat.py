from fastapi import APIRouter, Depends, HTTPException, Request
from app.auth import verify_api_key
from app.llm import generate_reply
from app.models import ChatRequest, ChatResponse

router = APIRouter(
    prefix="/chat",
    tags=["chat"],
    dependencies=[Depends(verify_api_key)],
)

@router.post("/", response_model=ChatResponse)
async def chat(chat_request: ChatRequest) -> ChatResponse:
    """Send one message to the LLM and return the reply plus token usage."""
    if len(chat_request.message) > 4000:
        raise HTTPException(status_code=400, detail="Message too long (max 4000 characters).")
    return await generate_reply(chat_request.message)