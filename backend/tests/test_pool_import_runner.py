"""Tests for the pool-import background job helpers in backend/services/pool_import.py.

Covers `force_pool_sync`, `run_pool_import`, and `effective_status`
with assertions that backend/tests/test_users_router.py's existing
TestRunPoolImport / TestRecordPoolImportOutcome / TestEffectivePoolImportStatus
classes do not make (provider-dispatch details, multi-session failure
fallbacks, and naive-datetime / missing-started_at edge cases).
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Encrypted token columns need a TOKEN_ENC_KEY; set it and clear the cached
# settings/Fernet so this file also passes when run alone.
os.environ.setdefault("TOKEN_ENC_KEY", "test-secret-key-for-unit-tests-32b")

from backend.config import get_settings  # noqa: E402

get_settings.cache_clear()

from backend.services.token_crypto import _fernet  # noqa: E402

_fernet.cache_clear()

from backend.db_models import User  # noqa: E402
from backend.services.pool_import import (  # noqa: E402
    effective_status,
    force_pool_sync,
    run_pool_import,
)


# ---------------------------------------------------------------------------
# force_pool_sync — provider dispatch
# ---------------------------------------------------------------------------


class TestForcePoolSync:
    @pytest.mark.asyncio
    async def test_simkl_only_user_refreshes_simkl_token_only(self):
        user = MagicMock()
        user.trakt_access_token = None
        user.simkl_access_token = "enc"
        db = MagicMock()

        with (
            patch(
                "backend.services.pool_import.ensure_fresh_token",
                new=AsyncMock(),
            ) as mock_trakt_refresh,
            patch(
                "backend.services.pool_import.ensure_fresh_simkl_token",
                new=AsyncMock(return_value=user),
            ) as mock_simkl_refresh,
            patch(
                "backend.services.pool_import.populate_movie_pool",
                new=AsyncMock(return_value=False),
            ) as mock_pool,
        ):
            result = await force_pool_sync(user, db)

        mock_trakt_refresh.assert_not_awaited()
        mock_simkl_refresh.assert_awaited_once_with(user, db)
        mock_pool.assert_awaited_once_with(user, db, force=True)
        assert result == (user, False)

    @pytest.mark.asyncio
    async def test_user_without_provider_tokens_skips_both_refreshes(self):
        user = MagicMock()
        user.trakt_access_token = None
        user.simkl_access_token = None
        db = MagicMock()

        with (
            patch(
                "backend.services.pool_import.ensure_fresh_token",
                new=AsyncMock(),
            ) as mock_trakt_refresh,
            patch(
                "backend.services.pool_import.ensure_fresh_simkl_token",
                new=AsyncMock(),
            ) as mock_simkl_refresh,
            patch(
                "backend.services.pool_import.populate_movie_pool",
                new=AsyncMock(return_value=True),
            ) as mock_pool,
        ):
            result = await force_pool_sync(user, db)

        mock_trakt_refresh.assert_not_awaited()
        mock_simkl_refresh.assert_not_awaited()
        mock_pool.assert_awaited_once_with(user, db, force=True)
        assert result == (user, True)


# ---------------------------------------------------------------------------
# force_pool_sync — Trakt token refresh under the user row lock
# ---------------------------------------------------------------------------


_TOKEN_COLUMNS = (
    "trakt_access_token_enc",
    "trakt_refresh_token_enc",
    "trakt_token_expires_at",
)


class _UserRow:
    """A stored users row: its committed token columns and its row lock."""

    def __init__(self, user: User):
        self.lock = asyncio.Lock()
        self.store(user)

    def store(self, user: User) -> None:
        self.columns = {name: getattr(user, name) for name in _TOKEN_COLUMNS}

    def load_into(self, user: User) -> None:
        for name, value in self.columns.items():
            setattr(user, name, value)


class _RowSession:
    """An AsyncSession stand-in whose FOR UPDATE really waits for the row lock."""

    def __init__(self, row: _UserRow, user: User):
        self.row = row
        self.user = user
        self.holds_lock = False

    async def refresh(self, user, with_for_update=False):
        if with_for_update and not self.holds_lock:
            await self.row.lock.acquire()
            self.holds_lock = True
        self.row.load_into(user)

    async def flush(self):
        pass

    async def commit(self):
        self.row.store(self.user)
        if self.holds_lock:
            self.holds_lock = False
            self.row.lock.release()


def _expiring_user(user_id: uuid.UUID) -> User:
    user = User(id=user_id, trakt_user_id="alice")
    user.trakt_access_token = "old-access"
    user.trakt_refresh_token = "old-refresh"
    user.trakt_token_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
    return user


@pytest.mark.asyncio
async def test_overlapping_syncs_refresh_an_expiring_token_once():
    user_id = uuid.uuid4()
    row = _UserRow(_expiring_user(user_id))
    sessions = [_RowSession(row, _expiring_user(user_id)) for _ in range(2)]
    fetched_with = []

    async def refresh_token(*args, **kwargs):
        await asyncio.sleep(0.01)  # let the other sync reach its own refresh
        return {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 7776000,
        }

    async def fetch_trakt_pool(user, settings, media_type, failures):
        (session,) = [s for s in sessions if s.user is user]
        assert not session.holds_lock
        fetched_with.append(user.trakt_access_token)
        return {}, set(), {}

    with (
        patch("backend.services.token_refresh.TraktClient") as mock_client_cls,
        patch("backend.services.pool._fetch_trakt_pool", new=fetch_trakt_pool),
    ):
        mock_refresh = mock_client_cls.return_value.refresh_token = AsyncMock(
            side_effect=refresh_token
        )
        results = await asyncio.gather(
            *(force_pool_sync(session.user, session) for session in sessions)
        )

    assert [complete for _, complete in results] == [True, True]
    mock_refresh.assert_awaited_once()
    assert mock_refresh.await_args.args == ("old-refresh",)
    assert fetched_with == ["new-access"] * 4  # movies and shows, for each sync


# ---------------------------------------------------------------------------
# run_pool_import — session-factory test helper
# ---------------------------------------------------------------------------


def _session_factory(*sessions):
    """A MagicMock async-session-factory.

    Its side_effect yields one context-manager mock per call, each wrapping
    the next session in `sessions` (so a second `async with
    async_session_factory() as session:` in the same test gets a distinct
    session/mock set).
    """
    managers = []
    for session in sessions:
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=session)
        manager.__aexit__ = AsyncMock(return_value=False)
        managers.append(manager)
    return MagicMock(side_effect=managers)


def _recorded_params(session):
    (stmt,) = [c.args[0] for c in session.execute.await_args_list]
    return stmt.compile().params


# ---------------------------------------------------------------------------
# run_pool_import — records the outcome of a successful sync
# ---------------------------------------------------------------------------


class TestRunPoolImportRecordsOutcome:
    STARTED_AT = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_successful_sync_records_complete_status(self):
        user_id = uuid.uuid4()
        user = MagicMock()
        session = MagicMock()
        session.get = AsyncMock(return_value=user)
        session.execute = AsyncMock()
        session.commit = AsyncMock()

        factory = _session_factory(session)

        with (
            patch("backend.services.pool_import.async_session_factory", factory),
            patch(
                "backend.services.pool_import.force_pool_sync",
                new=AsyncMock(return_value=(user, True)),
            ),
        ):
            await run_pool_import(user_id, self.STARTED_AT)

        stmt = session.execute.await_args.args[0]
        params = stmt.compile().params
        assert params["pool_import_status"] == "complete"
        assert self.STARTED_AT in params.values()
        assert user_id in params.values()
        session.commit.assert_awaited_once()
        factory.assert_called_once()

    @pytest.mark.asyncio
    async def test_incomplete_sync_records_failed_status(self):
        user_id = uuid.uuid4()
        user = MagicMock()
        session = MagicMock()
        session.get = AsyncMock(return_value=user)
        session.execute = AsyncMock()
        session.commit = AsyncMock()

        factory = _session_factory(session)

        with (
            patch("backend.services.pool_import.async_session_factory", factory),
            patch(
                "backend.services.pool_import.force_pool_sync",
                new=AsyncMock(return_value=(user, False)),
            ),
        ):
            await run_pool_import(user_id, self.STARTED_AT)

        stmt = session.execute.await_args.args[0]
        params = stmt.compile().params
        assert params["pool_import_status"] == "failed"
        assert self.STARTED_AT in params.values()
        assert user_id in params.values()
        session.commit.assert_awaited_once()
        factory.assert_called_once()


# ---------------------------------------------------------------------------
# run_pool_import — failure paths
# ---------------------------------------------------------------------------


class TestRunPoolImportFailurePaths:
    STARTED_AT = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_sync_raising_falls_back_to_recording_failed_in_second_session(
        self, caplog
    ):
        user_id = uuid.uuid4()
        user = MagicMock()

        session1 = MagicMock()
        session1.get = AsyncMock(return_value=user)
        session1.execute = AsyncMock()
        session1.commit = AsyncMock()

        session2 = MagicMock()
        session2.execute = AsyncMock()
        session2.commit = AsyncMock()

        factory = _session_factory(session1, session2)

        with (
            patch("backend.services.pool_import.async_session_factory", factory),
            patch(
                "backend.services.pool_import.force_pool_sync",
                new=AsyncMock(side_effect=RuntimeError("boom")),
            ),
            caplog.at_level(logging.ERROR, logger="backend.services.pool_import"),
        ):
            await run_pool_import(user_id, self.STARTED_AT)

        stmt = session2.execute.await_args.args[0]
        params = stmt.compile().params
        assert params["pool_import_status"] == "failed"
        assert self.STARTED_AT in params.values()
        session2.commit.assert_awaited_once()
        assert "Pool import failed" in caplog.text

    @pytest.mark.asyncio
    async def test_missing_user_returns_early_without_recording(self):
        user_id = uuid.uuid4()
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        session.execute = AsyncMock()
        session.commit = AsyncMock()

        factory = _session_factory(session)

        with (
            patch("backend.services.pool_import.async_session_factory", factory),
            patch(
                "backend.services.pool_import.force_pool_sync",
                new=AsyncMock(),
            ) as mock_force_sync,
        ):
            await run_pool_import(user_id, self.STARTED_AT)

        mock_force_sync.assert_not_awaited()
        session.execute.assert_not_awaited()
        factory.assert_called_once()

    @pytest.mark.asyncio
    async def test_both_sessions_failing_logs_without_raising(self, caplog):
        user_id = uuid.uuid4()
        user = MagicMock()

        session1 = MagicMock()
        session1.get = AsyncMock(return_value=user)
        session1.execute = AsyncMock()
        session1.commit = AsyncMock()

        session2 = MagicMock()
        session2.execute = AsyncMock(side_effect=RuntimeError("db down"))
        session2.commit = AsyncMock()

        factory = _session_factory(session1, session2)

        with (
            patch("backend.services.pool_import.async_session_factory", factory),
            patch(
                "backend.services.pool_import.force_pool_sync",
                new=AsyncMock(side_effect=RuntimeError("boom")),
            ),
            caplog.at_level(logging.ERROR, logger="backend.services.pool_import"),
        ):
            await run_pool_import(user_id, self.STARTED_AT)

        assert "Could not mark pool import failed" in caplog.text


# ---------------------------------------------------------------------------
# effective_status — staleness and naive datetimes
# ---------------------------------------------------------------------------


class TestEffectivePoolImportStatusNaiveDatetimes:
    """Covers the naive-started_at and None-started_at-while-importing
    branches that test_users_router.py's TestEffectivePoolImportStatus does
    not exercise (it only uses aware started_at values)."""

    @pytest.mark.parametrize(
        "started_ago, aware, expected",
        [
            (None, True, "failed"),
            (timedelta(minutes=1), False, "importing"),
            (timedelta(minutes=25), False, "failed"),
            (timedelta(minutes=19), True, "importing"),
            (timedelta(minutes=21), True, "failed"),
        ],
    )
    def test_importing_status_with_various_started_at(
        self, started_ago, aware, expected
    ):
        now = datetime.now(timezone.utc)
        if started_ago is None:
            started_at = None
        else:
            ref = now if aware else now.replace(tzinfo=None)
            started_at = ref - started_ago

        assert effective_status("importing", started_at, now) == expected
