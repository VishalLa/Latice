from __future__ import annotations

import logging
import re
from typing import Any
from uuid import uuid4
from typing import Optional

import redis
from flask import Blueprint, current_app, jsonify, request

from app.rate_limit import rate_limit
from app import scan_session
from app.shared.settings import get_settings
from service.client import ServiceClient
from service.pipeline.bill.scan_pipeline import (
    MAX_SCAN_FILES,
    InvalidScannedBill,
    stage_received_upload,
)

from .._scope import current_scope
from ..helper import api_decrator

logger = logging.getLogger(__name__)
app = Blueprint("bill_scan_api", __name__)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,32}$")
_SCAN_TOKEN_HEADER = "X-Scan-Token"
_run_bill: Optional[ServiceClient] = None
_scan_bill: Optional[ServiceClient] = None


def _get_run_bill() -> ServiceClient:
    global _run_bill
    if _run_bill is None:
        _run_bill = ServiceClient("run_bill")
    return _run_bill

def _get_scan_bill() -> ServiceClient:
    global _scan_bill
    if _scan_bill is None:
        _scan_bill = ServiceClient("scan_bill")
    return _scan_bill


def _valid_session_id(session_id: str) -> bool:
    return bool(_SESSION_ID_RE.fullmatch(session_id))


def _session_owner_matches(
    session: dict[str, Any],
    current: dict[str, Any],
) -> bool:
    owner = session.get("owner_ctx")
    if not isinstance(owner, dict):
        return False
    return all(
        owner.get(key) == current.get(key)
        for key in ("actor_user_id", "user_id", "client_id")
    )


def _unavailable():
    current_app.logger.exception("Redis unavailable for bill scan session request")
    return jsonify({
        "ok": False,
        "error": "Bill scanning is temporarily unavailable.",
    }), 503


@app.route("/sessions", methods=["POST"])
@api_decrator("heavy")
def create_scan_session():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({
            "ok": False, 
            "error": "A JSON request body is required."
        }), 400

    direction = str(body.get("direction", "input")).lower()
    if direction not in {"input", "output"}:
        return jsonify({
            "ok": False,
            "error": "direction must be input or output.",
        }), 400

    profile_id = body.get("business_profile_id")
    gstin = body.get("gstin")
    if profile_id is not None and not isinstance(profile_id, str):
        return jsonify({
            "ok": False,
            "error": "business_profile_id must be a string.",
        }), 400
    if gstin is not None and not isinstance(gstin, str):
        return jsonify({
            "ok": False, 
            "error": "gstin must be a string."
        }), 400

    scope = current_scope("prepare")
    if scope.get("role") == "test":
        return jsonify({
            "ok": False,
            "error": "Test accounts cannot process bills.",
        }), 403

    business = _get_run_bill().resolve_bill_business(
        user_id=scope["user_id"],
        gstin=gstin,
        business_profile_id=profile_id,
    )
    if not business.get("ok"):
        return jsonify({
            "ok": False,
            "error": business.get("error", "Invalid business selection."),
        }), 400

    owner_ctx = {
        "actor_user_id": scope["actor_user_id"],
        "user_id": scope["user_id"],
        "client_id": scope["client_id"],
        "firm_id": scope.get("firm_id"),
        "role": scope.get("role"),
        "business_gstin": business["gstin"],
    }

    try:
        session_id, token = scan_session.create(
            owner_ctx=owner_ctx,
            direction=direction,
            business_profile_id=business["business_profile_id"],
        )
    except redis.RedisError:
        return _unavailable()

    return jsonify({
        "ok": True,
        "session_id": session_id,
        "direction": direction,
        "business_profile_id": business["business_profile_id"],
        "expires_in_seconds": get_settings().BILL_SCAN_SESSION_TTL_SECONDS,
        "mobile_path": f"/bills/scan/{session_id}#token={token}",
        "upload_url": f"/api/bill-scan/sessions/{session_id}/bills",
        "status_url": f"/api/bill-scan/sessions/{session_id}",
    }), 201


