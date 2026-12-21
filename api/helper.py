import logging
from functools import wraps
from typing import Any, Dict, Optional

from flask import jsonify, request
from flask_jwt_extended import jwt_required

from app.rate_limit import rate_limit

logger = logging.getLogger(__name__)

_STATUS = {
    "validation": 400, 
    "forbidden": 403, 
    "not_found": 404, 
    "conflict": 409
}


def _respond(result: Dict[str, Any], success: int = 200):
    if result.get("ok"):
        return jsonify(result), success

    return jsonify(result), _STATUS.get(result.get("code", ""), 400)

def _json_body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None
    return body


def _body() -> Optional[Dict[str, Any]]:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _bad_body():
    return jsonify({
        "ok": False, 
        "error": "A JSON object body is required."
    }), 400


def _iso(name: str):
    value = request.args.get(name)
    if value is None:
        return None, None
    try:
        from datetime import date
        date.fromisoformat(value)
        return value, None
    except ValueError:
        return None, (jsonify({
            "ok": False, 
            "error": f"{name} must be an ISO date (YYYY-MM-DD)."
        }), 400)


def api_decrator(tier: str):
    def decorator(fn):
        @wraps(fn)
        def log_operation(*args, **kwargs):
            logger.info(
                "API operation %s %s",
                request.method,
                request.endpoint or fn.__name__,
            )
            return fn(*args, **kwargs)

        if tier != "auth":
            log_operation = jwt_required()(log_operation)
        return rate_limit(tier)(log_operation)
    return decorator
