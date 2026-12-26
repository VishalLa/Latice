from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity

from service.client import ServiceClient

from ...helper import api_decrator, _respond, _bad_body, _body

app = Blueprint("firm_api", __name__)

_firm: Optional[ServiceClient] = None


def _actor_user_id() -> str:
    """Firm management routes always operate on the authenticated user's firm."""
    return str(get_jwt_identity())


def _firm_service() -> ServiceClient:
    global _firm
    if _firm is None:
        _firm = ServiceClient("firm")
    return _firm


@app.route("", methods=["POST"])
@api_decrator("normal")
def create_firm():
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _firm_service().create_firm(
            user_id=_actor_user_id(),
            name=body.get("name"),
            require_four_eyes=body.get("require_four_eyes", True),
        ),
        success=201,
    )


@app.route("", methods=["GET"])
@api_decrator("normal")
def list_firms():
    return _respond(
        _firm_service().list_firms(user_id=_actor_user_id())
    )


@app.route("/<firm_id>", methods=["PATCH"])
@api_decrator("normal")
def update_firm(firm_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _firm_service().update_firm(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            name=body.get("name"),
            require_four_eyes=body.get("require_four_eyes"),
        )
    )


@app.route("/<firm_id>/members", methods=["GET"])
@api_decrator("normal")
def list_members(firm_id: str):
    return _respond(
        _firm_service().list_members(
            user_id=_actor_user_id(),
            firm_id=firm_id
        )
    )


@app.route("/<firm_id>/members", methods=["POST"])
@api_decrator("normal")
def add_member(firm_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _firm_service().add_member(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            role=body.get("role"),
            member_user_id=body.get("member_user_id"),
            member_email=body.get("member_email"),
        ),
        success=201,
    )


@app.route("/<firm_id>/members/<member_user_id>", methods=["PATCH"])
@api_decrator("normal")
def change_role(firm_id: str, member_user_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _firm_service().change_role(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            member_user_id=member_user_id,
            role=body.get("role"),
        )
    )


@app.route("/<firm_id>/members/<member_user_id>", methods=["DELETE"])
@api_decrator("normal")
def remove_member(firm_id: str, member_user_id: str):
    return _respond(
        _firm_service().remove_member(
            user_id=_actor_user_id(),
            firm_id=firm_id, 
            member_user_id=member_user_id
        )
    )


@app.route("/<firm_id>/clients", methods=["GET"])
@api_decrator("normal")
def list_clients(firm_id: str):
    return _respond(
        _firm_service().list_clients(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            include_archived=request.args.get("include_archived") in ("1", "true"),
        )
    )


@app.route("/<firm_id>/clients", methods=["POST"])
@api_decrator("normal")
def create_client(firm_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    if body.get("profile") is not None and not isinstance(body["profile"], dict):
        return jsonify({
            "ok": False, 
            "error": "profile must be a JSON object."
        }), 400
    
    return _respond(
        _firm_service().create_client(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            display_name=body.get("display_name"),
            profile=body.get("profile"),
        ),
        success=201,
    )


@app.route("/<firm_id>/clients/<client_id>", methods=["PATCH"])
@api_decrator("normal")
def update_client(firm_id: str, client_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _firm_service().update_client(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            client_id=client_id,
            display_name=body.get("display_name"),
            status=body.get("status"),
        )
    )


@app.route("/<firm_id>/clients/<client_id>/assignments", methods=["POST"])
@api_decrator("normal")
def assign_client(firm_id: str, client_id: str):
    body = _body()
    if body is None or not body.get("member_user_id"):
        return jsonify({
            "ok": False, 
            "error": "member_user_id is required."
        }), 400
        
    return _respond(
        _firm_service().assign_client(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            client_id=client_id,
            member_user_id=body["member_user_id"],
        ),
        success=201,
    )


@app.route(
    "/<firm_id>/clients/<client_id>/assignments/<member_user_id>",
    methods=["DELETE"],
)
@api_decrator("normal")
def unassign_client(firm_id: str, client_id: str, member_user_id: str):
    return _respond(
        _firm_service().unassign_client(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            client_id=client_id,
            member_user_id=member_user_id,
        )
    )


@app.route("/<firm_id>/dashboard", methods=["GET"])
@api_decrator("normal")
def dashboard(firm_id: str):
    missing = [
        name
        for name in ("period_label", "period_start", "period_end")
        if not request.args.get(name)
    ]
    if missing:
        return jsonify({
            "ok": False,
            "error": f"Missing query parameters: {', '.join(missing)}"
        }), 400

    for name in ("period_start", "period_end", "as_on"):
        value = request.args.get(name)
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                return jsonify({
                    "ok": False,
                    "error": f"{name} must be an ISO date (YYYY-MM-DD).",
                }), 400

    return _respond(
        _firm_service().portfolio_dashboard(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            period_label=request.args["period_label"],
            period_start=request.args["period_start"],
            period_end=request.args["period_end"],
            as_on=request.args.get("as_on"),
        )
    )


@app.route("/<firm_id>/audit", methods=["GET"])
@api_decrator("normal")
def audit_log(firm_id: str):
    try:
        limit = int(request.args.get("limit", 200))
        before_seq = int(request.args["before_seq"]) if request.args.get("before_seq") else None
    except ValueError:
        return jsonify({
            "ok": False, 
            "error": "limit and before_seq must be numbers."
        }), 400

    return _respond(
        _firm_service().list_audit(
            user_id=_actor_user_id(),
            firm_id=firm_id,
            client_id=request.args.get("client_id"),
            action=request.args.get("action"),
            limit=limit,
            before_seq=before_seq,
        )
    )


@app.route("/<firm_id>/audit/verify", methods=["GET"])
@api_decrator("normal")
def audit_verify(firm_id: str):
    return _respond(
        _firm_service().verify_audit(
            user_id=_actor_user_id(),
            firm_id=firm_id
        )
    )


