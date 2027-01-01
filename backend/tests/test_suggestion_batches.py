"""Tests for suggestion-batch rules that need no database."""

from datetime import datetime, timedelta, timezone

import pytest

from backend.services.suggestion_batches import is_fresh

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (None, False),
        (NOW, True),
        (NOW - timedelta(hours=24) + timedelta(microseconds=1), True),
        (NOW - timedelta(hours=24), False),
        (NOW - timedelta(hours=25), False),
    ],
)
def test_batch_is_fresh_until_exactly_24_hours_old(latest, expected):
    assert is_fresh(latest, NOW) is expected
