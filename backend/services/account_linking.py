"""Decides which FilmDuel account a provider identity signs in to."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.db_models import User
from backend.services.clients import make_trakt_client

logger = logging.getLogger(__name__)


class ProviderProfileError(Exception):
    """A provider's profile payload lacks the fields that identify an account."""


@dataclass(frozen=True)
class ProviderIdentity:
    account_id: str  # immutable, the only safe lookup key
    username: str
    slug: str | None  # renamable and reusable by someone else


@dataclass(frozen=True)
class ProviderTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime


@dataclass(frozen=True)
class ProviderColumns:
    """User attributes that store one provider's identity and tokens."""

    account_id: str
    username: str
    # Renamable handle needed for API calls. Never a lookup key, except to adopt
    # a row created before the account_id column existed (#684).
    slug: str | None
    access_token: str
    refresh_token: str
    expires_at: str


TRAKT_COLUMNS = ProviderColumns(
    account_id="trakt_uuid",
    username="trakt_username",
    slug="trakt_user_id",
    access_token="trakt_access_token",
    refresh_token="trakt_refresh_token",
    expires_at="trakt_token_expires_at",
)

SIMKL_COLUMNS = ProviderColumns(
    account_id="simkl_user_id",
    username="simkl_username",
    slug=None,
    access_token="simkl_access_token",
    refresh_token="simkl_refresh_token",
    expires_at="simkl_token_expires_at",
)


def parse_trakt_profile(profile: dict) -> ProviderIdentity:
    try:
        user = profile["user"]
        return ProviderIdentity(
            account_id=str(user["ids"]["uuid"]),
            username=user["username"],
            slug=str(user["ids"]["slug"]),
        )
    except (KeyError, TypeError) as exc:
        _log_unexpected_profile("Trakt", profile)
        raise ProviderProfileError from exc


def parse_simkl_profile(profile: dict) -> ProviderIdentity:
    try:
        account_id = str(profile["user"]["ids"]["simkl"])
        username = profile["user"].get("name", account_id)
    except (KeyError, TypeError) as exc:
        _log_unexpected_profile("SIMKL", profile)
        raise ProviderProfileError from exc
    return ProviderIdentity(account_id=account_id, username=username, slug=None)


def _log_unexpected_profile(provider_name: str, profile: object) -> None:
    """Log the payload's shape only: its values are personal data."""
    logger.error(
        "Unexpected %s profile response (type=%s, keys=%s)",
        provider_name,
        type(profile).__name__,
        list(profile.keys()) if isinstance(profile, dict) else "N/A",
    )


async def sign_in_user(
    db: AsyncSession,
    provider: ProviderColumns,
    identity: ProviderIdentity,
    tokens: ProviderTokens,
    settings: Settings,
) -> User:
    """Return the flushed account `identity` belongs to, creating it if none does."""
    user = await _find_by_account_id(db, provider, identity)
    if provider.slug is not None:
        if user is None:
            user = await _adopt_legacy_row(db, provider, provider.slug, identity, settings)
        await _release_slug(db, provider.slug, identity, keep=user)
    user = _upsert(db, provider, user, identity, tokens)
    await db.flush()
    return user


async def _find_by_account_id(
    db: AsyncSession, provider: ProviderColumns, identity: ProviderIdentity
) -> User | None:
    column = getattr(User, provider.account_id)
    result = await db.execute(select(User).where(column == identity.account_id))
    return result.scalar_one_or_none()


async def _adopt_legacy_row(
    db: AsyncSession,
    provider: ProviderColumns,
    slug_column: str,
    identity: ProviderIdentity,
    settings: Settings,
) -> User | None:
    """One-time adoption of a row keyed only by slug (#684).

    A row already bound to an account id can never be claimed through its slug,
    and an unbound row is adopted only after its own stored token proves it
    belongs to this account (SEC-01): slugs are reusable.
    """
    result = await db.execute(
        select(User).where(
            getattr(User, slug_column) == identity.slug,
            getattr(User, provider.account_id).is_(None),
        )
    )
    candidate = result.scalar_one_or_none()
    if candidate is not None and await _legacy_row_belongs_to(
        candidate, identity.account_id, settings
    ):
        return candidate
    return None


async def _release_slug(
    db: AsyncSession, slug_column: str, identity: ProviderIdentity, keep: User | None
) -> None:
    """Clear this slug from every row but `keep`.

    A renamed account's row may still hold this slug, now someone else's.
    Releasing it keeps the unique constraint and stops that row syncing the new
    owner's history; it heals at its owner's next login.
    """
    others = [User.id != keep.id] if keep else []
    await db.execute(
        update(User)
        .where(getattr(User, slug_column) == identity.slug, *others)
        .values({slug_column: None})
    )


def _upsert(
    db: AsyncSession,
    provider: ProviderColumns,
    user: User | None,
    identity: ProviderIdentity,
    tokens: ProviderTokens,
) -> User:
    fields = {
        provider.account_id: identity.account_id,
        provider.username: identity.username,
        provider.access_token: tokens.access_token,
        provider.refresh_token: tokens.refresh_token,
        provider.expires_at: tokens.expires_at,
    }
    if provider.slug is not None:
        fields[provider.slug] = identity.slug

    if user:
        for name, value in fields.items():
            setattr(user, name, value)
    else:
        user = User(**fields)
        db.add(user)
    user.last_seen_at = datetime.now(timezone.utc)
    return user


async def _legacy_row_belongs_to(
    legacy: User, provider_user_id: str, settings: Settings
) -> bool:
    """Prove a pre-#684 row (trakt_uuid IS NULL) belongs to the account logging in.

    Slugs are reusable, so a slug match alone must not transfer the row
    (SEC-01). The row's own stored access token is used to read
    /users/settings; the row is adoptable only if that call returns the same
    immutable uuid as the account now authenticating. One refresh is attempted
    if the stored access token is rejected. Admin rows are never adoptable.
    """
    if legacy.is_admin:
        logger.warning(
            "legacy_adoption_refused_admin legacy_user_id=%s", legacy.id
        )
        return False
    if not legacy.trakt_access_token:
        return False

    async def _uuid_for(access_token: str) -> str | None:
        client = make_trakt_client(settings, access_token=access_token)
        try:
            profile = await client.get_profile()
        except httpx.HTTPError as exc:
            logger.info(
                "legacy_adoption_profile_failed legacy_user_id=%s error=%s",
                legacy.id,
                type(exc).__name__,
            )
            return None
        try:
            return str(profile["user"]["ids"]["uuid"])
        except (KeyError, TypeError):
            return None

    found = await _uuid_for(legacy.trakt_access_token)

    if found is None and legacy.trakt_refresh_token:
        client = make_trakt_client(settings)
        try:
            tokens = await client.refresh_token(
                legacy.trakt_refresh_token,
                client_secret=settings.TRAKT_CLIENT_SECRET,
                redirect_uri=settings.TRAKT_REDIRECT_URI,
            )
            found = await _uuid_for(tokens["access_token"])
        except (httpx.HTTPError, KeyError) as exc:
            logger.info(
                "legacy_adoption_refresh_failed legacy_user_id=%s error=%s",
                legacy.id,
                type(exc).__name__,
            )
            found = None

    ok = found is not None and hmac.compare_digest(found, provider_user_id)
    if not ok:
        logger.warning(
            "legacy_adoption_refused_uuid_mismatch legacy_user_id=%s", legacy.id
        )
    return ok