@app.route("/sessions/<session_id>/bills", methods=["POST"])
@rate_limit("heavy")
def upload_scanned_bills(session_id: str):
    if not _valid_session_id(session_id):
        return jsonify({
            "ok": False, 
            "error": "Scan session not found."
        }), 404

    uploaded_files = request.files.getlist("files")
    if not uploaded_files:
        uploaded_files = request.files.getlist("file")
    if not uploaded_files:
        return jsonify({
            "ok": False,
            "error": "At least one scanned bill file is required.",
        }), 400
    if len(uploaded_files) > MAX_SCAN_FILES:
        return jsonify({
            "ok": False,
            "error": f"A scan session can upload at most {MAX_SCAN_FILES} bills.",
        }), 400

    token = request.headers.get(_SCAN_TOKEN_HEADER)
    if not token:
        return jsonify({
            "ok": False, 
            "error": "Scan token is required."
        }), 401

    try:
        if scan_session.load(session_id) is None:
            return jsonify({
                "ok": False,
                "error": "Scan session expired. Create a new QR code.",
            }), 410
        if scan_session.verify(session_id, token) is None:
            return jsonify({
                "ok": False, 
                "error": "Invalid scan token."
            }), 401
        session = scan_session.claim_upload(session_id, token)
    except redis.RedisError:
        return _unavailable()

    if session is None:
        try:
            expired = scan_session.load(session_id) is None
        except redis.RedisError:
            return _unavailable()
        if expired:
            return jsonify({
                "ok": False,
                "error": "Scan session expired. Create a new QR code.",
            }), 410
        return jsonify({
            "ok": False,
            "error": "This scan session is already processing or has been used.",
        }), 409

    owner_ctx = session.get("owner_ctx")
    if not isinstance(owner_ctx, dict):
        return jsonify({
            "ok": False,
            "error": "Scan session context is invalid.",
        }), 410

    staged_uploads = []
    rejected = []
    for uploaded_file in uploaded_files:
        file_ref = f"bill-scan-inbox/{session_id}/{uuid4().hex}"
        try:
            stage_received_upload(uploaded_file, file_ref)
        except InvalidScannedBill as exc:
            rejected.append({
                "filename": uploaded_file.filename or "",
                "error": str(exc),
            })
            continue
        staged_uploads.append({
            "file_ref": file_ref,
            "filename": uploaded_file.filename or "",
        })

    try:
        if staged_uploads:
            result = _get_scan_bill().process_stored_bills(
                uploads=staged_uploads,
                user_id=owner_ctx["user_id"],
                direction=session["direction"],
                business_gstin=owner_ctx.get("business_gstin"),
                business_profile_id=session.get("business_profile_id"),
            )
        else:
            result = {"accepted": [], "rejected": []}
    except ValueError as exc:
        try:
            scan_session.finish_upload(
                session_id,
                status="failed",
                result={"error": str(exc)},
            )
        except redis.RedisError:
            logger.exception("Could not update failed bill scan session")
        return jsonify({
            "ok": False, 
            "error": str(exc)
        }), 400

    result["rejected"] = rejected + result["rejected"]
    accepted = result["accepted"]
    rejected = result["rejected"]
    status = (
        "uploaded" if accepted and not rejected
        else "partial" if accepted
        else "rejected"
    )
    try:
        status_recorded = scan_session.finish_upload(
            session_id,
            status=status,
            result=result,
        )
    except redis.RedisError:
        logger.exception("Scanned bills were queued but scan status could not be saved")
        status_recorded = False

    response_status = 202 if accepted else 400
    return jsonify({
        "ok": bool(accepted),
        "session_status_recorded": status_recorded,
        **result,
    }), response_status


@app.route("/sessions/<session_id>", methods=["GET"])
@api_decrator("poll")
def get_scan_session(session_id: str):
    if not _valid_session_id(session_id):
        return jsonify({
            "ok": False, 
            "error": "Scan session not found."
        }), 404

    scope = current_scope("prepare")
    try:
        session = scan_session.load(session_id)
        remaining_ttl = scan_session.ttl(session_id)
    except redis.RedisError:
        return _unavailable()

    if session is None or not _session_owner_matches(session, scope):
        return jsonify({
            "ok": False, 
            "error": "Scan session not found."
        }), 404

    return jsonify({
        "ok": True,
        "session_id": session_id,
        "status": session.get("status", "waiting"),
        "result": session.get("result"),
        "expires_in_seconds": max(remaining_ttl, 0),
    }), 200


@app.route("/sessions/<session_id>", methods=["DELETE"])
@api_decrator("heavy")
def close_scan_session(session_id: str):
    if not _valid_session_id(session_id):
        return jsonify({
            "ok": False, 
            "error": "Scan session not found."
        }), 404

    scope = current_scope("prepare")
    try:
        session = scan_session.load(session_id)
        if session is None or not _session_owner_matches(session, scope):
            return jsonify({
                "ok": False, 
                "error": "Scan session not found."
            }), 404
        if not scan_session.close(session_id):
            return jsonify({
                "ok": False, 
                "error": "Scan session not found."
            }), 404
    except redis.RedisError:
        return _unavailable()

    return jsonify({
        "ok": True, 
        "session_id": session_id, 
        "status": "closed"
    }), 200
