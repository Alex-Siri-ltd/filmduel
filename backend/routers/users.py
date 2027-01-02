"""User profile, settings, consent, and sync routes."""

from __future__ import annotations

import base64
import binascii
import logging
import uuid
from datetime import datetime, timezone

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db import get_db
from backend.rate_limit import limiter
from backend.db_models import FeedbackReport, User, UserMovie
from backend.routers.auth import (
    CURRENT_PRIVACY_POLICY_VERSION,
    delete_session_cookie,
    get_current_user,
    has_current_consent,
    require_consent,
)
from backend.schemas import (
    ConsentAccept,
    FeedbackOwnResponse,
    UserResponse,
    UserSettingsUpdate,
)
from backend.services.data_export import FEEDBACK_SCREENSHOT_PATH, export_user_data
from backend.services.feedback import FEEDBACK_CAP_WINDOW, safe_decrypt_screenshot
from backend.services.pool_import import (
    effective_status,
    force_pool_sync,
    run_pool_import,
    should_start_on_consent,
    start_import,
)
from backend.services.tmdb import backfill_posters_background
from backend.services.trakt import TraktClient
from backend.services.simkl import SimklClient

logger = logging.getLogger(__name__)

router = APIRouter(tags=["users"])


def _build_user_response(user: User) -> UserResponse:
    return UserResponse(
        id=str(user.id),
        trakt_username=user.trakt_username,
        simkl_username=user.simkl_username,
        created_at=user.created_at,
        sync_ratings_to_trakt=user.sync_ratings_to_trakt,
        sync_ratings_to_simkl=user.sync_ratings_to_simkl,
        use_ai_features=user.use_ai_features,
        privacy_policy_accepted=has_current_consent(user),
        privacy_policy_version=user.privacy_policy_version,
        pool_import_status=effective_status(
            user.pool_import_status,
            user.pool_import_started_at,
            datetime.now(timezone.utc),
        ),
    )


@router.get("/api/me", response_model=UserResponse)
@limiter.limit("60/minute")
async def me(request: Request, user: User = Depends(get_current_user)):
    """Return the current authenticated user's profile."""
    return _build_user_response(user)


