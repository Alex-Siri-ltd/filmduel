"""Shared token utilities: pair tokens and session JWT verification.

A pair token binds the issuing user and the two served movie IDs so that
POST /api/duels only accepts pairs the server offered to that same user. It
expires after PAIR_TOKEN_TTL_SECONDS on that path; GET /api/movies/pair reads
the same token back as an anti-repeat hint, where age does not matter.

Session JWT decoding lives here so both routers/auth.py and rate_limit.py
verify session cookies identically without creating an import cycle.
"""

from __future__ import annotations

import math
import uuid

import jwt

from backend.config import Settings
from backend.services.token_crypto import TokenPurpose, decrypt_token, encrypt_token

# The client prefetches the next pair as soon as one is shown, so a token is
# roughly two deliberations old at submit. 15 minutes covers that while
# bounding how long a served pair can be resubmitted.
PAIR_TOKEN_TTL_SECONDS = 900

JWT_ALGORITHM = "HS256"
JWT_ISSUER = JWT_AUDIENCE = "filmduel"
JWT_REQUIRED_CLAIMS = ["exp", "iat"]
JWT_EXPIRY_HOURS = 72  # 3-day absolute lifetime per issued token


def encode_pair_token(id_a: str, id_b: str, *, user_id: str) -> str:
    return encrypt_token(f"{user_id},{id_a},{id_b}", purpose=TokenPurpose.PAIR)


def decode_pair_token(
    token: str, *, user_id: str, ttl: int | None = PAIR_TOKEN_TTL_SECONDS
) -> set[str] | None:
    """Return the bound movie IDs, or None if the token is invalid, older than
    ``ttl`` seconds (``None`` never expires), or was issued to a different user."""
    try:
        parts = decrypt_token(token, purpose=TokenPurpose.PAIR, ttl=ttl).split(",")
    except Exception:
        return None
    if len(parts) != 3 or parts[0] != user_id:
        return None
    return {parts[1], parts[2]}


def _is_smoke_user(sub: object, settings: Settings) -> bool:
    # The CI secret may spell the UUID in any case; SMOKE_USER_ID is canonical.
    try:
        return uuid.UUID(str(sub)) == uuid.UUID(settings.SMOKE_USER_ID)
    except ValueError:
        return False


def decode_session_jwt(token: str, settings: Settings) -> tuple[dict, bool]:
    """Verify a session JWT signed with SECRET_KEY or, for the smoke user only,
    with SMOKE_SESSION_KEY, so the post-deploy smoke test never holds SECRET_KEY (#794).
    Returns (payload, smoke); smoke marks the second path so admin routes can
    refuse it (#971).
    """
    verify = dict(
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={"require": JWT_REQUIRED_CLAIMS, "verify_iat": True},
    )
    try:
        return jwt.decode(token, settings.SECRET_KEY, **verify), False
    except jwt.InvalidSignatureError:
        if not settings.SMOKE_SESSION_KEY:
            raise
    payload = jwt.decode(token, settings.SMOKE_SESSION_KEY, **verify)
    if not _is_smoke_user(payload.get("sub"), settings):
        raise jwt.InvalidTokenError("smoke session key is valid for the smoke user only")
    _validate_smoke_lifetime(payload)
    return payload, True


def _numeric_claim(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise jwt.InvalidTokenError("invalid timestamp claim")
    try:
        result = float(value)
    except OverflowError as exc:
        raise jwt.InvalidTokenError("invalid timestamp claim") from exc
    if not math.isfinite(result):
        raise jwt.InvalidTokenError("invalid timestamp claim")
    return result


def _validate_smoke_lifetime(payload: dict) -> None:
    """Reject smoke-key tokens whose caller-chosen timestamps exceed policy."""
    exp = _numeric_claim(payload["exp"])
    iat = _numeric_claim(payload["iat"])
    if exp - iat > JWT_EXPIRY_HOURS * 3600:
        raise jwt.InvalidTokenError("smoke token lifetime exceeds limit")
    if "orig_iat" in payload and _numeric_claim(payload["orig_iat"]) != iat:
        raise jwt.InvalidTokenError("smoke token orig_iat must match iat")
