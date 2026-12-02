from __future__ import annotations

from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request

from service.client import ServiceClient

from ..._scope import current_scope
from ...helper import api_decrator, _respond, _bad_body, _body

app = Blueprint("client_api", __name__)

_firm: Optional[ServiceClient] = None


def _firm_service() -> ServiceClient:
    global _firm
    if _firm is None:
        _firm = ServiceClient("firm")
    return _firm


@app.route("/<client_id>/approvals", methods=["GET"])
@api_decrator("normal")
def list_approvals(client_id: str):
    return _respond(
        _firm_service().list_approvals(
            actor_user_id=current_scope(permission="view")["actor_user_id"], 
            client_id=client_id
        )
    )


@app.route("/<client_id>/approvals/<kind>/<path:period_label>", methods=["GET"])
@api_decrator("normal")
def get_approval(client_id: str, kind: str, period_label: str):
    return _respond(
        _firm_service().get_approval(
            actor_user_id=current_scope(permission="view")["actor_user_id"],
            client_id=client_id,
            kind=kind,
            period_label=period_label,
        )
    )


@app.route("/<client_id>/approvals/<kind>/<path:period_label>/submit", methods=["POST"])
@api_decrator("normal")
def submit_for_review(client_id: str, kind: str, period_label: str):
    body = _body() or {}
    return _respond(
        _firm_service().submit_for_review(
            actor_user_id=current_scope(permission="prepare")["actor_user_id"],
            client_id=client_id,
            kind=kind,
            period_label=period_label,
            note=str(body.get("note", "")),
        )
    )


@app.route("/<client_id>/approvals/<kind>/<path:period_label>/review", methods=["POST"])
@api_decrator("normal")
def review(client_id: str, kind: str, period_label: str):
    body = _body()
    if body is None:
        return _bad_body()
    return _respond(
        _firm_service().review(
            actor_user_id=current_scope(permission="approve")["actor_user_id"],
            client_id=client_id,
            kind=kind,
            period_label=period_label,
            decision=body.get("decision"),
            note=str(body.get("note", "")),
        )
    )


@app.route("/<client_id>/approvals/<kind>/<path:period_label>/reopen", methods=["POST"])
@api_decrator("normal")
def reopen(client_id: str, kind: str, period_label: str):
    body = _body() or {}
    return _respond(
        _firm_service().reopen(
            actor_user_id=current_scope(permission="approve")["actor_user_id"],
            client_id=client_id,
            kind=kind,
            period_label=period_label,
            note=str(body.get("note", "")),
        )
    )
