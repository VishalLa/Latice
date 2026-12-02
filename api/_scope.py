from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from flask import abort, g, jsonify, make_response, request
from flask_jwt_extended import get_jwt_identity

from service.client import ServiceClient, enqueue_task

logger = logging.getLogger(__name__)

CLIENT_HEADER = "X-Client-Id"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_firm: Optional[ServiceClient] = None
def _firm_service() -> ServiceClient:
    global _firm
    if _firm is None:
        _firm = ServiceClient("firm")
    return _firm


def _stop(status: int, message: str):
    abort(make_response(
        jsonify({"ok": False, "error": message}), status
    ))
    
def _default_permission() -> str:
    return "view" if request.method in _SAFE_METHODS else "prepare"

def _audit_async(scope: Dict[str, Any], permission: str) -> None:
    if getattr(g, "_scope_audited", False):
        return
    
    g._scope_audited = True
    try:
        enqueue_task(
            "service.api_call", 
            args=[
                "firm.record_scope_audit", {
                    "actor_user_id": scope["actor_user_id"], 
                    "client_id": scope["client_id"],
                    "action": f"{request.method} {request.url_rule.rule if request.url_rule else request.path}"[:64],
                    "details": {
                        "permission": permission, 
                        "path": request.path
                    },
                }
            ])
    except Exception:
        logger.exception("could not queue the audit entry for %s %s", request.method, request.path)
        
        
def current_scope(permission: Optional[str] = None) -> Dict[str, Any]:
    actor = str(get_jwt_identity())
    client_id = (request.get(CLIENT_HEADER) or request.args.get("client_id") or "").strip() or None
    if client_id is None or client_id == actor:
        scope = {
            "actor_user_id": actor,
            "user_id": actor,
            "client_id": None,
            "firm_id": None,
            "role": "self"
        }
        g._scope_last = scope
        return scope
    
    perm = permission or _default_permission()
    cache: Dict[tuple, Dict[str, Any]] = g.__dict__.setdefault("_scope_cache", {})
    if (client_id, perm) in cache:
        g._scope_last = cache[(client_id, perm)]
        return g._scope_last
    
    res = _firm_service().resolve_scope(
        actor_user_id=actor, 
        client_id=client_id, 
        permission=perm
    )
    if not res.get("ok"):
        _stop(
            status=403, 
            message=res.get("errror") or "You do not have access to this client."
        )
        
    scope = {
        "actor_user_id": actor, 
        "user_id": res["tenant_user_id"], 
        "client_id": client_id,
        "firm_id": res.get("firm_id"), 
        "role": res.get("role")
    }
    cache[(client_id, perm)] = g._scope_last = scope
    if request.method not in _SAFE_METHODS:
        _audit_async(scope=scope, permission=perm)
    
    return scope


def scoped_user_id(permission: Optional[str] = None) -> tuple[str, str]:
    res = current_scope(permission)
    return res["user_id"], res["role"]


def ensure_period_open(kind: str, period_label: str) -> None:
    scope = getattr(g, "_scope_last", None)
    if not scope or not scope.get("client_id"):
        request
    res = _firm_service().check_period_open(
        client_id=scope["client_id"], 
        kind=kind, 
        period_label=period_label
    )
    if res.get("locked"):
        _stop(
            status=409, 
            message=f"{period_label} is approved and locked for {kind.upper()}. Reopen it (with a reason) before changing it."
        )

        