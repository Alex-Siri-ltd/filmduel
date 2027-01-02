"""Provider pool-import lifecycle: staleness, cooldown, status updates, and background runner."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db import async_session_factory
from backend.db_models import User
from backend.schemas import PoolImportStatus
from backend.services.pool import SYNC_COOLDOWN, populate_movie_pool
from backend.services.token_refresh import (
    ensure_fresh_simkl_token,
    ensure_fresh_token,
    lock_user_for_token_refresh,
    trakt_token_needs_refresh,
)

logger = logging.getLogger(__name__)

# An import still "importing" after this long is reported as failed: its process
# died (e.g. a deploy restart). Must exceed the worst case of every provider
# fetch exhausting its retries (~13 minutes).
POOL_IMPORT_STALE_AFTER = timedelta(minutes=20)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def effective_status(
    status: PoolImportStatus | None, started_at: datetime | None, now: datetime
) -> PoolImportStatus | None:
    """Return the user-facing import status, marking stale or unstamped runs failed."""
    if status != "importing":
        return status
    if started_at is None:
        return "failed"
    if _as_utc(now) - _as_utc(started_at) > POOL_IMPORT_STALE_AFTER:
        return "failed"
    return "importing"


def started_recently(started_at: datetime | None, now: datetime) -> bool:
    """True when an import started strictly within SYNC_COOLDOWN."""
    if started_at is None:
        return False
    return _as_utc(now) - _as_utc(started_at) < SYNC_COOLDOWN


def should_start_on_consent(
    already_accepted: bool, started_at: datetime | None, now: datetime
) -> bool:
    """True when accepting consent should start a new background pool import."""
    return not already_accepted and not started_recently(started_at, now)


def start_import(user: User, now: datetime) -> None:
    """Stamp a user row as starting a new background pool import."""
    user.pool_import_status = "importing"
    user.pool_import_started_at = now


def record_outcome(
    user_id: uuid.UUID, started_at: datetime, status: PoolImportStatus
):
    """Build an UPDATE that records status only if started_at still matches this run."""
    # A retry restamps started_at, so a superseded run's outcome matches no row.
    return (
        update(User)
        .where(User.id == user_id, User.pool_import_started_at == started_at)
        .values(pool_import_status=status)
    )


async def force_pool_sync(user: User, db: AsyncSession) -> tuple[User, bool]:
    """Refresh provider tokens, then run a pool sync that bypasses the 1-hour cooldown.

    The bool is False when some provider fetch failed after retries.
    """
    if trakt_token_needs_refresh(user):
        # populate_movie_pool commits before its first provider fetch, which
        # persists the new tokens and releases this lock.
        user = await lock_user_for_token_refresh(user.id, db)
        user = await ensure_fresh_token(user, db)
    if user.simkl_access_token:
        user = await ensure_fresh_simkl_token(user, db)

    complete = await populate_movie_pool(user, db, force=True)
    return user, complete


async def run_pool_import(user_id: uuid.UUID, started_at: datetime) -> None:
    """Background provider import that records its outcome in pool_import_status."""
    try:
        async with async_session_factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                return
            user, complete = await force_pool_sync(user, session)
            await session.execute(
                record_outcome(
                    user_id, started_at, "complete" if complete else "failed"
                )
            )
            await session.commit()
            return
    except Exception:
        logger.exception("Pool import failed for user %s", user_id)

    try:
        async with async_session_factory() as session:
            await session.execute(record_outcome(user_id, started_at, "failed"))
            await session.commit()
    except Exception:
        logger.exception("Could not mark pool import failed for user %s", user_id)
