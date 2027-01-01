"""Rules for a suggestion batch's life: when it is fresh, replaced or retired.

services/suggest.py picks the films; this module decides when to ask for them
and what to serve meanwhile.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from backend.db import try_acquire_xact_lock
from backend.db_models import Movie, Suggestion, UserMovie
from backend.rate_limit import empty_suggestions_recent
from backend.schemas import MediaType, SuggestionsStatus
from backend.services.suggest import REGENERATION_DAILY_QUOTA, generate_suggestions

logger = logging.getLogger(__name__)

STALE_HOURS = 24


class GenerationInProgressError(Exception):
    """Another request is generating this user's suggestions and there are none to serve yet."""


@dataclass(frozen=True)
class SuggestionOutcome:
    status: SuggestionsStatus
    suggestions: list[Suggestion]


def is_fresh(latest: datetime | None, now: datetime) -> bool:
    """True while the newest batch, generated at `latest`, is under STALE_HOURS old."""
    return latest is not None and latest > now - timedelta(hours=STALE_HOURS)


async def read_suggestions(
    db: AsyncSession, user_id: uuid.UUID, media_type: MediaType
) -> SuggestionOutcome:
    """What the user has now, however old. Never generates."""
    now = datetime.now(timezone.utc)
    if is_fresh(await _latest_generated_at(user_id, db, media_type), now):
        return await _fresh_batch_outcome(db, user_id, media_type)
    return SuggestionOutcome(
        "ready", await _get_active_suggestions(user_id, db, media_type)
    )


async def refresh_if_stale(
    db: AsyncSession, user_id: uuid.UUID, media_type: MediaType
) -> SuggestionOutcome:
    """Serve the newest batch while it is fresh; otherwise generate a new one.

    Raises GenerationInProgressError when another request is generating and the
    user has no active suggestions, and whatever generate_suggestions raises.
    """
    now = datetime.now(timezone.utc)
    latest = await _latest_generated_at(user_id, db, media_type)

    if not is_fresh(latest, now):
        # One generation per user at a time (AUD-08, #690).
        if not await try_acquire_xact_lock(db, REGENERATION_DAILY_QUOTA.name, user_id):
            active = await _get_active_suggestions(user_id, db, media_type)
            if not active:
                raise GenerationInProgressError
            return SuggestionOutcome("ready", active)
        # A concurrent request may have committed a batch before we got the lock.
        latest = await _latest_generated_at(user_id, db, media_type)

    if is_fresh(latest, now):
        return await _fresh_batch_outcome(db, user_id, media_type)

    if empty_suggestions_recent(user_id, media_type):
        return SuggestionOutcome("no_candidates", [])

    return _generated_outcome(await _create_suggestions(user_id, db, media_type))


async def regenerate(
    db: AsyncSession, user_id: uuid.UUID, media_type: MediaType
) -> SuggestionOutcome:
    """Replace the active suggestions, keeping them if generation yields nothing.

    The caller must already hold the REGENERATION_DAILY_QUOTA lock.
    """
    active = await _get_active_suggestions(user_id, db, media_type)
    created = await _create_suggestions(user_id, db, media_type, replacing=active)
    return _generated_outcome(created or active)


async def mark_suggestion_seen(db: AsyncSession, suggestion: Suggestion) -> None:
    """Record the suggested film as seen by its user and dismiss the suggestion."""
    um_stmt = select(UserMovie).where(
        UserMovie.user_id == suggestion.user_id,
        UserMovie.movie_id == suggestion.movie_id,
    )
    um = (await db.execute(um_stmt)).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if um:
        um.seen = True
        um.updated_at = now
    else:
        db.add(
            UserMovie(
                user_id=suggestion.user_id, movie_id=suggestion.movie_id, seen=True
            )
        )

    suggestion.dismissed_at = now


async def _fresh_batch_outcome(
    db: AsyncSession, user_id: uuid.UUID, media_type: MediaType
) -> SuggestionOutcome:
    """Call only after reading the batch's timestamp, so that batch is visible here too."""
    active = await _get_active_suggestions(user_id, db, media_type)
    return SuggestionOutcome("ready" if active else "all_dismissed", active)


def _generated_outcome(suggestions: list[Suggestion]) -> SuggestionOutcome:
    return SuggestionOutcome("ready" if suggestions else "no_candidates", suggestions)


async def _get_active_suggestions(
    user_id: uuid.UUID, db: AsyncSession, media_type: str = "movie"
) -> list[Suggestion]:
    """Get non-dismissed suggestions for a user, filtered by media_type."""
    stmt = (
        select(Suggestion)
        .options(joinedload(Suggestion.movie))
        .join(Suggestion.movie)
        .where(
            Suggestion.user_id == user_id,
            Suggestion.dismissed_at.is_(None),
            Movie.poster_url.isnot(None),
            Movie.media_type == media_type,
        )
        .order_by(Suggestion.generated_at.desc())
    )
    result = await db.execute(stmt)
    return list(result.unique().scalars().all())


async def _latest_generated_at(
    user_id: uuid.UUID, db: AsyncSession, media_type: str = "movie"
) -> datetime | None:
    """Newest batch timestamp for this user/media_type, dismissed rows included.

    Freshness must not depend on dismissal state, or dismissing cards would
    let GET force new LLM generations (AUD-08, #690).
    """
    stmt = (
        select(func.max(Suggestion.generated_at))
        .join(Suggestion.movie)
        .where(Suggestion.user_id == user_id, Movie.media_type == media_type)
    )
    return (await db.execute(stmt)).scalar()


async def _create_suggestions(
    user_id: uuid.UUID,
    db: AsyncSession,
    media_type: str = "movie",
    *,
    replacing: list[Suggestion] | None = None,
) -> list[Suggestion]:
    """Generate new suggestions via AI and persist them."""
    picks = await generate_suggestions(user_id, db, media_type=media_type)
    if not picks:
        return []

    now = datetime.now(timezone.utc)
    suggestions = []
    for pick in picks:
        try:
            movie_id = uuid.UUID(pick["movie_id"])
        except ValueError:
            logger.warning(
                "AI returned malformed movie_id: %s — skipping", pick.get("movie_id")
            )
            continue
        s = Suggestion(
            user_id=user_id,
            movie_id=movie_id,
            reason=pick["reason"],
            generated_at=now,
        )
        db.add(s)
        suggestions.append(s)

    # Only a usable replacement may retire the old rows.
    if suggestions:
        for old in replacing or []:
            old.dismissed_at = now

    await db.flush()

    # Reload with movie relationships
    return await _get_active_suggestions(user_id, db, media_type)
