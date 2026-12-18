"""Public facts the privacy policy and consent modal disclose (FD-054, #984)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from backend.config import get_settings
from backend.rate_limit import limiter

router = APIRouter(tags=["privacy"])


@router.get("/api/privacy/ai-gateway")
@limiter.limit("60/minute")
async def get_ai_gateway(request: Request) -> dict[str, str | None]:
    """The AI processor LLM requests go to; public because /privacy is."""
    settings = get_settings()
    return {"vendor": settings.llm_gateway_vendor, "host": settings.llm_gateway_host}
