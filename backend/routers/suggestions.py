"""Suggestions routes — AI-curated film recommendations."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from backend.db import get_db
from backend.db_models import Suggestion, User
from backend.rate_limit import limiter
from backend.routers.auth import get_current_user, require_ai_consent, require_consent
from backend.schemas import (
    MediaType,
    MovieSchema,
    SuggestionSchema,
    SuggestionsResponse,
)
from backend.services.quota import enforce_daily_quota
from backend.services.suggest import (
    REGENERATION_DAILY_QUOTA,
    SuggestionError,
    has_enough_ranked,
)
from backend.services.suggestion_batches import (
    GenerationInProgressError,
    SuggestionOutcome,
    mark_suggestion_seen,
    read_suggestions,
    refresh_if_stale,
    regenerate,
)
from backend.services.sync import sync_watchlist_add_background
from backend.utils.provenance import is_spa_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/suggestions", tags=["suggestions"])


async def _get_user_suggestion(
    db: AsyncSession, suggestion_id: str, user_id: uuid.UUID
) -> Suggestion:
    try:
        sid = uuid.UUID(suggestion_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid suggestion ID")
    stmt = (
        select(Suggestion)
        .options(joinedload(Suggestion.movie))
        .where(
            Suggestion.id == sid,
            Suggestion.user_id == user_id,
        )
    )
    result = await db.execute(stmt)
    suggestion = result.unique().scalar_one_or_none()
    if suggestion is None:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    return suggestion


def _build_suggestion_schema(s: Suggestion) -> SuggestionSchema:
    return SuggestionSchema(
        id=str(s.id),
        movie=MovieSchema.from_model(s.movie),
        reason=s.reason,
        generated_at=s.generated_at,
        dismissed_at=s.dismissed_at,
        added_to_watchlist_at=s.added_to_watchlist_at,
    )


def _to_response(outcome: SuggestionOutcome) -> SuggestionsResponse:
    return SuggestionsResponse(
        suggestions=[_build_suggestion_schema(s) for s in outcome.suggestions],
        status=outcome.status,
    )


@router.get("", response_model=SuggestionsResponse)
@limiter.limit("10/minute")
async def get_suggestions(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    media_type: MediaType = Query(default="movie"),
):
    """Return current suggestions. Generate only if none exist or the newest batch
    (dismissed included) is >24h old, no recent LLM attempt came back empty, and
    the request came from the SPA."""
    uid = current_user.id

    require_ai_consent(current_user)

    # Check if user has enough ranked films
    if not await has_enough_ranked(uid, db, media_type=media_type):
        return SuggestionsResponse(suggestions=[], status="not_enough_films")

    # SameSite=Lax lets a cross-site link carry the session cookie on GET,
    # and the CSRF middleware exempts GET, so only the SPA may trigger an
    # LLM call and new rows (AUTH-003, #973).
    if not is_spa_request(request):
        return _to_response(await read_suggestions(db, uid, media_type))

    try:
        return _to_response(await refresh_if_stale(db, uid, media_type))
    except GenerationInProgressError:
        raise HTTPException(
            status_code=429,
            detail="Suggestions are already being generated. Please try again in a moment.",
        )
    except SuggestionError:
        logger.exception("Failed to generate suggestions for user %s", uid)
        raise HTTPException(
            status_code=500,
            detail="Failed to generate suggestions. Please try again later.",
        )


@router.post("/regenerate", response_model=SuggestionsResponse)
@limiter.limit("3/day")
async def regenerate_suggestions(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    media_type: MediaType = Query(default="movie"),
):
    """Force regeneration. Rate-limited: 3 per day."""
    uid = current_user.id

    require_ai_consent(current_user)

    if not await has_enough_ranked(uid, db, media_type=media_type):
        return SuggestionsResponse(suggestions=[], status="not_enough_films")

    # Non-blocking (AUD-01): the request goes on to an LLM call.
    await enforce_daily_quota(db, REGENERATION_DAILY_QUOTA, uid, nowait=True)

    try:
        return _to_response(await regenerate(db, uid, media_type))
    except SuggestionError:
        logger.exception("Failed to regenerate suggestions for user %s", uid)
        raise HTTPException(
            status_code=500,
            detail="Failed to generate suggestions. Please try again later.",
        )


@router.post("/{suggestion_id}/dismiss", response_model=SuggestionSchema)
@limiter.limit("60/minute")
async def dismiss_suggestion(
    request: Request,
    suggestion_id: str,
    current_user: User = Depends(require_consent),
    db: AsyncSession = Depends(get_db),
):
    """Mark suggestion as dismissed."""
    suggestion = await _get_user_suggestion(db, suggestion_id, current_user.id)

    suggestion.dismissed_at = datetime.now(timezone.utc)
    return _build_suggestion_schema(suggestion)


@router.post("/{suggestion_id}/watchlist", response_model=SuggestionSchema)
@limiter.limit("30/minute")
async def add_to_watchlist(
    request: Request,
    suggestion_id: str,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_consent),
    db: AsyncSession = Depends(get_db),
):
    """Mark suggestion as added to watchlist and sync to Trakt."""
    suggestion = await _get_user_suggestion(db, suggestion_id, current_user.id)

    suggestion.added_to_watchlist_at = datetime.now(timezone.utc)

    background_tasks.add_task(
        sync_watchlist_add_background,
        current_user.id,
        suggestion.movie.trakt_id,
        suggestion.movie.media_type,
    )

    return _build_suggestion_schema(suggestion)


@router.post("/{suggestion_id}/seen", response_model=SuggestionSchema)
@limiter.limit("60/minute")
async def mark_seen(
    request: Request,
    suggestion_id: str,
    current_user: User = Depends(require_consent),
    db: AsyncSession = Depends(get_db),
):
    """Mark the suggested film as seen and dismiss the suggestion."""
    suggestion = await _get_user_suggestion(db, suggestion_id, current_user.id)

    await mark_suggestion_seen(db, suggestion)
    return _build_suggestion_schema(suggestion)
