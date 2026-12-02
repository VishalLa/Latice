from __future__ import annotations

from typing import Optional

from flask import Blueprint, jsonify, request
from service.client import ServiceClient

from ..helper import api_decrator
from .._scope import scoped_user_id

app = Blueprint("bills_api", __name__)

_run_bill: Optional[ServiceClient] = None


def _get_run_bill() -> ServiceClient:
    global _run_bill
    if _run_bill is None:
        _run_bill = ServiceClient("run_bill")
    return _run_bill


@app.route("", methods=["GET"])
@api_decrator("normal")
def list_bills():
    direction = request.args.get("direction")
    if direction and direction not in {"input", "output"}:
        return jsonify({
            "ok": False,
            "error": "direction must be input or output",
        }), 400

    return jsonify(_get_run_bill().list_bills(
        user_id=scoped_user_id()[0],
        status=request.args.get("status"),
        direction=direction,
    )), 200
