from __future__ import annotations

from typing import Optional

from flask import Blueprint, request, jsonify

from service.client import ServiceClient

from .._scope import scoped_user_id, ensure_period_open
from ..helper import api_decrator, _respond

app = Blueprint("itc_api", __name__)

_itc: Optional[ServiceClient] = None
def _itc_service() -> ServiceClient:
    global _itc
    if _itc is None:
        _itc = ServiceClient("itc")
    return _itc


@app.route("/summary", methods=["GET"])
@api_decrator("normal")
def ledger_summary():
    return _respond(
        result=_itc_service().ledger_summary(user_id=scoped_user_id()[0])
    )
    
    
@app.route("/periods", methods=["GET"])
@api_decrator("normal")
def list_periods():
    return _respond(
        result=_itc_service().list_periods(user_id=scoped_user_id()[0])
    )
    

@app.route("/periods/<period_label>", methods=["GET"])
@api_decrator("normal")
def get_period(period_label: str):
    return _respond(
        result=_itc_service().get_period(
            user_id=scoped_user_id()[0], 
            period_label=period_label
        )
    )


@app.route("/periods/<period_label>", methods=["DELETE"])
@api_decrator("normal")
def uncommit_period(period_label: str):
    user_id = scoped_user_id()[0]
    ensure_period_open(
        kind="gstr3b", 
        period_label=period_label
    )
    return _respond(
        _itc_service().uncommit_period(
            user_id=user_id,
            period_label=period_label
        )
    )


@app.route("/invoices", methods=["GET"])
@api_decrator("normal")
def list_invoices():
    return _respond(
        _itc_service().list_invoices(
            user_id=scoped_user_id()[0], 
            state=request.args.get("state")
        )
    )


@app.route("/invoices/reset", methods=["POST"])
@api_decrator("normal")
def reset_invoice():
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("key"), str) or not body["key"]:
        return jsonify({
            "ok": False, 
            "error": "key is required."
        }), 400
    
    return _respond(
        _itc_service().reset_invoice(
            user_id=scoped_user_id()[0], 
            key=body["key"]
        )
    )


@app.route("/events", methods=["GET"])
@api_decrator("normal")
def list_events():
    try:
        limit = int(request.args.get("limit", 500))
    except ValueError:
        return jsonify({
            "ok": False, 
            "error": "limit must be a number."
        }), 400
    
    return _respond(
        _itc_service().list_events(
            user_id=scoped_user_id()[0], 
            period_label=request.args.get("period"), 
            key=request.args.get("key"), 
            limit=limit
        )
    )

