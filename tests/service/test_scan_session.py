import json

import pytest

from service import scan_session


class FakeRedis:
    def __init__(self):
        self.now = 0
        self.values = {}

    def set(self, key, value, *, ex):
        self.values[key] = (value, self.now + ex)

    def get(self, key):
        entry = self.values.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if self.now >= expires_at:
            del self.values[key]
            return None
        return value

    def ttl(self, key):
        entry = self.values.get(key)
        if entry is None:
            return -2
        return max(0, entry[1] - self.now)

    def delete(self, key):
        return int(self.values.pop(key, None) is not None)


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(scan_session, "_redis_client", lambda: client)
    return client


def test_create_stores_token_hash_with_fixed_30_second_ttl(fake_redis):
    session_id, token = scan_session.create(
        owner_ctx={"user_id": "user-1", "client_id": None},
        direction="input",
        business_profile_id="profile-1",
    )

    key = f"{scan_session._KEY_PREFIX}{session_id}"
    stored = json.loads(fake_redis.get(key))
    assert fake_redis.ttl(key) == 30
    assert token not in stored.values()
    assert stored["token_hash"] != token
    assert stored["direction"] == "input"
    assert stored["business_profile_id"] == "profile-1"
    assert scan_session.load(session_id) == {
        "owner_ctx": {"user_id": "user-1", "client_id": None},
        "direction": "input",
        "business_profile_id": "profile-1",
        "status": "waiting",
    }


def test_verify_requires_correct_token_and_does_not_extend_ttl(fake_redis):
    session_id, token = scan_session.create(
        owner_ctx={"user_id": "user-1"},
        direction="output",
        business_profile_id=None,
    )
    key = f"{scan_session._KEY_PREFIX}{session_id}"
    fake_redis.now += 12

    assert scan_session.verify(session_id, "incorrect-token") is None
    verified = scan_session.verify(session_id, token)
    assert verified["owner_ctx"] == {"user_id": "user-1"}
    assert "token_hash" not in verified
    assert fake_redis.ttl(key) == 18


def test_session_expires_after_30_seconds(fake_redis):
    session_id, token = scan_session.create(
        owner_ctx={"user_id": "user-1"},
        direction="input",
        business_profile_id=None,
    )
    fake_redis.now += scan_session.SCAN_SESSION_TTL_SECONDS

    assert scan_session.load(session_id) is None
    assert scan_session.verify(session_id, token) is None


def test_close_revokes_session(fake_redis):
    session_id, token = scan_session.create(
        owner_ctx={"user_id": "user-1"},
        direction="input",
        business_profile_id=None,
    )

    assert scan_session.close(session_id)
    assert not scan_session.close(session_id)
    assert scan_session.verify(session_id, token) is None


def test_create_rejects_invalid_direction(fake_redis):
    with pytest.raises(ValueError, match="direction"):
        scan_session.create(
            owner_ctx={"user_id": "user-1"},
            direction="sideways",
            business_profile_id=None,
        )
