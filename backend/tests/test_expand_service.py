"""Tests for expand_pool service — pool expansion with Trakt/TMDB sources."""

from __future__ import annotations

import asyncio
import functools
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from backend.services.expand import (
    _expand_from_similar,
    _expand_pool_inner,
    _upsert_film_from_tmdb,
)

TMDB_READ_ACCESS_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJ0ZXN0In0.sig"


def _mock_session_factory(db):
    """Create a context manager that yields the given db mock."""
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _make_user(user_id=None):
    user = MagicMock()
    user.id = user_id or uuid.uuid4()
    user.trakt_access_token = "fake-token"
    user.trakt_token_expires_at = None
    user.trakt_user_id = "testuser"
    return user


class TestExpandPoolInner:
    @pytest.mark.asyncio
    async def test_happy_path_calls_recommendations_source(self):
        """expand_pool should call Trakt recommendations and upsert films."""
        user_id = uuid.uuid4()
        user = _make_user(user_id)
        db = AsyncMock()

        # Mock recent expansions query (empty = no cooldowns)
        recent_result = MagicMock()
        recent_result.all.return_value = []

        # Mock Movie lookup after upsert
        movie_uuid = uuid.uuid4()
        movie_lookup = MagicMock()
        movie_lookup.scalar_one_or_none.return_value = movie_uuid

        # Mock user_movie insert
        insert_result = MagicMock()
        insert_result.rowcount = 1

        async def fake_execute(stmt):
            result = MagicMock()
            stmt_str = str(stmt)
            if "pool_expansion" in stmt_str.lower():
                result.all.return_value = []
                return result
            if "movie" in stmt_str.lower() and "select" in stmt_str.lower():
                result.scalar_one_or_none.return_value = movie_uuid
                return result
            result.rowcount = 1
            return result

        db.execute = fake_execute
        db.get = AsyncMock(return_value=user)

        fake_recs = [
            {"ids": {"trakt": 101, "imdb": "tt001"}, "title": "Rec Film", "year": 2024}
        ]
        trakt_mock = AsyncMock()
        trakt_mock.get_recommendations.return_value = fake_recs

        with (
            patch(
                "backend.services.expand.async_session_factory",
                return_value=_mock_session_factory(db),
            ),
            patch(
                "backend.services.expand.try_acquire_xact_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch("backend.services.clients.TraktClient", return_value=trakt_mock),
            patch("backend.services.expand.get_settings") as mock_settings,
            patch("backend.services.expand.backfill_posters", new_callable=AsyncMock),
        ):
            mock_settings.return_value = MagicMock(
                TRAKT_CLIENT_ID="fake", TMDB_API_KEY=""
            )
            result = await _expand_pool_inner(user_id, "movie")

        assert result == 1
        trakt_mock.get_recommendations.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cooldown_skips_source(self):
        """Source with recent expansion within cooldown should be skipped."""
        user_id = uuid.uuid4()
        user = _make_user(user_id)
        db = AsyncMock()

        # Return recent expansion that covers all sources
        recent_result = MagicMock()
        recent_row = MagicMock()
        recent_row.source = "trakt_recommendations"
        recent_row.source_key = "movie_default"
        recent_result.all.return_value = [recent_row]

        call_idx = 0

        async def fake_execute(stmt):
            nonlocal call_idx
            call_idx += 1
            result = MagicMock()
            if call_idx == 1:
                result.all.return_value = [recent_row]
                return result
            result.all.return_value = []
            result.scalar_one_or_none.return_value = None
            result.rowcount = 0
            return result

        db.execute = fake_execute
        db.get = AsyncMock(return_value=user)

        trakt_mock = AsyncMock()
        trakt_mock.get_recommendations.return_value = []

        with (
            patch(
                "backend.services.expand.async_session_factory",
                return_value=_mock_session_factory(db),
            ),
            patch(
                "backend.services.expand.try_acquire_xact_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch("backend.services.clients.TraktClient", return_value=trakt_mock),
            patch("backend.services.expand.get_settings") as mock_settings,
            patch("backend.services.expand.backfill_posters", new_callable=AsyncMock),
        ):
            mock_settings.return_value = MagicMock(
                TRAKT_CLIENT_ID="fake", TMDB_API_KEY=""
            )
            await _expand_pool_inner(user_id, "movie")

        # Recommendations should NOT be called (cooldown active)
        trakt_mock.get_recommendations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_run_when_expansion_lock_held(self):
        """A concurrent expansion for the same user must not repeat external work."""
        user_id = uuid.uuid4()
        user = _make_user(user_id)
        db = AsyncMock()
        db.add = MagicMock()
        db.get = AsyncMock(return_value=user)

        trakt_mock = AsyncMock()

        with (
            patch(
                "backend.services.expand.async_session_factory",
                return_value=_mock_session_factory(db),
            ),
            patch(
                "backend.services.expand.try_acquire_xact_lock",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch("backend.services.clients.TraktClient", return_value=trakt_mock),
            patch("backend.services.expand.get_settings") as mock_settings,
            patch("backend.services.expand.backfill_posters", new_callable=AsyncMock),
        ):
            mock_settings.return_value = MagicMock(
                TRAKT_CLIENT_ID="fake", TMDB_API_KEY=""
            )
            result = await _expand_pool_inner(user_id, "movie")

        assert result == 0
        trakt_mock.get_recommendations.assert_not_awaited()
        trakt_mock.get_anticipated.assert_not_awaited()
        trakt_mock.get_popular_page.assert_not_awaited()
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("media_type", ["movie", "show"])
    async def test_acquires_lock_before_reading_cooldowns(self, media_type):
        """The lock must be taken before the cooldown read, keyed per media_type."""
        user_id = uuid.uuid4()
        user = _make_user(user_id)
        db = AsyncMock()
        db.get = AsyncMock(return_value=user)
        events: list[str] = []

        async def fake_lock(db_, scope, key):
            events.append("lock")
            return True

        async def fake_execute(stmt):
            result = MagicMock()
            if "pool_expansion" in str(stmt).lower():
                events.append("recent")
            result.all.return_value = []
            result.scalar_one_or_none.return_value = None
            result.rowcount = 0
            return result

        db.execute = fake_execute

        trakt_mock = AsyncMock()
        trakt_mock.get_recommendations.return_value = []
        trakt_mock.get_anticipated.return_value = []
        trakt_mock.get_popular_page.return_value = []

        with (
            patch(
                "backend.services.expand.async_session_factory",
                return_value=_mock_session_factory(db),
            ),
            patch(
                "backend.services.expand.try_acquire_xact_lock",
                new_callable=AsyncMock,
                side_effect=fake_lock,
            ) as lock_mock,
            patch("backend.services.clients.TraktClient", return_value=trakt_mock),
            patch("backend.services.expand.get_settings") as mock_settings,
            patch("backend.services.expand.backfill_posters", new_callable=AsyncMock),
        ):
            mock_settings.return_value = MagicMock(
                TRAKT_CLIENT_ID="fake", TMDB_API_KEY=""
            )
            await _expand_pool_inner(user_id, media_type)

        assert events[:2] == ["lock", "recent"]
        lock_mock.assert_awaited_once_with(db, f"pool_expansion_{media_type}", user_id)

    @pytest.mark.asyncio
    async def test_returns_zero_when_user_not_found(self):
        """Should return 0 when user doesn't exist."""
        db = AsyncMock()
        db.get = AsyncMock(return_value=None)

        with (
            patch(
                "backend.services.expand.async_session_factory",
                return_value=_mock_session_factory(db),
            ),
            patch("backend.services.expand.get_settings") as mock_settings,
        ):
            mock_settings.return_value = MagicMock(TRAKT_CLIENT_ID="fake")
            result = await _expand_pool_inner(uuid.uuid4(), "movie")

        assert result == 0


class _UserRow:
    """A stored users row with an expiring Trakt token, and its row lock."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.columns = {
            "trakt_access_token": "old-access",
            "trakt_refresh_token": "old-refresh",
            "trakt_token_expires_at": datetime.now(timezone.utc)
            + timedelta(minutes=30),
        }


class _RowSession:
    """An AsyncSession stand-in whose row lock really blocks other sessions."""

    def __init__(self, row: _UserRow):
        self.row = row
        self.holds_lock = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self._release()

    def _release(self):
        if self.holds_lock:
            self.holds_lock = False
            self.row.lock.release()

    async def get(self, model, user_id):
        self.user = SimpleNamespace(**self.row.columns)
        return self.user

    async def refresh(self, user, with_for_update):
        # Any stronger lock deadlocks against the swipe request's transaction.
        assert with_for_update == {"key_share": True}
        await self.row.lock.acquire()
        self.holds_lock = True
        vars(user).update(self.row.columns)

    async def commit(self):
        self.row.columns = dict(vars(self.user))
        self._release()

    async def execute(self, stmt):
        result = MagicMock()
        result.all.return_value = []
        return result

    async def flush(self):
        pass

    def add(self, obj):
        pass


_REFRESHED = {
    "access_token": "new-access",
    "refresh_token": "new-refresh",
    "expires_in": 7776000,
}


class TestExpandRefreshesTraktToken:
    @staticmethod
    async def _expand(row, refresh_token, media_types):
        """Run overlapping expansions; return the token each Trakt source used."""
        tokens_used = []

        def make_client(settings, access_token):
            tokens_used.append(access_token)
            client = AsyncMock()
            client.get_recommendations.return_value = []
            client.get_anticipated.return_value = []
            client.get_popular_page.return_value = []
            return client

        with (
            patch(
                "backend.services.expand.async_session_factory",
                side_effect=lambda: _RowSession(row),
            ),
            patch(
                "backend.services.expand.try_acquire_xact_lock",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "backend.services.expand.get_settings",
                return_value=MagicMock(TMDB_API_KEY=""),
            ),
            patch("backend.services.expand.make_trakt_client", make_client),
            patch("backend.services.token_refresh.TraktClient") as refresh_client,
        ):
            refresh_client.return_value.refresh_token = refresh_token
            await asyncio.gather(
                *(_expand_pool_inner(uuid.uuid4(), m) for m in media_types)
            )
        return tokens_used

    @pytest.mark.asyncio
    async def test_overlapping_runs_refresh_an_expiring_token_once(self):
        row = _UserRow()

        async def refresh(*args, **kwargs):
            await asyncio.sleep(0.01)  # let the other run reach its own refresh
            return _REFRESHED

        refresh_token = AsyncMock(side_effect=refresh)
        tokens_used = await self._expand(row, refresh_token, ["movie", "show"])

        refresh_token.assert_awaited_once()
        assert refresh_token.await_args.args == ("old-refresh",)
        assert tokens_used == ["new-access"] * 6  # three Trakt sources per run
        assert row.columns["trakt_access_token"] == "new-access"
        assert row.columns["trakt_refresh_token"] == "new-refresh"
        assert row.columns["trakt_token_expires_at"] > datetime.now(
            timezone.utc
        ) + timedelta(days=89)

    @pytest.mark.asyncio
    async def test_failed_refresh_still_expands_with_the_stored_token(self):
        row = _UserRow()
        refresh_token = AsyncMock(side_effect=httpx.ConnectError("trakt down"))

        tokens_used = await self._expand(row, refresh_token, ["movie"])

        refresh_token.assert_awaited_once()
        assert tokens_used == ["old-access"] * 3

    @pytest.mark.asyncio
    async def test_refreshed_token_stays_stored_when_the_expansion_fails(self):
        row = _UserRow()

        with (
            patch(
                "backend.services.expand._expand_from_anticipated",
                side_effect=RuntimeError("expansion failed"),
            ),
            pytest.raises(RuntimeError, match="expansion failed"),
        ):
            await self._expand(row, AsyncMock(return_value=_REFRESHED), ["movie"])

        assert row.columns["trakt_access_token"] == "new-access"
        assert row.columns["trakt_refresh_token"] == "new-refresh"


class TestExpandFromSimilar:
    @pytest.mark.asyncio
    async def test_calls_real_fetch_similar_films_with_tmdb_id_only(self):
        """Source B must reach TMDB through the real fetch_similar_films.

        Only the HTTP transport is mocked, so this exercises the call site's
        arity against the real one-argument signature; a reintroduced second
        parameter raises TypeError here instead of being swallowed by
        expand_pool's catch-all.
        """
        user_id = uuid.uuid4()
        settings = MagicMock(TMDB_API_KEY=TMDB_READ_ACCESS_TOKEN)
        now = datetime.now(timezone.utc)

        top_row = MagicMock()
        top_row.movie_id = uuid.uuid4()
        top_row.tmdb_id = 42
        top_result = MagicMock()
        top_result.all.return_value = [top_row]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=top_result)
        db.add = MagicMock()

        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 5,
                            "title": "Rec",
                            "release_date": "2020-01-01",
                            "overview": "o",
                            "genre_ids": [28],
                        }
                    ]
                },
            )

        transport = httpx.MockTransport(handler)
        upsert = AsyncMock(return_value=True)

        with (
            patch("backend.services.tmdb.get_settings", return_value=settings),
            patch(
                "httpx.AsyncClient",
                functools.partial(httpx.AsyncClient, transport=transport),
            ),
            patch("backend.services.expand._upsert_film_from_tmdb", upsert),
            patch("backend.services.expand.asyncio.sleep", new_callable=AsyncMock),
        ):
            added = await _expand_from_similar(db, user_id, settings, set(), now)

        assert added == 1
        assert len(requests) == 1
        assert (
            str(requests[0].url)
            == "https://api.themoviedb.org/3/movie/42/recommendations"
        )
        upsert.assert_awaited_once()
        film = upsert.await_args.args[2]
        assert film["tmdb_id"] == 5
        assert film["genres"] == ["action"]


class TestTmdbExpansionIsMoviesOnly:
    """TMDB ids are only unique per media type, so shows must be filtered out."""

    @staticmethod
    def _assert_filters_to_movies(stmt):
        compiled = stmt.compile(dialect=postgresql.dialect())
        assert "movies.media_type = " in str(compiled).split("WHERE", 1)[1]
        assert "movie" in compiled.params.values()

    @pytest.mark.asyncio
    async def test_shows_are_not_used_as_seeds(self):
        top_result = MagicMock()
        top_result.all.return_value = []
        db = AsyncMock()
        db.execute.return_value = top_result

        await _expand_from_similar(
            db,
            uuid.uuid4(),
            MagicMock(TMDB_API_KEY=TMDB_READ_ACCESS_TOKEN),
            set(),
            datetime.now(timezone.utc),
        )

        self._assert_filters_to_movies(db.execute.await_args_list[0].args[0])

    @pytest.mark.asyncio
    async def test_show_with_same_tmdb_id_is_not_attached(self):
        existing = MagicMock()
        existing.first.return_value = None
        db = AsyncMock()
        db.execute.return_value = existing

        with patch(
            "backend.services.expand._lookup_trakt_id",
            new_callable=AsyncMock,
            return_value=None,
        ):
            added = await _upsert_film_from_tmdb(
                db, uuid.uuid4(), {"tmdb_id": 5}, MagicMock()
            )

        assert added is False
        db.execute.assert_awaited_once()
        self._assert_filters_to_movies(db.execute.await_args.args[0])


class TestUpsertFilmFromTmdbValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "film",
        [
            {"tmdb_id": "123"},
            {"tmdb_id": "123/../users"},
            {"tmdb_id": 12.5},
            {"tmdb_id": True},
            {"tmdb_id": False},
            {"tmdb_id": 0},
            {"tmdb_id": -5},
            {"tmdb_id": None},
            {},
        ],
    )
    async def test_rejects_invalid_tmdb_id(self, film):
        db = AsyncMock()
        lookup = AsyncMock()

        with patch("backend.services.expand._lookup_trakt_id", lookup):
            added = await _upsert_film_from_tmdb(db, uuid.uuid4(), film, MagicMock())

        assert added is False
        db.execute.assert_not_awaited()
        lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_accepts_positive_integer_tmdb_id(self):
        movie_uuid = uuid.uuid4()
        settings = MagicMock()

        existing_result = MagicMock()
        existing_result.first.return_value = None
        upsert_result = MagicMock()
        movie_select_result = MagicMock()
        movie_select_result.scalar_one_or_none.return_value = movie_uuid
        user_movie_result = MagicMock()
        user_movie_result.rowcount = 1

        db = AsyncMock()
        db.execute = AsyncMock(
            side_effect=[
                existing_result,
                upsert_result,
                movie_select_result,
                user_movie_result,
            ]
        )
        lookup = AsyncMock(return_value=101)

        with patch("backend.services.expand._lookup_trakt_id", lookup):
            added = await _upsert_film_from_tmdb(
                db,
                uuid.uuid4(),
                {"tmdb_id": 5, "title": "Valid Film", "year": 2024},
                settings,
            )

        assert added is True
        lookup.assert_awaited_once_with(5, settings)
