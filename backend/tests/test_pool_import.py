"""Pure unit tests for pool-import lifecycle rules (no DB, no patching)."""

from __future__ import annotations

import ast
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.services.pool import SYNC_COOLDOWN
from backend.services.pool_import import (
    POOL_IMPORT_STALE_AFTER,
    effective_status,
    should_start_on_consent,
    start_import,
    started_recently,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POOL_IMPORT_MODULE = REPO_ROOT / "backend" / "services" / "pool_import.py"

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
PLUS_TWO = timezone(timedelta(hours=2))
MINUS_FIVE = timezone(timedelta(hours=-5))


class TestModuleBoundary:
    def test_pool_import_service_imports_nothing_from_fastapi_or_routers(self):
        tree = ast.parse(POOL_IMPORT_MODULE.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("fastapi")
                    assert not alias.name.startswith("backend.routers")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("fastapi")
                assert not module.startswith("backend.routers")


class TestEffectiveStatus:
    @pytest.mark.parametrize(
        "status, started_at, expected",
        [
            pytest.param("importing", None, "failed", id="importing-missing-started_at"),
            pytest.param("importing", NOW, "importing", id="importing-just-started"),
            pytest.param(
                "importing",
                NOW - timedelta(minutes=19, seconds=59),
                "importing",
                id="importing-just-under-stale-threshold",
            ),
            pytest.param(
                "importing",
                NOW - POOL_IMPORT_STALE_AFTER,
                "importing",
                id="importing-at-exact-stale-boundary-not-stale",
            ),
            pytest.param(
                "importing",
                NOW - POOL_IMPORT_STALE_AFTER - timedelta(seconds=1),
                "failed",
                id="importing-strictly-older-than-stale-threshold",
            ),
            pytest.param(
                "importing",
                (NOW - timedelta(minutes=5)).replace(tzinfo=None),
                "importing",
                id="importing-naive-fresh",
            ),
            pytest.param(
                "importing",
                (NOW - POOL_IMPORT_STALE_AFTER).replace(tzinfo=None),
                "importing",
                id="importing-naive-at-exact-boundary",
            ),
            pytest.param(
                "importing",
                (NOW - timedelta(minutes=21)).replace(tzinfo=None),
                "failed",
                id="importing-naive-stale",
            ),
            pytest.param(
                "importing",
                (NOW - timedelta(minutes=5)).astimezone(PLUS_TWO),
                "importing",
                id="importing-non-utc-aware-fresh",
            ),
            pytest.param(
                "importing",
                (NOW - timedelta(minutes=21)).astimezone(PLUS_TWO),
                "failed",
                id="importing-non-utc-aware-stale",
            ),
            pytest.param("complete", None, "complete", id="complete-missing-started_at"),
            pytest.param(
                "complete", NOW - timedelta(days=2), "complete", id="complete-old"
            ),
            pytest.param("failed", NOW, "failed", id="failed-fresh"),
            pytest.param(None, None, None, id="none-missing-started_at"),
            pytest.param(None, NOW - timedelta(days=2), None, id="none-old"),
        ],
    )
    def test_effective_status(self, status, started_at, expected):
        assert effective_status(status, started_at, NOW) == expected


class TestStartedRecently:
    @pytest.mark.parametrize(
        "started_at, expected",
        [
            pytest.param(None, False, id="missing-started_at"),
            pytest.param(NOW, True, id="just-started"),
            pytest.param(
                NOW - SYNC_COOLDOWN + timedelta(seconds=1),
                True,
                id="strictly-within-cooldown",
            ),
            pytest.param(
                NOW - SYNC_COOLDOWN,
                False,
                id="at-exact-cooldown-boundary",
            ),
            pytest.param(
                NOW - SYNC_COOLDOWN - timedelta(seconds=1),
                False,
                id="past-cooldown",
            ),
            pytest.param(
                (NOW - timedelta(minutes=30)).replace(tzinfo=None),
                True,
                id="naive-within-cooldown",
            ),
            pytest.param(
                (NOW - SYNC_COOLDOWN).replace(tzinfo=None),
                False,
                id="naive-at-exact-cooldown-boundary",
            ),
            pytest.param(
                (NOW - timedelta(hours=2)).replace(tzinfo=None),
                False,
                id="naive-past-cooldown",
            ),
            pytest.param(
                (NOW - timedelta(minutes=30)).astimezone(MINUS_FIVE),
                True,
                id="non-utc-aware-within-cooldown",
            ),
        ],
    )
    def test_started_recently(self, started_at, expected):
        assert started_recently(started_at, NOW) is expected


class TestShouldStartOnConsent:
    @pytest.mark.parametrize(
        "already_accepted, started_at, expected",
        [
            pytest.param(False, None, True, id="first-consent-never-imported"),
            pytest.param(
                False,
                NOW - timedelta(minutes=30),
                False,
                id="reconsent-within-cooldown",
            ),
            pytest.param(
                False,
                NOW - SYNC_COOLDOWN + timedelta(seconds=1),
                False,
                id="reconsent-just-inside-cooldown",
            ),
            pytest.param(
                False,
                NOW - SYNC_COOLDOWN,
                True,
                id="reconsent-at-exact-cooldown-boundary",
            ),
            pytest.param(
                False,
                NOW - timedelta(hours=2),
                True,
                id="reconsent-after-cooldown",
            ),
            pytest.param(
                False,
                (NOW - timedelta(minutes=10)).replace(tzinfo=None),
                False,
                id="reconsent-naive-within-cooldown",
            ),
            pytest.param(
                False,
                (NOW - timedelta(hours=2)).replace(tzinfo=None),
                True,
                id="reconsent-naive-after-cooldown",
            ),
            pytest.param(True, None, False, id="already-accepted-missing-started_at"),
            pytest.param(
                True,
                NOW - timedelta(days=1),
                False,
                id="already-accepted-past-cooldown",
            ),
            pytest.param(
                True,
                NOW - timedelta(minutes=5),
                False,
                id="already-accepted-within-cooldown",
            ),
        ],
    )
    def test_should_start_on_consent(self, already_accepted, started_at, expected):
        assert should_start_on_consent(already_accepted, started_at, NOW) is expected


class TestStartImport:
    def test_stamps_importing_status_and_timestamp(self):
        user = types.SimpleNamespace(
            pool_import_status=None,
            pool_import_started_at=None,
        )

        start_import(user, NOW)

        assert user.pool_import_status == "importing"
        assert user.pool_import_started_at == NOW
