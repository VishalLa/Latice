from __future__ import annotations

import logging
from io import BytesIO

import pytest


@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("flask_jwt_extended")
    for name, value in {
        "REDIS_URL": "redis://127.0.0.1:6379/0",
        "SECRET_KEY": "s" * 40,
        "JWT_SECRET_KEY": "j" * 40,
        "DEBUG": "true",
        "STORAGE_DIR": str(tmp_path / "storage"),
        "RATELIMIT_REDIS_URL": "memory://",
        "RATELIMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(name, value)

    from app.shared.settings import get_settings, rate_limit_settings
    from app import scan_session
    import app.shared.storage as storage

    get_settings.cache_clear()
    rate_limit_settings.cache_clear()
    monkeypatch.setattr(storage, "storage_dir", lambda: tmp_path / "storage")

    from app import create_app
    from api.v1 import bill_scan_api
    from flask_jwt_extended import create_access_token

    state = {}
    resolved = []
    scanned = []

    class FakeRunBill:
        def resolve_bill_business(self, **kwargs):
            resolved.append(kwargs)
            return {
                "ok": True,
                "gstin": "27ABCDE1234F1Z5",
                "business_profile_id": "profile-1",
            }

    class FakeScanBill:
        def process_stored_bills(self, *, uploads, **kwargs):
            staged = []
            for upload in uploads:
                path = storage.resolve(upload["file_ref"])
                staged.append((upload, path.read_bytes()))
                path.unlink()
            scanned.append((staged, kwargs))
            return {
                "accepted": [{
                    "filename": "invoice.png",
                    "bill_id": "bill-1",
                    "task_id": "bill-1",
                    "status_url": "/api/pipeline/bills/bill-1/status",
                }],
                "rejected": [],
            }

    def create_session(owner_ctx, direction, business_profile_id):
        state["session"] = {
            "owner_ctx": dict(owner_ctx),
            "direction": direction,
            "business_profile_id": business_profile_id,
            "status": "waiting",
        }
        return "session_12345678901234567890", "one-time-secret"

    def load_session(session_id):
        if session_id != "session_12345678901234567890" or "session" not in state:
            return None
        return dict(state["session"])

    def verify_session(session_id, token):
        if token != "one-time-secret":
            return None
        return load_session(session_id)

    def claim_upload(session_id, token):
        session = verify_session(session_id, token)
        if not session or session["status"] not in {"waiting", "rejected"}:
            return None
        state["session"]["status"] = "processing"
        return dict(state["session"])

    def finish_upload(session_id, *, status, result):
        if session_id != "session_12345678901234567890":
            return False
        state["session"]["status"] = status
        state["session"]["result"] = result
        return True

    def close_session(_session_id):
        state.clear()
        return True

    monkeypatch.setattr(bill_scan_api, "_get_run_bill", lambda: FakeRunBill())
    monkeypatch.setattr(bill_scan_api, "_get_scan_bill", lambda: FakeScanBill())
    monkeypatch.setattr(scan_session, "create", create_session)
    monkeypatch.setattr(scan_session, "load", load_session)
    monkeypatch.setattr(scan_session, "verify", verify_session)
    monkeypatch.setattr(scan_session, "claim_upload", claim_upload)
    monkeypatch.setattr(scan_session, "finish_upload", finish_upload)
    monkeypatch.setattr(scan_session, "ttl", lambda _session_id: 17)
    monkeypatch.setattr(scan_session, "close", close_session)

    flask_app = create_app()
    flask_app.config.update(TESTING=True)
    with flask_app.app_context():
        owner_token = create_access_token(identity="owner-1")
        other_token = create_access_token(identity="owner-2")

    class Api:
        pass

    result = Api()
    result.client = flask_app.test_client()
    result.owner_headers = {"Authorization": f"Bearer {owner_token}"}
    result.other_headers = {"Authorization": f"Bearer {other_token}"}
    result.resolved = resolved
    result.scanned = scanned
    yield result

    get_settings.cache_clear()
    rate_limit_settings.cache_clear()


def test_scan_session_creation_upload_status_and_revocation(api):
    response = api.client.post(
        "/api/bill-scan/sessions",
        headers=api.owner_headers,
        json={
            "direction": "output",
            "business_profile_id": "profile-1",
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["expires_in_seconds"] == 30 * 60
    assert payload["mobile_path"].endswith("#token=one-time-secret")
    assert api.resolved == [{
        "user_id": "owner-1",
        "gstin": None,
        "business_profile_id": "profile-1",
    }]

    upload_response = api.client.post(
        payload["upload_url"],
        headers={"X-Scan-Token": "one-time-secret"},
        data={"files": (BytesIO(b"image"), "invoice.png")},
        content_type="multipart/form-data",
    )

    assert upload_response.status_code == 202
    assert upload_response.get_json()["accepted"][0]["bill_id"] == "bill-1"
    assert api.scanned[0][1] == {
        "user_id": "owner-1",
        "direction": "output",
        "business_gstin": "27ABCDE1234F1Z5",
        "business_profile_id": "profile-1",
    }
    replay_response = api.client.post(
        payload["upload_url"],
        headers={"X-Scan-Token": "one-time-secret"},
        data={"files": (BytesIO(b"image"), "invoice.png")},
        content_type="multipart/form-data",
    )
    assert replay_response.status_code == 409
    assert len(api.scanned) == 1

    status_response = api.client.get(
        payload["status_url"],
        headers=api.owner_headers,
    )
    assert status_response.status_code == 200
    assert status_response.get_json()["status"] == "uploaded"
    assert api.client.get(
        payload["status_url"],
        headers=api.other_headers,
    ).status_code == 404

    close_response = api.client.delete(
        payload["status_url"],
        headers=api.owner_headers,
    )
    assert close_response.status_code == 200


def test_scan_upload_requires_token_and_creation_requires_auth(api):
    assert api.client.post(
        "/api/bill-scan/sessions",
        json={"direction": "input"},
    ).status_code == 401
    assert api.client.post(
        "/api/bill-scan/sessions",
        headers=api.owner_headers,
        json={"direction": "sideways"},
    ).status_code == 400

    create_response = api.client.post(
        "/api/bill-scan/sessions",
        headers=api.owner_headers,
        json={"direction": "input"},
    )
    upload_response = api.client.post(
        create_response.get_json()["upload_url"],
        headers={"X-Scan-Token": "invalid-token"},
        data={"files": (BytesIO(b"image"), "invoice.png")},
        content_type="multipart/form-data",
    )

    assert upload_response.status_code == 401
    assert api.scanned == []


def test_api_decorator_logs_the_operation_once(api, caplog):
    caplog.set_level(logging.INFO, logger="api.helper")

    response = api.client.post(
        "/api/bill-scan/sessions",
        headers=api.owner_headers,
        json={"direction": "input"},
    )

    assert response.status_code == 201
    records = [
        record.getMessage()
        for record in caplog.records
        if record.name == "api.helper"
    ]
    assert records == ["API operation POST bill_scan_api.create_scan_session"]
