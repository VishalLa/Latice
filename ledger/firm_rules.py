from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any, Iterable, Optional

ROLES = ("owner", "admin", "preparer", "reviewer", "viewer")
PERMISSIONS = ("view", "prepare", "approve", "manage_clients", "manage_members", "manage_firm")

_MATRIX: dict[str, frozenset[str]] = {
    "owner":    frozenset(PERMISSIONS),
    "admin":    frozenset({"view", "prepare", "approve", "manage_clients", "manage_members"}),
    "preparer": frozenset({"view", "prepare"}),
    "reviewer": frozenset({"view", "approve"}),
    "viewer":   frozenset({"view"}),
}

_ASSIGNABLE: dict[str, frozenset[str]] = {
    "owner": frozenset({"admin", "preparer", "reviewer", "viewer"}),
    "admin": frozenset({"preparer", "reviewer", "viewer"}),
}

APPROVAL_KINDS = ("gstr1", "gstr3b")
APPROVAL_STATUSES = ("draft", "submitted", "approved", "rejected")

def can(role: Optional[str], permission: str) -> bool:
    if permission not in PERMISSIONS:
        raise ValueError(f"Unknown permission {permission!r}")
    return permission in _MATRIX.get(role or "", frozenset())

def can_assign(actor_role: Optional[str], new_role: str) -> bool:
    return new_role in _ASSIGNABLE.get(actor_role or "", frozenset())

def can_manage_member(actor_role: Optional[str], target_role: str) -> bool:
    if target_role == "owner":
        return False
    return target_role in _ASSIGNABLE.get(actor_role or "", frozenset())

def four_eyes_error(require: bool, preparer: Optional[str], reviewer: str) -> Optional[str]:
    if require and preparer and preparer == reviewer:
        return "The person who prepared a return cannot approve it (four-eyes rule)."
    return None

def effective_status(stored_status: str, stored_hash: Optional[str], current_hash: Optional[str]) -> str:
    """An approval (or a submission) whose data has since changed is ``stale``."""
    if stored_status in ("submitted", "approved") and stored_hash and current_hash and stored_hash != current_hash:
        return "stale"
    return stored_status

_TRANSITIONS = {
    ("draft", "submit"): "submitted",
    ("rejected", "submit"): "submitted",
    ("submitted", "approve"): "approved",
    ("submitted", "reject"): "rejected",
    ("approved", "reopen"): "draft",
    ("rejected", "reopen"): "draft",
    ("submitted", "reopen"): "draft",
}

def next_status(current: str, action: str) -> Optional[str]:
    return _TRANSITIONS.get((current, action))

def snapshot_hash(snapshot: Any) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()

GENESIS = "0" * 64
_CHAIN_FIELDS = ("seq", "actor_user_id", "client_user_id", "action", "entity_type", "entity_id", "details", "created_at")

def chain_hash(prev_hash: str, row: dict) -> str:
    payload = {k: (row.get(k).isoformat() if hasattr(row.get(k), "isoformat") else row.get(k)) for k in _CHAIN_FIELDS}
    return hashlib.sha256((prev_hash + json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))).encode()).hexdigest()

def verify_chain(rows: Iterable[dict]) -> dict[str, Any]:
    prev, expected_seq, n = GENESIS, 1, 0
    for row in rows:
        n += 1
        if row["seq"] != expected_seq:
            return {
                "ok": False, 
                "checked": n, 
                "first_bad_seq": expected_seq, 
                "reason": "a row is missing or out of order"
            }
        if row["prev_hash"] != prev:
            return {
                "ok": False, 
                "checked": n, 
                "first_bad_seq": row["seq"], 
                "reason": "the link to the previous row is broken"
            }
        if chain_hash(prev, row) != row["hash"]:
            return {
                "ok": False, 
                "checked": n, 
                "first_bad_seq": row["seq"], 
                "reason": "the row was altered"
            }
        prev, expected_seq = row["hash"], expected_seq + 1
    return {
        "ok": True, 
        "checked": n, 
        "first_bad_seq": None, 
        "reason": ""
    }

