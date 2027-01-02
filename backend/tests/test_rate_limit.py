"""Unit tests for rate_limit._rate_limit_key, _build_limiter and count_ai_curation_attempt."""

from __future__ import annotations

import logging
import os
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("TOKEN_ENC_KEY", "test-secret-key-for-unit-tests-32b")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests!!")

import jwt
from fastapi import FastAPI
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage, RedisStorage
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from backend.config import Settings
from backend.duel_smoke import mint_session_jwt
from backend.rate_limit import (
    HEALTH_PATH,
    _build_limiter,
    _rate_limit_key,
    count_ai_curation_attempt,
    empty_suggestions_recent,
    limiter,
    record_empty_suggestions,
)
from backend.utils.cookies import COOKIE_NAME, cookie_name

_TEST_SECRET = "test-secret-key-for-unit-tests!!"
_SMOKE_KEY = "smoke-session-key-for-unit-tests"
_SMOKE_USER_ID = "550e8400-e29b-41d4-a716-446655440000"


def _make_settings(*, secure: bool = False, smoke: bool = False) -> Settings:
    extra = (
        {"SMOKE_SESSION_KEY": _SMOKE_KEY, "SMOKE_USER_ID": _SMOKE_USER_ID}
        if smoke
        else {}
    )
    return Settings(
        SECRET_KEY=_TEST_SECRET,
        DATABASE_URL="postgresql+asyncpg://localhost/test",
        SECURE_COOKIES=secure,
        **extra,
    )


def _make_request(cookie_value=None, client_ip="1.2.3.4", secure=False, headers=None):
    request = MagicMock()
    request.cookies = (
        {cookie_name(COOKIE_NAME, secure): cookie_value} if cookie_value else {}
    )
    request.headers = headers or {}
    request.client.host = client_ip
    return request


def _make_valid_token(
    sub: str | None = "user-123",
    secret: str = _TEST_SECRET,
    **overrides,
) -> str:
    now = time.time()
    payload: dict = {
        "iss": "filmduel",
        "aud": "filmduel",
        "iat": now,
        "exp": now + 3600,
    }
    if sub is not None:
        payload["sub"] = sub
    payload.update(overrides)
    return jwt.encode(payload, secret, algorithm="HS256")


def test_rate_limit_key_authenticated_user_returns_user_key():
    """Valid JWT cookie should return user:{sub} key."""
    token = _make_valid_token("user-123")
    request = _make_request(cookie_value=token)
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "user:user-123"


def test_rate_limit_key_invalid_jwt_falls_back_to_ip():
    """Malformed JWT cookie should fall back to IP-based key."""
    request = _make_request(cookie_value="not-a-jwt", client_ip="10.0.0.1")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:10.0.0.1"


def test_rate_limit_key_secure_reads_host_prefixed_cookie():
    """With Secure cookies on, the JWT lives under __Host-filmduel_session."""
    token = _make_valid_token("user-123")
    request = _make_request(cookie_value=token, secure=True)
    with patch("backend.rate_limit.get_settings", return_value=_make_settings(secure=True)):
        key = _rate_limit_key(request)
    assert key == "user:user-123"


def test_rate_limit_key_secure_ignores_unprefixed_cookie():
    """With Secure cookies on, a bare-named session cookie does not key by user."""
    token = _make_valid_token("user-123")
    request = _make_request(cookie_value=token, client_ip="9.9.9.9", secure=False)
    with patch("backend.rate_limit.get_settings", return_value=_make_settings(secure=True)):
        key = _rate_limit_key(request)
    assert key == "ip:9.9.9.9"


def test_rate_limit_key_no_cookie_falls_back_to_ip():
    """Missing session cookie should use IP-based key."""
    request = _make_request(cookie_value=None, client_ip="192.168.1.1")
    key = _rate_limit_key(request)
    assert key == "ip:192.168.1.1"


def test_rate_limit_key_jwt_missing_sub_falls_back_to_ip():
    """JWT without 'sub' claim should fall back to IP."""
    token = _make_valid_token(sub=None)
    request = _make_request(cookie_value=token, client_ip="5.5.5.5")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:5.5.5.5"


def test_rate_limit_key_expired_jwt_falls_back_to_ip():
    """Expired JWT should fall back to IP-based key."""
    token = _make_valid_token("user-abc", exp=time.time() - 3600)
    request = _make_request(cookie_value=token, client_ip="7.7.7.7")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:7.7.7.7"


