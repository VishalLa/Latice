from __future__ import annotations

import re
from datetime import date
from itertools import combinations
from typing import Any, Optional

from .utils.helper import norm_number


_STOP = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "AND", "CO", "COMPANY", "THE", "OF", "M", "S", "MS", "MESSRS"}
_MIN_TOKEN = 3
_HIGH, _MEDIUM = 0.80, 0.55
_MAX_POOL_FOR_COMBOS = 12

def name_tokens(name: str) -> list[str]:
    words = re.sub(r"[^A-Za-z0-9]+", " ", (name or "").upper()).split()
    return [w for w in words if len(w) >= _MIN_TOKEN and w not in _STOP]

def _narration(text: str) -> tuple[str, set[str]]:
    t = str(text or "")
    return norm_number(t), set(re.sub(r"[^A-Za-z0-9]+", " ", t.upper()).split())

def _name_fraction(bill: dict, words: set[str]) -> float:
    toks = name_tokens(bill.get("vendor", ""))
    if not toks:
        return 0.0
    hit = sum(1 for t in toks if t in words or any(w.startswith(t) or (len(w) >= 5 and t.startswith(w)) for w in words))
    return hit / len(toks)

def _invoice_hit(bill: dict, norm_text: str) -> bool:
    n = norm_number(bill.get("number", ""))
    return len(n) >= 4 and sum(c.isdigit() for c in n) >= 2 and n in norm_text

def _payable(bill: dict) -> Optional[float]:
    tds = bill.get("tds")
    return round(bill["total"] - tds, 2) if tds else None

def _timing(bill: dict, txn: dict, inv_hit: bool) -> Optional[float]:
    b, t = bill.get("date"), txn.get("date")
    if not isinstance(b, date) or not isinstance(t, date):
        return 0.0
    gap = (t - b).days
    if gap < -7 and not inv_hit:
        return None
    if 0 <= gap <= 90:
        return 0.05
    if gap > 180:
        return -0.05
    return 0.0


def suggest_payments(
    bills: list[dict],
    txns: list[dict],
    *,
    already_paid: Optional[dict[str, float]] = None,
    tolerance: float = 1.0,
) -> list[dict]:
    paid = already_paid or {}
    remaining = {
        b["bill_id"]: round(b["total"] - float(paid.get(b["bill_id"], 0) or 0), 2) 
        for b in bills
    }
    open_bills = [b for b in bills if remaining[b["bill_id"]] > tolerance]
    proposals: list[dict[str, Any]] = []

    def amount_matches(bill: dict, amount: float, rem: float) -> Optional[str]:
        net = _payable(bill)
        if abs(amount - rem) <= tolerance and abs(rem - bill["total"]) <= tolerance:
            return "amount equals the invoice total"
        if net is not None and abs(amount - net) <= tolerance and abs(rem - bill["total"]) <= tolerance:
            return f"amount equals the invoice total net of TDS (₹{bill['tds']:,.2f})"
        if abs(amount - rem) <= tolerance:
            return "amount equals the balance still unpaid"
        return None

    for txn in txns:
        amount = float(txn.get("amount") or 0)
        if amount <= 0:
            continue
        norm_text, words = _narration(txn.get("narration", ""))
        singles: list[dict] = []
        for bill in open_bills:
            rem = remaining[bill["bill_id"]]
            frac = _name_fraction(bill, words)
            inv = _invoice_hit(bill, norm_text)
            timing = _timing(bill, txn, inv)
            if timing is None:
                continue
            
            reasons: list[str] = []
            amt_reason = amount_matches(bill, amount, rem)
            score = timing
            kind = "full"
            if amt_reason:
                score += 0.5
                reasons.append(amt_reason)
            elif amount < rem - tolerance and inv:
                kind = "partial"
                score += 0.30
                reasons.append(f"part-payment: ₹{amount:,.2f} of ₹{rem:,.2f}")
            else:
                continue
            
            if inv:
                score += 0.35
                reasons.append("invoice number appears in the narration")
                
            if frac >= 0.5:
                score += 0.25 * frac
                reasons.append(f"supplier name matches the narration ({frac:.0%} of its words)")
            elif frac > 0:
                score += 0.08 * frac
                
            if score >= _MEDIUM and (inv or frac >= 0.5 or (amt_reason and kind == "full" and score >= _HIGH)):
                singles.append({
                    "kind": kind, 
                    "txn": txn, 
                    "score": round(min(score, 1.0), 3), 
                    "reasons": reasons,
                    "bills": [{
                        "bill_id": bill["bill_id"], 
                        "number": bill.get("number", ""), 
                        "vendor": bill.get("vendor", ""), 
                        "amount": round(amount, 2)
                     }],
                })
        proposals.extend(singles)

        if not any(p["kind"] == "full" and p["score"] >= _HIGH for p in singles):
            pool = [b for b in open_bills if _name_fraction(b, words) >= 0.5 or _invoice_hit(b, norm_text)]
            pool = sorted(pool, key=lambda b: b.get("date") or date.min)[:_MAX_POOL_FOR_COMBOS]
            
            for size in (2, 3):
                for combo in combinations(pool, size):
                    total = sum(remaining[b["bill_id"]] for b in combo)
                    nets = [
                        (_payable(b) if _payable(b) is not None else remaining[b["bill_id"]]) 
                        for b in combo
                    ]
                    if abs(total - amount) > tolerance and abs(sum(nets) - amount) > tolerance:
                        continue
                    
                    hits = sum(1 for b in combo if _invoice_hit(b, norm_text))
                    frac = min(_name_fraction(b, words) for b in combo)
                    score = 0.45 + 0.25 * frac + 0.15 * (hits / size)
                    if score >= _MEDIUM:
                        proposals.append({
                            "kind": "multi", 
                            "txn": txn, 
                            "score": round(min(score, 1.0), 3),
                            "reasons": [
                                f"amount equals the sum of {size} invoices of the same supplier", 
                                *([f"{hits} of {size} invoice numbers appear in the narration"] if hits else [])
                            ],
                            "bills": [{
                                "bill_id": b["bill_id"], 
                                "number": b.get("number", ""), 
                                "vendor": b.get("vendor", ""),
                                "amount": round(remaining[b["bill_id"]], 2)
                            } for b in combo],
                        })

    proposals.sort(key=lambda p: (-p["score"], len(p["bills"])))
    used_txn: set[str] = set()
    left = dict(remaining)
    out: list[dict] = []
    
    for p in proposals:
        txn = p["txn"]
        if txn["id"] in used_txn:
            continue
        
        if any(left[x["bill_id"]] + tolerance < x["amount"] for x in p["bills"]):
            continue
        
        used_txn.add(txn["id"])
        for x in p["bills"]:
            left[x["bill_id"]] = round(left[x["bill_id"]] - x["amount"], 2)
            
        out.append({
            "kind"      : p["kind"], 
            "txn_id"    : txn["id"],
            "date"      : txn["date"].isoformat() if isinstance(txn.get("date"), date) else None,
            "amount"    : round(float(txn["amount"]), 2), 
            "narration" : txn.get("narration", ""),
            "bills"     : p["bills"], 
            "score"     : p["score"],
            "confidence": "high" if p["score"] >= _HIGH else "medium", 
            "reasons"   : p["reasons"],
        })
    return out


