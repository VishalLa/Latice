from __future__ import annotations

from typing import Optional, Tuple

from flask import Blueprint, jsonify, request
from service.client import ServiceClient

from ..helper import api_decrator
from .._scope import scoped_user_id

app = Blueprint("bills_api", __name__)

_run_bill: Optional[ServiceClient] = None
_user_service: Optional[ServiceClient] = None

def _get_service() -> Tuple[ServiceClient, ServiceClient]:
    global _run_bill, _user_service
    if _run_bill is None:
        _run_bill = ServiceClient("run_bill")
        
    if _user_service is None:
        _user_service = ServiceClient("user")
        
    return _run_bill, _user_service


@app.route("", methods=["GET"])
@api_decrator("normal")
def list_bills():
    direction = request.args.get("direction")
    gstin = request.args.get("gstin")
    if direction and direction not in {"input", "output"}:
        return jsonify({
            "ok": False,
            "error": "direction must be input or output",
        }), 400

    return jsonify(_get_service()[0].list_bills(
        user_id=scoped_user_id()[0],
        status=request.args.get("status"),
        direction=direction
    )), 200


@app.route("/list_gstin", methods=["GET"])
@api_decrator("normal")
def list_gstin():
    return jsonify(_get_service()[1].list_business_gstins(
        user_id=scoped_user_id()[0]
    )), 200