def test_rate_limit_key_smoke_token_returns_smoke_user_key():
    """A smoke-session token gets the smoke user's bucket, matching decode_session_jwt."""
    token = mint_session_jwt(_SMOKE_USER_ID, _SMOKE_KEY)
    request = _make_request(cookie_value=token, client_ip="8.8.8.8")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings(smoke=True)):
        key = _rate_limit_key(request)
    assert key == f"user:{_SMOKE_USER_ID}"


def test_rate_limit_key_smoke_token_for_other_user_falls_back_to_ip():
    """SMOKE_SESSION_KEY is valid for SMOKE_USER_ID only."""
    other_user = "11111111-2222-3333-4444-555555555555"
    token = mint_session_jwt(other_user, _SMOKE_KEY)
    request = _make_request(cookie_value=token, client_ip="8.8.8.8")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings(smoke=True)):
        key = _rate_limit_key(request)
    assert key == "ip:8.8.8.8"


def test_rate_limit_key_smoke_token_when_smoke_key_unset_falls_back_to_ip():
    """Smoke-signed token falls back to IP when SMOKE_SESSION_KEY is not configured."""
    token = mint_session_jwt(_SMOKE_USER_ID, _SMOKE_KEY)
    request = _make_request(cookie_value=token, client_ip="8.8.8.8")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings(smoke=False)):
        key = _rate_limit_key(request)
    assert key == "ip:8.8.8.8"


def test_rate_limit_key_wrong_audience_falls_back_to_ip():
    """JWT with the wrong aud claim must fall back to IP."""
    token = _make_valid_token("user-123", aud="other-app")
    request = _make_request(cookie_value=token, client_ip="7.7.7.7")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:7.7.7.7"


def test_rate_limit_key_wrong_issuer_falls_back_to_ip():
    """JWT with the wrong iss claim must fall back to IP."""
    token = _make_valid_token("user-123", iss="other-app")
    request = _make_request(cookie_value=token, client_ip="7.7.7.7")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:7.7.7.7"


def test_rate_limit_key_missing_iat_falls_back_to_ip():
    """JWT missing a required claim (iat) must fall back to IP."""
    token = jwt.encode(
        {
            "sub": "user-123",
            "iss": "filmduel",
            "aud": "filmduel",
            "exp": time.time() + 3600,
        },
        _TEST_SECRET,
        algorithm="HS256",
    )
    request = _make_request(cookie_value=token, client_ip="7.7.7.7")
    with patch("backend.rate_limit.get_settings", return_value=_make_settings()):
        key = _rate_limit_key(request)
    assert key == "ip:7.7.7.7"



def test_rate_limit_key_on_railway_uses_x_real_ip(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    request = _make_request(client_ip="6.6.6.6", headers={"x-real-ip": "203.0.113.9"})
    assert _rate_limit_key(request) == "ip:203.0.113.9"


def test_rate_limit_key_on_railway_without_x_real_ip_uses_unknown_bucket(monkeypatch, caplog):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    request = _make_request(client_ip="6.6.6.6")
    with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
        assert _rate_limit_key(request) == "ip:unknown"
    assert "X-Real-IP" in caplog.text


def test_rate_limit_key_on_railway_ignores_malformed_x_real_ip(monkeypatch, caplog):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    request = _make_request(client_ip="6.6.6.6", headers={"x-real-ip": "not-an-ip"})
    with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
        assert _rate_limit_key(request) == "ip:unknown"
    assert "X-Real-IP" in caplog.text


def test_rate_limit_key_off_railway_ignores_x_real_ip(monkeypatch, caplog):
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    request = _make_request(client_ip="6.6.6.6", headers={"x-real-ip": "203.0.113.9"})
    with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
        assert _rate_limit_key(request) == "ip:6.6.6.6"
    assert "X-Real-IP" not in caplog.text

# Port 1 has nothing listening, so connection refused is immediate and no Redis
# container is needed; RedisStorage construction itself does no network I/O.
_DEAD_REDIS_URI = "redis://127.0.0.1:1/0"


def test_build_limiter_defaults_to_memory_storage():
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=""))
    assert isinstance(lim._storage, MemoryStorage)
    assert lim._in_memory_fallback_enabled is False