@router.patch("/api/me/settings", response_model=UserResponse)
@limiter.limit("30/minute")
async def update_settings(
    body: UserSettingsUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update user preferences."""
    if body.sync_ratings_to_trakt is not None:
        current_user.sync_ratings_to_trakt = body.sync_ratings_to_trakt
    if body.sync_ratings_to_simkl is not None:
        current_user.sync_ratings_to_simkl = body.sync_ratings_to_simkl
    if body.use_ai_features is not None:
        current_user.use_ai_features = body.use_ai_features
    await db.commit()
    return _build_user_response(current_user)


@router.post("/api/me/consent", response_model=UserResponse)
@limiter.limit("10/minute")
async def accept_consent(
    body: ConsentAccept,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Record that the user has accepted the privacy policy (GDPR consent).

    The first acceptance also starts the initial provider import in the
    background; its progress is reported as pool_import_status. Re-accepting
    after a withdrawal starts no import if one began within SYNC_COOLDOWN, so a
    withdraw/accept loop cannot outpace retry_pool_import (#969).
    """
    if body.version != CURRENT_PRIVACY_POLICY_VERSION:
        raise HTTPException(
            status_code=400,
            detail=f"Unrecognized policy version. Expected '{CURRENT_PRIVACY_POLICY_VERSION}'.",
        )
    # Lock and re-read the user row so concurrent consent, retry, and sync
    # requests cannot decide from the stale snapshot loaded by get_current_user.
    await db.refresh(current_user, with_for_update=True)
    now = datetime.now(timezone.utc)
    should_start = should_start_on_consent(
        current_user.privacy_policy_accepted,
        current_user.pool_import_started_at,
        now,
    )
    current_user.privacy_policy_accepted = True
    current_user.privacy_policy_accepted_at = now
    current_user.privacy_policy_version = CURRENT_PRIVACY_POLICY_VERSION
    if should_start:
        start_import(current_user, now)
    await db.commit()

    if should_start:
        # Initial library import is deferred from the OAuth callback to here so no
        # provider data is ingested before consent is recorded (#571).
        background_tasks.add_task(
            run_pool_import, current_user.id, current_user.pool_import_started_at
        )
        background_tasks.add_task(backfill_posters_background)

    return _build_user_response(current_user)


@router.delete("/api/me/consent", response_model=UserResponse)
@limiter.limit("10/minute")
async def withdraw_consent(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Withdraw privacy policy consent (GDPR Art. 7(3)).

    Leaves the user exactly as one who never consented: require_consent rejects
    them and the next sign-in skips the provider re-sync until they accept again.
    Export and account deletion stay available because they use get_current_user.
    """
    current_user.privacy_policy_accepted = False
    current_user.privacy_policy_accepted_at = None
    current_user.privacy_policy_version = None
    await db.commit()
    return _build_user_response(current_user)


@router.post("/api/me/pool-import", response_model=UserResponse)
@limiter.limit("3/hour")
async def retry_pool_import(
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_consent),
    db: AsyncSession = Depends(get_db),
):
    """Manually retry the background provider import (#653).

    A no-op while an import is still running.
    """
    await db.refresh(current_user, with_for_update=True)
    now = datetime.now(timezone.utc)
    if (
        effective_status(
            current_user.pool_import_status,
            current_user.pool_import_started_at,
            now,
        )
        == "importing"
    ):
        return _build_user_response(current_user)

    start_import(current_user, now)
    await db.commit()
    background_tasks.add_task(
        run_pool_import, current_user.id, current_user.pool_import_started_at
    )
    background_tasks.add_task(backfill_posters_background)
    return _build_user_response(current_user)


@router.delete("/api/me", status_code=204)
@limiter.limit("3/hour")
async def delete_account(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete the authenticated user's account (GDPR Art. 17).

    Best-effort revokes the Trakt access token at the upstream, then
    cascade-deletes the User row (and all dependent rows via ON DELETE CASCADE).
    """
    settings = get_settings()
    if current_user.trakt_access_token:
        trakt_client = TraktClient(client_id=settings.TRAKT_CLIENT_ID)
        await trakt_client.revoke_token(
            current_user.trakt_access_token,
            client_secret=settings.TRAKT_CLIENT_SECRET,
        )
    if current_user.simkl_access_token:
        simkl_client = SimklClient(client_id=settings.SIMKL_CLIENT_ID)
        await simkl_client.revoke_token(
            current_user.simkl_access_token,
            client_secret=settings.SIMKL_CLIENT_SECRET,
        )

    await db.execute(delete(User).where(User.id == current_user.id))
    await db.commit()

    response = Response(status_code=204)
    delete_session_cookie(response, settings)
    return response


@router.get("/api/me/export")
# per-user via _rate_limit_key; matches the rankings CSV export cap
@limiter.limit("10/hour")
async def export_my_data(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download every personal-data record held for the user as JSON (GDPR Art. 15 / 20).

    Uses get_current_user, not require_consent: the right of access does not
    depend on consent, and a user who withdrew it still needs their data out.
    """
    payload = await export_user_data(db, current_user)
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": "attachment; filename=filmduel_data_export.json"},
    )


# The owner feedback routes use get_current_user, not require_consent, for the
# same reason as export_my_data: access and erasure do not depend on consent.


@router.get("/api/me/feedback", response_model=list[FeedbackOwnResponse])
@limiter.limit("30/minute")
async def list_my_feedback(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List the user's own report metadata, newest first.

    Like the admin list, screenshot ciphertext is never selected (#691); the
    user fetches screenshots one at a time from view_my_screenshot.
    """
    result = await db.execute(
        select(
            FeedbackReport.id,
            FeedbackReport.title,
            FeedbackReport.description,
            FeedbackReport.created_at,
            FeedbackReport.purge_after,
            FeedbackReport.screenshot_data_enc.isnot(None).label("has_screenshot"),
        )
        .where(FeedbackReport.user_id == current_user.id)
        .order_by(FeedbackReport.created_at.desc(), FeedbackReport.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [
        FeedbackOwnResponse(
            id=str(r.id),
            title=r.title,
            description=r.description,
            has_screenshot=bool(r.has_screenshot),
            created_at=r.created_at,
            purge_after=r.purge_after,
        )
        for r in result.all()
    ]


# Stored bytes are only magic-byte checked, so the response is sandboxed in case it is ever
# parsed as a document.
_SCREENSHOT_HEADERS = {
    "Content-Security-Policy": "sandbox",
    "Content-Disposition": 'inline; filename="screenshot"',
}


def _decode_data_url(data_url: str) -> tuple[str, bytes] | None:
    header, _, payload = data_url.partition(",")
    if not (header.startswith("data:") and header.endswith(";base64")):
        return None
    try:
        return header[len("data:") : -len(";base64")], base64.b64decode(
            payload, validate=True
        )
    except (binascii.Error, ValueError):
        return None


@router.get(FEEDBACK_SCREENSHOT_PATH)
@limiter.limit("10/minute")
async def view_my_screenshot(
    request: Request,
    report_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return one of the user's own screenshots as the raw image.

    Another user's report is reported as not found, never as forbidden, so the
    response does not reveal whether it exists.
    """
    result = await db.execute(
        select(FeedbackReport.screenshot_data_enc).where(
            FeedbackReport.id == report_id,
            FeedbackReport.user_id == current_user.id,
        )
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Report not found")
    plain = safe_decrypt_screenshot(str(report_id), row.screenshot_data_enc)
    if plain is None:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    decoded = _decode_data_url(plain)
    if decoded is None:
        logger.error("screenshot_decode_failed report_id=%s", report_id)
        raise HTTPException(status_code=404, detail="Screenshot not found")
    mime, raw = decoded
    return Response(content=raw, media_type=mime, headers=_SCREENSHOT_HEADERS)


@router.delete("/api/me/feedback/{report_id}", status_code=204)
@limiter.limit("30/hour")
async def delete_my_feedback(
    request: Request,
    report_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete one of the user's own reports, screenshot included.

    A report still inside the submission cap's window is refused: deleting it
    would free a slot and let the user exceed MAX_FEEDBACK_PER_DAY.
    """
    created_at = await db.scalar(
        select(FeedbackReport.created_at).where(
            FeedbackReport.id == report_id,
            FeedbackReport.user_id == current_user.id,
        )
    )
    if created_at is None:
        raise HTTPException(status_code=404, detail="Report not found")
    if created_at >= datetime.now(timezone.utc) - FEEDBACK_CAP_WINDOW:
        raise HTTPException(
            status_code=409,
            detail="A report can be deleted 24 hours after it was submitted.",
        )
    await db.execute(
        delete(FeedbackReport).where(
            FeedbackReport.id == report_id,
            FeedbackReport.user_id == current_user.id,
        )
    )
    logger.info(
        "feedback_deleted_by_owner report_id=%s user_id=%s",
        report_id,
        current_user.id,
    )
    return Response(status_code=204)


@router.post("/api/sync")
@limiter.limit("3/hour")
async def sync_providers(
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_consent),
    db: AsyncSession = Depends(get_db),
):
    """Trigger a manual re-sync, bypassing the 1-hour cooldown.

    Rate limited to 3 calls per hour per user. Returns 409 while a background
    library import is in progress.
    """
    # Lock and re-read to serialize the status check against concurrent import
    # starts; populate_movie_pool commits before calling providers so the row
    # lock is not held across provider HTTP requests.
    await db.refresh(current_user, with_for_update=True)
    if (
        effective_status(
            current_user.pool_import_status,
            current_user.pool_import_started_at,
            datetime.now(timezone.utc),
        )
        == "importing"
    ):
        raise HTTPException(
            status_code=409,
            detail="Library import already in progress",
        )

    # Count movies before sync so we can report new additions
    before_count = await db.scalar(
        select(func.count())
        .select_from(UserMovie)
        .where(UserMovie.user_id == current_user.id)
    ) or 0

    current_user, _ = await force_pool_sync(current_user, db)
    await db.commit()

    # Count movies after sync
    after_count = await db.scalar(
        select(func.count())
        .select_from(UserMovie)
        .where(UserMovie.user_id == current_user.id)
    ) or 0
    new_movies = max(0, after_count - before_count)

    # Backfill posters in background
    background_tasks.add_task(backfill_posters_background)

    logger.info(
        "Manual sync user_id=%s: %d new movies (total: %d)",
        current_user.id,
        new_movies,
        after_count,
    )

    return {
        "new_movies": new_movies,
        "total_movies": after_count,
    }
