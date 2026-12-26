from __future__ import annotations

from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request

from service.client import ServiceClient

from ..._scope import scoped_user_id
from ...helper import api_decrator, _respond, _body, _bad_body

app = Blueprint("profile_api", __name__)


_profile: Optional[ServiceClient] = None
def _profile_service() -> ServiceClient:
    global _profile
    if _profile is None:
        _profile = ServiceClient("profile")
    return _profile


@app.route("", methods=["GET"])
@api_decrator("normal")
def list_profiles():
    return _respond(
        _profile_service().list_profiles(user_id=scoped_user_id()[0])
    )


@app.route("/default", methods=["GET"])
@api_decrator("normal")
def get_default_profile():
    return _respond(
        _profile_service().get_profile(user_id=scoped_user_id()[0])
    )


@app.route("/<profile_id>", methods=["GET"])
@api_decrator("normal")
def get_profile(profile_id: str):
    return _respond(
        _profile_service().get_profile(
            user_id=scoped_user_id()[0], 
            profile_id=profile_id
        )
    )


@app.route("", methods=["POST"])
@api_decrator("normal")
def create_profile():
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _profile_service().create_profile(
            user_id=scoped_user_id()[0], 
            data=body
        ),
        success=201,
    )


@app.route("/<profile_id>", methods=["PUT", "PATCH"])
@api_decrator("normal")
def update_profile(profile_id: str):
    body = _body()
    if body is None:
        return _bad_body()
    
    return _respond(
        _profile_service().update_profile(
            user_id=scoped_user_id()[0], 
            profile_id=profile_id, 
            data=body
        )
    )


@app.route("/<profile_id>", methods=["DELETE"])
@api_decrator("normal")
def delete_profile(profile_id: str):
    return _respond(
        _profile_service().delete_profile(
            user_id=scoped_user_id()[0], 
            profile_id=profile_id
        )
    )