_QRMP_22ND = {"22", "23", "24", "27", "29", "30", "32", "33", "36", "37", "26", "34", "35", "31"}

def _month_after(d: date) -> tuple[int, int]:
    return (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)

def statutory_due_dates(period_end: date, filing_frequency: str = "monthly", state_code: Optional[str] = None) -> dict[str, date]:
    y, m = _month_after(period_end)
    out: dict[str, date] = {}
    if filing_frequency == "quarterly":
        out["gstr1"] = date(y, m, 13)
        out["gstr3b"] = date(y, m, 22 if (state_code or "") in _QRMP_22ND else 24)
    else:
        out["gstr1"] = date(y, m, 11)
        out["gstr3b"] = date(y, m, 20)
    out["tds_deposit"] = date(period_end.year, 4, 30) if period_end.month == 3 else date(y, m, 7)
    return out

def assess_client(m: dict[str, Any], today: date) -> dict[str, Any]:
    blockers: list[dict] = []
    warnings: list[dict] = []
    exposure = 0.0

    def block(code: str, text: str, amount: float = 0.0) -> None:
        nonlocal exposure
        blockers.append({
            "code": code, 
            "text": text, 
            "amount": round(amount, 2)
        })
        exposure += amount

    def warn(code: str, text: str, amount: float = 0.0) -> None:
        nonlocal exposure
        warnings.append({
            "code": code, 
            "text": text, 
            "amount": round(amount, 2)
        })
        exposure += amount

    if m.get("bills_failed"):
        block("bills_failed", f"{m['bills_failed']} bill(s) failed extraction")
    if m.get("bills_pending"):
        block("bills_pending", f"{m['bills_pending']} bill(s) still processing")

    if not m.get("gstr1_generated"):
        block("gstr1_missing", "GSTR-1 not generated for the period")
    else:
        if m.get("gstr1_balanced") is False:
            block("gstr1_unbalanced", "GSTR-1 does not reconcile to the invoices")
        if m.get("gstr1_exceptions"):
            block("gstr1_exceptions", f"{m['gstr1_exceptions']} document(s) not placed in any GSTR-1 table",
                  float(m.get("gstr1_exposure") or 0))

    if not m.get("gstr3b_committed"):
        block("gstr3b_missing", "GSTR-3B workings not committed")
    if m.get("itc_at_risk"):
        warn("itc_at_risk", "ITC at risk: in books but not in GSTR-2B", float(m["itc_at_risk"]))

    for kind, label in (("gstr1", "GSTR-1"), ("gstr3b", "GSTR-3B")):
        produced = m.get("gstr1_generated") if kind == "gstr1" else m.get("gstr3b_committed")
        status = m.get(f"approval_{kind}")
        if produced and status != "approved":
            note = {
                "stale": "changed since it was approved", 
                "rejected": "was rejected", 
                "submitted": "awaiting review"
            }.get(status or "", "not yet submitted")
            block(f"{kind}_approval", f"{label} {note}")

    if m.get("tds_pending_count"):
        overdue = bool(m.get("due", {}).get("tds_deposit")) and today > m["due"]["tds_deposit"]
        (block if overdue else warn)("tds_deposit", f"{m['tds_pending_count']} TDS deduction(s) not yet deposited" + (" — deposit date passed" if overdue else ""), float(m.get("tds_pending_amount") or 0))

    due = {k: v for k, v in (m.get("due") or {}).items() if isinstance(v, date)}
    days = {k: (v - today).days for k, v in due.items()}
    for kind in ("gstr1", "gstr3b"):
        done = m.get("approval_" + kind) == "approved"
        if kind in days and days[kind] < 0 and not done:
            blockers.append({
                "code": f"{kind}_overdue", 
                "text": f"{kind.upper().replace('GSTR', 'GSTR-')} due date passed {-days[kind]} day(s) ago", 
                "amount": 0.0
            })

    return {
        "ready": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "exposure": round(exposure, 2),
        "days_to_due": days,
        "due": {k: v.isoformat() for k, v in due.items()},
    }
