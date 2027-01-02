"""sign_in_user decides which account a provider identity reaches (SEC-01, #684)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import Select

from backend.config import Settings
from backend.db_models import User
from backend.services.account_linking import (
    SIMKL_COLUMNS,
    TRAKT_COLUMNS,
    OwnershipCheckError,
    ProviderIdentity,
    ProviderTokens,
    sign_in_user,
)

SETTINGS = Settings(
    SECRET_KEY="test-secret-key-for-unit-tests!!",
    TRAKT_CLIENT_ID="",
    TRAKT_CLIENT_SECRET="",
    DATABASE_URL="postgresql+asyncpg://localhost/test",
)
ALICE = ProviderIdentity(account_id="uuid-alice", username="Alice", slug="alice")
TOKENS = ProviderTokens(
    access_token="new-access",
    refresh_token="new-refresh",
    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
)


@pytest.fixture(autouse=True)
def _plain_tokens(monkeypatch):
    """Keep User rows independent of TOKEN_ENC_KEY."""
    monkeypatch.setattr("backend.services.token_crypto.encrypt_token", lambda v, **_: v)
    monkeypatch.setattr(
        "backend.services.token_crypto.decrypt_and_rotate", lambda v, **_: (v, None)
    )


@pytest.fixture
def trakt(monkeypatch) -> AsyncMock:
    """Trakt client used to prove who owns a legacy row's stored token."""
    client = AsyncMock()
    monkeypatch.setattr("backend.services.clients.TraktClient", lambda **_: client)
    return client


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.trakt.tv/users/settings")
    return httpx.HTTPStatusError(
        str(status), request=request, response=httpx.Response(status, request=request)
    )


class _ExpiredTokenTrakt:
    """Trakt that rejects the stored access token and answers a refresh."""

    def __init__(self):
        self.owner = "uuid-alice"
        self.refresh_result: dict | Exception = {"access_token": "refreshed-access"}
        self.refreshed: list[str] = []

    def client(self, access_token: str | None = None, **_) -> AsyncMock:
        async def get_profile():
            if access_token == "refreshed-access":
                return _profile(self.owner)
            raise _http_error(401)

        async def refresh_token(token, **_):
            self.refreshed.append(token)
            if isinstance(self.refresh_result, Exception):
                raise self.refresh_result
            return self.refresh_result

        client = AsyncMock()
        client.get_profile.side_effect = get_profile
        client.refresh_token.side_effect = refresh_token
        return client


@pytest.fixture
def expired_trakt(monkeypatch) -> _ExpiredTokenTrakt:
    fake = _ExpiredTokenTrakt()
    monkeypatch.setattr("backend.services.clients.TraktClient", fake.client)
    return fake


def _db(*select_rows: User | None) -> AsyncMock:
    """Session whose SELECTs return `select_rows` in order."""
    rows = list(select_rows)

    async def execute(stmt):
        result = MagicMock()
        if isinstance(stmt, Select):
            result.scalar_one_or_none.return_value = rows.pop(0)
        return result

    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = execute
    return db


def _statements(db: AsyncMock) -> list[tuple[str, list]]:
    compiled = [call.args[0].compile() for call in db.execute.call_args_list]
    return [(str(c), list(c.params.values())) for c in compiled]


def _legacy_row(is_admin: bool = False) -> MagicMock:
    return MagicMock(
        id=uuid.uuid4(),
        is_admin=is_admin,
        trakt_uuid=None,
        trakt_user_id="alice",
        trakt_access_token="stored-access",
        trakt_refresh_token="",
    )


def _profile(account_id: str) -> dict:
    return {"user": {"ids": {"uuid": account_id}}}


@pytest.mark.asyncio
async def test_matches_by_immutable_id_and_releases_slug_from_other_rows(trakt):
    user = User(id=uuid.uuid4(), trakt_uuid="uuid-alice", trakt_user_id="old-slug")
    db = _db(user)

    assert await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS) is user

    (lookup, lookup_params), (release, release_params) = _statements(db)
    assert "WHERE users.trakt_uuid = " in lookup
    assert lookup_params == ["uuid-alice"]
    assert release.startswith("UPDATE users SET trakt_user_id=")
    assert "users.trakt_user_id = " in release
    assert "users.id != " in release
    assert release_params == [None, "alice", user.id]
    assert user.trakt_user_id == "alice"
    assert user.trakt_username == "Alice"
    assert user.trakt_access_token == "new-access"
    assert user.trakt_refresh_token == "new-refresh"
    assert user.trakt_token_expires_at == TOKENS.expires_at
    trakt.get_profile.assert_not_called()
    db.add.assert_not_called()
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_adopts_legacy_row_whose_own_token_proves_ownership(trakt):
    trakt.get_profile.return_value = _profile("uuid-alice")
    legacy = _legacy_row()
    db = _db(None, legacy)

    assert await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS) is legacy

    adoption, adoption_params = _statements(db)[1]
    assert "users.trakt_user_id = " in adoption
    assert "users.trakt_uuid IS NULL" in adoption
    assert adoption_params == ["alice"]
    assert legacy.trakt_uuid == "uuid-alice"
    db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "token_owner"),
    [(False, "uuid-mallory"), (True, "uuid-alice")],
    ids=["uuid-mismatch", "admin-row"],
)
async def test_refused_legacy_row_is_untouched_and_loses_its_slug(trakt, is_admin, token_owner):
    trakt.get_profile.return_value = _profile(token_owner)
    legacy = _legacy_row(is_admin=is_admin)
    db = _db(None, legacy)

    user = await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    assert user is not legacy
    db.add.assert_called_once_with(user)
    assert user.trakt_uuid == "uuid-alice"
    assert legacy.trakt_uuid is None
    assert legacy.trakt_access_token == "stored-access"
    release, release_params = _statements(db)[2]
    assert release.startswith("UPDATE users SET trakt_user_id=")
    assert "users.id != " not in release
    assert release_params == [None, "alice"]


