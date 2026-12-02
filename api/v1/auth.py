from __future__ import annotations

from datetime import datetime, timezone
import smtplib
from typing import Optional
from functools import wraps

from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import (
    get_jwt_identity,
    jwt_required,
    get_jwt
)

from service.email_service import EmailService
from service.client import ServiceClient

from app.shared.logging_utils import log_call as _log_call
from Backend.app.rate_limit import fail_closed, rate_limit
from app.shared.validation import is_valid_email

from ..helper import api_decrator

app = Blueprint("auth", __name__)


_user_service: Optional[ServiceClient] = None

def get_user_service() -> ServiceClient:
    global _user_service
    if _user_service is None:
        _user_service = ServiceClient("user")
    return _user_service


def role_required(role: str):
    def decorator(fn):
        @wraps(fn)
        @jwt_required()
        def wrapper(*args, **kwargs):
            claims = get_jwt()
            
            print(f"Token contains role -> {claims.get('role')}")
            print(f"Route requires role -> {role}")

            if claims.get("role") != role:
                return jsonify({
                    "message": "Forbidden access"
                }), 403

            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        return wrapper
    return decorator


@app.route('/register', methods=['POST'])
@fail_closed
@rate_limit("auth")
@_log_call
def register_user():
    data = request.json or {}

    required_fields = ("password", "first_name", "phone_no", "email")
    missing_fields = [
        field 
        for field in required_fields 
        if not data.get(field)
    ]
    if missing_fields:
        return jsonify({
            "ok": False,
            "error": f"Missing required fields: {', '.join(missing_fields)}"
        }), 400

    email = data["email"]
    if not is_valid_email(email):
        return jsonify({
            "ok": False,
            "error": "Invalid email address"
        }), 400

    result = get_user_service().register(
        password   = data["password"],
        first_name = data["first_name"],
        phone_no   = data["phone_no"],
        email      = email,
        last_name  = data.get("last_name"),
        address    = data.get("address"),
    )

    if not result["ok"]:
        return jsonify(result), 400

    return jsonify(result), 201


@app.route("/login", methods=["POST"])
@fail_closed
@rate_limit("auth")
@_log_call
def login_user():
    data = request.get_json(silent=True) or {}
    email = data.get("email")
    password = data.get("password")

    if not email or not password:
        return jsonify({
            "ok": False,
            "error": "Email and password are required"
        }), 400

    result = get_user_service().login(
        email=email, 
        password=password
    )
    if result.get("email_verification_required"):
        try:
            EmailService().send_verification_email(email)
        except (OSError, RuntimeError, ValueError, smtplib.SMTPException):
            current_app.logger.exception("Could not send an email verification message")
            return jsonify({
                "ok": False,
                "email_verification_required": True,
                "error": "Could not send the verification email. Please try again later.",
            }), 503

        return jsonify({
            "ok": False,
            "email_verification_required": True,
            "message": "Please verify your email before logging in. A verification link has been sent.",
        }), 202

    return jsonify(result), 200 if result["ok"] else 401


@app.route("/verify-email", methods=["GET"])
@fail_closed
@rate_limit("auth")
@_log_call
def verify_email():
    token = request.args.get("token")
    if not token:
        return jsonify({
            "ok": False,
            "error": "Verification token is required",
        }), 400

    result = get_user_service().verify_email(token=token)
    return jsonify(result), 200 if result["ok"] else 400


@app.route("/logout", methods=["POST"])
@api_decrator("normal")
def logout_user():
    claims = get_jwt()
    expires_at = datetime.fromtimestamp(claims["exp"], tz=timezone.utc)
    logged_out = get_user_service().logout(
        jti=claims["jti"],
        expires_at=expires_at,
    )

    return jsonify({
        "ok": logged_out
    }), 200 if logged_out else 500


@app.route("/me", methods=["GET"])
@api_decrator("normal")
def current_user():
    user = get_user_service().get_user(user_id=get_jwt_identity())
    if user is None:
        return jsonify({
            "ok": False, 
            "error": "User not found"
        }), 404

    return jsonify({
        "ok": True, 
        "user": user
    }), 200


@app.route("/delete", methods=["DELETE"])
@api_decrator("heavy")
def delete_user():
    data = request.get_json(silent=True) or {}
    result = get_user_service().delete_account(
        user_id=get_jwt_identity(),
        password=data.get("password"),
    )

    return jsonify(result), 200 if result["ok"] else 404
