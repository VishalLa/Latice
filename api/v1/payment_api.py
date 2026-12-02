from __future__ import annotations

from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request

from service.client import ServiceClient

from .._scope import scoped_user_id
from ..helper import api_decrator, _respond, _iso, _body

app = Blueprint("payment_api", __name__)

_pay: Optional[ServiceClient] = None
def _payment_service() -> ServiceClient:
    global _pay
    if _pay is None:
        _pay = ServiceClient("payment")
    return _pay


@app.route("", methods=["GET"])
@api_decrator("normal")
def list_payments():
    return _respond(
        _payment_service().list_payments(
            user_id=scoped_user_id()[0],
            bill_id=request.args.get("bill_id"),
        )
    )


@app.route("/<payment_id>", methods=["DELETE"])
@api_decrator("normal")
def delete_payment(payment_id: str):
    return _respond(
        _payment_service().delete_payment(
            user_id=scoped_user_id()[0], 
            payment_id=payment_id
        )
    )


@app.route("/suggest", methods=["GET"])
@api_decrator("normal")
def suggest():
    date_from, error = _iso("date_from")
    if error:
        return error
    
    date_to, error = _iso("date_to")
    if error:
        return error
    
    return _respond(
        _payment_service().suggest(
            user_id=scoped_user_id()[0],
            date_from=date_from,
            date_to=date_to,
        )
    )


@app.route("/confirm", methods=["POST"])
@api_decrator("normal")
def confirm():
    """
    Confirm suggested bill links: {"links": [{"bill_id", "amount", "paid_date"}]}
    """
    body = _body()
    if body is None or not isinstance(body.get("links"), list):
        return jsonify({
            "ok": False, 
            "error": "links must be a list."
        }), 400
        
    return _respond(
        _payment_service().confirm(
            user_id=scoped_user_id()[0], 
            links=body["links"]
        ),
        success=201,
    )


@app.route("/manual", methods=["POST"])
@api_decrator("normal")
def manual():
    body = _body()
    if body is None:
        return jsonify({
            "ok": False, 
            "error": "A JSON object body is required."
        }), 400
        
    missing = [
        name
        for name in ("bill_id", "amount", "paid_date")
        if body.get(name) in (None, "")
    ]
    if missing:
        return jsonify({
            "ok": False, 
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400
        
    return _respond(
        _payment_service().record_manual(
            user_id=scoped_user_id()[0],
            bill_id=body["bill_id"],
            amount=body["amount"],
            paid_date=body["paid_date"],
            note=str(body.get("note", "")),
        ),
        success=201,
    )


@app.route("/auto-link", methods=["POST"])
@api_decrator("normal")
def auto_link():
    body = _body()
    if body is None:
        return jsonify({
            "ok": False, 
            "error": "A JSON object body is required."
        }), 400
        
    return _respond(
        _payment_service().auto_link(
            user_id=scoped_user_id()[0],
            date_from=body.get("date_from"),
            date_to=body.get("date_to"),
        ),
        success=201,
    )
