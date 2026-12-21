import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import redis

from app.shared.settings import get_settings

SCAN_SESSION_TTL_SECONDS = 30
_KEY_PREFIX = "lattic:bill_scan:session:"


@lru_cache(maxsize=1)
def _redis_client() -> redis.Redis:
    return redis.Redis.from_url(
        get_settings().REDIS_URL,
        socket_connect_timeout=1,
        socket_timeout=1,
        decode_responses=True,
    )


def _session_key(session_id: str) -> str:
    return f"{_KEY_PREFIX}{session_id}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create(
    owner_ctx: Mapping[str, Any],
    direction: str,
    business_profile_id: str | None,
) -> tuple[str, str]:
    """Create a QR scan session whose Redis key expires after exactly 30 seconds."""
    if direction not in {"input", "output"}:
        raise ValueError("direction must be 'input' or 'output'")
    if not isinstance(owner_ctx, Mapping) or not owner_ctx:
        raise ValueError("owner_ctx must be a non-empty mapping")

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
        ex=SCAN_SESSION_TTL_SECONDS,
    )
    return session_id, token


def load(session_id: str) -> dict[str, Any] | None:
    """Load session metadata without exposing its stored token hash."""
    raw = _redis_client().get(_session_key(session_id))
    if raw is None:
        return None

    session = json.loads(raw)
    if not isinstance(session, dict):
        raise ValueError("Stored bill scan session is not a JSON object")
    session.pop("token_hash", None)
    return session


def verify(session_id: str, token: str | None) -> dict[str, Any] | None:
    """Return session metadata when the unexpired upload token is valid."""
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

    session.pop("token_hash", None)
    return session


def close(session_id: str) -> bool:
    """Revoke a scan session before its TTL expires."""
    return bool(_redis_client().delete(_session_key(session_id)))