@pytest.mark.asyncio
async def test_adopts_legacy_row_after_refreshing_its_expired_token(expired_trakt):
    legacy = _legacy_row()
    legacy.trakt_refresh_token = "stored-refresh"
    db = _db(None, legacy)

    user = await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    assert user is legacy
    assert legacy.trakt_uuid == "uuid-alice"
    assert expired_trakt.refreshed == ["stored-refresh"]
    db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "refresh_result"),
    [
        ("uuid-mallory", {"access_token": "refreshed-access"}),
        ("uuid-alice", _http_error(401)),
        ("uuid-alice", {}),
    ],
    ids=["refreshed-token-is-someone-elses", "refresh-rejected", "refresh-returns-nothing"],
)
async def test_refuses_legacy_row_when_refresh_proves_nothing(
    expired_trakt, owner, refresh_result
):
    expired_trakt.owner = owner
    expired_trakt.refresh_result = refresh_result
    legacy = _legacy_row()
    legacy.trakt_refresh_token = "stored-refresh"
    db = _db(None, legacy)

    user = await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    assert user is not legacy
    db.add.assert_called_once_with(user)
    assert legacy.trakt_uuid is None


TEMPORARY_FAILURES = pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("slow"),
        _http_error(503),
        _http_error(429),
        ValueError("body is not JSON"),
    ],
    ids=["timeout", "5xx", "throttled", "not-json"],
)


def _assert_no_account_changed(db: AsyncMock, legacy: MagicMock) -> None:
    db.add.assert_not_called()
    assert all(s.startswith("SELECT") for s, _ in _statements(db))
    assert (legacy.trakt_uuid, legacy.trakt_user_id) == (None, "alice")


@pytest.mark.asyncio
@TEMPORARY_FAILURES
async def test_temporary_profile_failure_fails_sign_in_then_retry_adopts(trakt, failure):
    trakt.get_profile.side_effect = failure
    legacy = _legacy_row()
    legacy.trakt_refresh_token = "stored-refresh"
    db = _db(None, legacy)

    with pytest.raises(OwnershipCheckError):
        await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    _assert_no_account_changed(db, legacy)
    trakt.refresh_token.assert_not_called()

    trakt.get_profile.side_effect = [_profile("uuid-alice")]
    retry = _db(None, legacy)
    assert await sign_in_user(retry, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS) is legacy


@pytest.mark.asyncio
@TEMPORARY_FAILURES
async def test_temporary_refresh_failure_fails_sign_in(expired_trakt, failure):
    expired_trakt.refresh_result = failure
    legacy = _legacy_row()
    legacy.trakt_refresh_token = "stored-refresh"
    db = _db(None, legacy)

    with pytest.raises(OwnershipCheckError):
        await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    _assert_no_account_changed(db, legacy)
    assert legacy.trakt_refresh_token == "stored-refresh"


@pytest.mark.asyncio
async def test_failure_after_refresh_keeps_the_new_tokens_for_the_retry(trakt):
    """The refresh spends the stored token and a failed sign-in rolls back (#1131)."""
    trakt.get_profile.side_effect = [_http_error(401), _http_error(503)]
    trakt.refresh_token.return_value = {
        "access_token": "refreshed-access",
        "refresh_token": "refreshed-refresh",
        "expires_in": 7776000,
    }
    legacy = _legacy_row()
    legacy.trakt_refresh_token = "stored-refresh"
    db = _db(None, legacy)
    committed = []
    db.commit.side_effect = lambda: committed.append(
        (legacy.trakt_access_token, legacy.trakt_refresh_token)
    )

    with pytest.raises(OwnershipCheckError):
        await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    _assert_no_account_changed(db, legacy)
    assert committed == [("refreshed-access", "refreshed-refresh")]


@pytest.mark.asyncio
async def test_creates_account_for_unknown_identity(trakt):
    db = _db(None, None)

    user = await sign_in_user(db, TRAKT_COLUMNS, ALICE, TOKENS, SETTINGS)

    db.add.assert_called_once_with(user)
    assert (user.trakt_uuid, user.trakt_user_id) == ("uuid-alice", "alice")
    assert user.last_seen_at is not None
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_without_slug_is_matched_by_account_id_only():
    db = _db(None)
    bob = ProviderIdentity(account_id="42", username="bob", slug=None)

    user = await sign_in_user(db, SIMKL_COLUMNS, bob, TOKENS, SETTINGS)

    assert len(_statements(db)) == 1
    assert (user.simkl_user_id, user.simkl_username) == ("42", "bob")
    assert user.simkl_access_token == "new-access"
    assert user.trakt_user_id is None