def test_build_limiter_uses_redis_storage_with_fallback_and_timeouts():
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=_DEAD_REDIS_URI))
    assert isinstance(lim._storage, RedisStorage)
    assert lim._in_memory_fallback_enabled is True
    assert lim._storage_options == {"socket_connect_timeout": 1, "socket_timeout": 1}


def test_build_limiter_falls_back_to_memory_when_redis_unreachable(caplog):
    """An unreachable Redis must degrade to per-process limiting, not 500s, and say so."""
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=_DEAD_REDIS_URI))
    app = FastAPI()
    app.state.limiter = lim
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/limited")
    @lim.limit("2/minute")
    async def limited(request: Request):
        return {"ok": True}

    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.WARNING, logger="slowapi"):
        statuses = [client.get("/limited").status_code for _ in range(3)]

    assert statuses == [200, 200, 429]
    assert lim._storage_dead is True
    fallback_records = [
        r for r in caplog.records
        if r.name == "slowapi" and "falling back to in-memory storage" in r.getMessage()
    ]
    assert len(fallback_records) == 1
    assert fallback_records[0].levelno == logging.WARNING


def test_spoofed_x_forwarded_for_does_not_reset_anonymous_limit_on_railway(monkeypatch):
    """Under uvicorn's trust-all proxy mode a forged X-Forwarded-For must not mint fresh buckets."""
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=""))
    app = FastAPI()
    app.state.limiter = lim
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/limited")
    @lim.limit("2/minute")
    async def limited(request: Request):
        return {"ok": True}

    client = TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*"))
    statuses = [
        client.get(
            "/limited",
            headers={
                "X-Forwarded-For": f"198.51.100.{i}, 10.0.0.1",
                "X-Real-IP": "203.0.113.9",
            },
        ).status_code
        for i in range(3)
    ]
    assert statuses == [200, 200, 429]

    other = client.get("/limited", headers={"X-Real-IP": "203.0.113.10"})
    assert other.status_code == 200


def test_forged_x_forwarded_for_without_x_real_ip_shares_one_bucket_on_railway(monkeypatch):
    """Without X-Real-IP, a forged X-Forwarded-For must not mint fresh buckets either."""
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=""))
    app = FastAPI()
    app.state.limiter = lim
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/limited")
    @lim.limit("2/minute")
    async def limited(request: Request):
        return {"ok": True}

    client = TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*"))
    statuses = [
        client.get("/limited", headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code
        for i in range(3)
    ]
    assert statuses == [200, 200, 429]


def test_health_without_x_real_ip_shares_one_bucket_without_warning_on_railway(
    monkeypatch, caplog
):
    """The /health warning exemption must not exempt it from the shared unknown bucket."""
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    lim = _build_limiter(SimpleNamespace(RATE_LIMIT_STORAGE_URI=""))
    app = FastAPI()
    app.state.limiter = lim
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get(HEALTH_PATH)
    @lim.limit("2/minute")
    async def health(request: Request):
        return {"status": "ok"}

    client = TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*"))
    with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
        statuses = [
            client.get(HEALTH_PATH, headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code
            for i in range(3)
        ]
    assert statuses == [200, 200, 429]
    assert "X-Real-IP" not in caplog.text


def test_ai_curation_attempt_fails_open_when_storage_unreachable(caplog):
    """A storage error must not block curation: the attempt goes uncounted."""
    with patch.object(limiter.limiter, "hit", side_effect=ConnectionError("redis down")):
        with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
            assert count_ai_curation_attempt(_make_request()) is None
    assert "attempt not counted" in caplog.text


def test_empty_suggestions_record_fails_open_when_storage_unreachable(caplog):
    with patch.object(limiter.limiter, "hit", side_effect=ConnectionError("redis down")):
        with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
            assert record_empty_suggestions(uuid.uuid4(), "movie") is None
    assert "empty attempt not recorded" in caplog.text


def test_empty_suggestions_cooldown_fails_open_when_storage_unreachable(caplog):
    """A storage error must not deny suggestions: the cooldown reads as inactive."""
    with patch.object(limiter.limiter, "test", side_effect=ConnectionError("redis down")):
        with caplog.at_level(logging.WARNING, logger="backend.rate_limit"):
            assert empty_suggestions_recent(uuid.uuid4(), "movie") is False
    assert "not enforced" in caplog.text
