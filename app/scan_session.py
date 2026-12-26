from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import redis

from app.shared.settings import get_settings

_CLAIM_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local session = cjson.decode(raw)
if session.token_hash ~= ARGV[1] then
    return 0
end
if session.status ~= 'waiting' and session.status ~= 'rejected' then
    return 0
end
session.status = 'processing'
local updated = cjson.encode(session)
redis.call('SET', KEYS[1], updated, 'KEEPTTL')
return updated
"""

_FINISH_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local session = cjson.decode(raw)
if session.status ~= 'processing' then
    return 0
end
session.status = ARGV[1]
session.result = cjson.decode(ARGV[2])
local updated = cjson.encode(session)
redis.call('SET', KEYS[1], updated, 'KEEPTTL')
return 1
"""


@lru_cache(maxsize=1)
def _redis_client() -> redis.Redis:
    return redis.Redis.from_url(
        get_settings().REDIS_URL,
        socket_connect_timeout=1,
        socket_timeout=1,
        decode_responses=True,
    )


def _session_key(session_id: str) -> str:
    return f"{get_settings().BILL_SCAN_SESSION_KEY_PREFIX}{session_id}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _without_token_hash(session: dict[str, Any]) -> dict[str, Any]:
    public_session = dict(session)
    public_session.pop("token_hash", None)
    return public_session


def create(
    owner_ctx: Mapping[str, Any],
    direction: str,
    business_profile_id: str | None,
) -> tuple[str, str]:
    """Create a short-lived session and return its ID and QR upload token."""
    if direction not in {"input", "output"}:
        raise ValueError("direction must be 'input' or 'output'")
    if not isinstance(owner_ctx, Mapping) or not owner_ctx:
        raise ValueError("owner_ctx must be a non-empty mapping")

    settings = get_settings()
    session_id = secrets.token_urlsafe(16)
    token = secrets.token_urlsafe(32)
    session = {
        "owner_ctx": dict(owner_ctx),
        "direction": direction,
        "business_profile_id": business_profile_id,
        "token_hash": _token_hash(token),
        "status": "waiting",
    }
    _redis_client().set(
        _session_key(session_id),
        json.dumps(session),
        ex=settings.BILL_SCAN_SESSION_TTL_SECONDS,
    )
    return session_id, token


def load(session_id: str) -> dict[str, Any] | None:
    """Load unexpired session metadata without exposing the token hash."""
    raw = _redis_client().get(_session_key(session_id))
    if raw is None:
        return None

    session = json.loads(raw)
    if not isinstance(session, dict):
        raise ValueError("Stored bill scan session is not a JSON object")
    return _without_token_hash(session)


def verify(session_id: str, token: str | None) -> dict[str, Any] | None:
    """Verify a bearer token without extending the session's Redis TTL."""
    if not token:
        return None

    raw = _redis_client().get(_session_key(session_id))
    if raw is None:
        return None
    session = json.loads(raw)
    if not isinstance(session, dict):
        raise ValueError("Stored bill scan session is not a JSON object")

    stored_hash = session.get("token_hash")
    if not isinstance(stored_hash, str) or not hmac.compare_digest(
        stored_hash, _token_hash(token)
    ):
        return None
    return _without_token_hash(session)


def claim_upload(session_id: str, token: str | None) -> dict[str, Any] | None:
    """Atomically claim a waiting session for one upload request."""
    if not token:
        return None
    updated = _redis_client().eval(
        _CLAIM_SCRIPT,
        1,
        _session_key(session_id),
        _token_hash(token),
    )
    if not updated:
        return None
    session = json.loads(updated)
    if not isinstance(session, dict):
        raise ValueError("Stored bill scan session is not a JSON object")
    return _without_token_hash(session)


def finish_upload(
    session_id: str,
    *,
    status: str,
    result: dict[str, Any],
) -> bool:
    """Record upload results without renewing the QR session's TTL."""
    if status not in {"uploaded", "partial", "rejected", "failed"}:
        raise ValueError("invalid finished scan session status")
    return bool(
        _redis_client().eval(
            _FINISH_SCRIPT,
            1,
            _session_key(session_id),
            status,
            json.dumps(result),
        )
    )


def ttl(session_id: str) -> int:
    """Return remaining session lifetime in seconds (-2 if absent)."""
    return int(_redis_client().ttl(_session_key(session_id)))


def close(session_id: str) -> bool:
    """Revoke a scan session before its TTL expires."""
    return bool(_redis_client().delete(_session_key(session_id)))
