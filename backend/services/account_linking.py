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
from backend.services.pool import describe_failure
from backend.services.token_refresh import store_refreshed_trakt_tokens

logger = logging.getLogger(__name__)


class ProviderProfileError(Exception):
    """A provider's profile payload lacks the fields that identify an account."""


class OwnershipCheckError(Exception):
    """The provider gave no answer on who owns a legacy row; a retry may get one."""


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
    """Return the flushed account `identity` belongs to, creating it if none does.

    Raises OwnershipCheckError, with no account created or changed hands, when
    the provider cannot currently say who owns a matching legacy row.
    """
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
        db, candidate, identity.account_id, settings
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
    db: AsyncSession, legacy: User, provider_user_id: str, settings: Settings
) -> bool:
    """Prove a pre-#684 row (trakt_uuid IS NULL) belongs to the account logging in.

    Slugs are reusable, so a slug match alone must not transfer the row
    (SEC-01). The row is adoptable only if its own stored token resolves to the
    same immutable uuid as the account now authenticating. Admin rows are never
    adoptable. Raises OwnershipCheckError when Trakt gives no answer: a False
    strands the row for good, so it must mean an actual refusal (#1131).
    """
    if legacy.is_admin:
        logger.warning(
            "legacy_adoption_refused_admin legacy_user_id=%s", legacy.id
        )
        return False
    if not legacy.trakt_access_token:
        return False

    try:
        found = await _stored_token_uuid(db, legacy, settings)
    except (httpx.HTTPError, ValueError) as exc:
        logger.error(
            "legacy_adoption_check_failed legacy_user_id=%s error=%s",
            legacy.id,
            describe_failure(exc),
        )
        # The cause's message can quote headers or the body.
        raise OwnershipCheckError from None

    ok = found is not None and hmac.compare_digest(found, provider_user_id)
    if not ok:
        logger.warning(
            "legacy_adoption_refused_uuid_mismatch legacy_user_id=%s", legacy.id
        )
    return ok


async def _stored_token_uuid(
    db: AsyncSession, legacy: User, settings: Settings
) -> str | None:
    """Return the Trakt uuid the row's stored token resolves to, None if it is dead.

    One refresh is attempted if the stored access token is rejected.
    """
    found = await _uuid_for(legacy, settings)
    if found is not None or not legacy.trakt_refresh_token:
        return found

    try:
        tokens = await make_trakt_client(settings).refresh_token(
            legacy.trakt_refresh_token,
            client_secret=settings.TRAKT_CLIENT_SECRET,
            redirect_uri=settings.TRAKT_REDIRECT_URI,
        )
        store_refreshed_trakt_tokens(legacy, tokens)
    except KeyError:
        logger.info("legacy_adoption_refresh_empty legacy_user_id=%s", legacy.id)
        return None
    except httpx.HTTPStatusError as exc:
        if not _is_rejection(exc):
            raise
        logger.info(
            "legacy_adoption_refresh_failed legacy_user_id=%s error=%s",
            legacy.id,
            describe_failure(exc),
        )
        return None
    # The refresh may have spent the old refresh token, so the new pair must
    # survive the rollback of a sign-in that fails after this point.
    await db.commit()
    return await _uuid_for(legacy, settings)


async def _uuid_for(legacy: User, settings: Settings) -> str | None:
    """Return the uuid behind the row's access token, None if Trakt rejects it."""
    client = make_trakt_client(settings, access_token=legacy.trakt_access_token)
    try:
        profile = await client.get_profile()
    except httpx.HTTPStatusError as exc:
        if not _is_rejection(exc):
            raise
        logger.info(
            "legacy_adoption_profile_failed legacy_user_id=%s error=%s",
            legacy.id,
            describe_failure(exc),
        )
        return None
    try:
        return str(profile["user"]["ids"]["uuid"])
    except (KeyError, TypeError):
        return None


def _is_rejection(exc: httpx.HTTPStatusError) -> bool:
    """True when Trakt refused the credentials, not when it timed out or throttled us."""
    status = exc.response.status_code
    return 400 <= status < 500 and status not in (408, 429)
