"""Pure rules for aggregating input-tax-credit claim and reversal events.

This module has no database access. It converts event histories into invoice
states, detects Rule 37 reversals and reclaim candidates, and maps GSTR-3B
builder decisions into persistent-event dictionaries.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Iterable, Optional

from ..utils.helper import (
    HEADS,
    _d,
    _fmt_date,
    _parse_date,
    _r2,
    add_heads,
    head_values as _heads,
    subtract_heads,
    total_heads as _total,
    zero_heads as _zero,
)

EVENT_TYPES = ("claim", "reversal", "reclaim", "disallow")
_EPS = 0.005
RULE_37_REASON = "Rule 37"

def _add(a: dict, b: dict, sign: int = 1) -> dict[str, float]:
    if sign == 1:
        return add_heads(a, b)
    if sign == -1:
        return subtract_heads(a, b)
    return add_heads(a, {head: sign * float(b.get(head, 0) or 0) for head in HEADS})

def net_state(events: Iterable[dict]) -> dict[str, dict]:
    """Aggregate event history into the current state for each invoice key."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        if e.get("event") not in EVENT_TYPES:
            raise ValueError(f"Unknown ITC event type {e.get('event')!r}")
        grouped[e["key"]].append(e)

    out: dict[str, dict] = {}
    for key, evs in grouped.items():
        net, claimed, reversed_ = _zero(), _zero(), _zero()
        for e in evs:
            if e["event"] in ("claim", "reclaim"):
                net = _add(net, _heads(e))
                claimed = _add(claimed, _heads(e))
            elif e["event"] == "reversal":
                net = _add(net, _heads(e), -1)
                reversed_ = _add(reversed_, _heads(e))
                
        has_disallow = any(e["event"] == "disallow" for e in evs)
        has_reversal = any(e["event"] == "reversal" for e in evs)
        
        if _total(net) > _EPS:
            state = "claimed"
        elif has_reversal:
            state = "reversed"
        elif has_disallow:
            state = "disallowed"
        else:
            state = "none"
            
        latest = max(evs, key=lambda e: (str(e.get("period_label", "")), e["event"]))
        first_claim = next((e for e in evs if e["event"] == "claim"), None)
        out[key] = {
            "key"           : key, 
            "state"         : state, 
            "net"           : net, 
            "claimed"       : claimed, 
            "reversed"      : reversed_,
            "events"        : evs, 
            "periods"       : sorted({e.get("period_label", "") for e in evs}),
            "claim_period"  : first_claim.get("period_label") if first_claim else None,
            "kind"          : latest.get("kind", "invoice"), "number": latest.get("number", ""),
            "vendor"        : latest.get("vendor", ""), "gstin": latest.get("gstin", ""),
            "invoice_date"  : next((e.get("invoice_date") for e in evs if e.get("invoice_date")), None),
            "invoice_value" : next((e.get("invoice_value") for e in evs if e.get("invoice_value")), 0.0),
            "bill_id"       : next((e.get("bill_id") for e in evs if e.get("bill_id")), None),
            "disallow_reason": next((e.get("reason") for e in evs if e["event"] == "disallow"), ""),
            "rule37_reversed": any(e["event"] == "reversal" and str(e.get("reason", "")).startswith(RULE_37_REASON) for e in evs),
        }
    return out

def claimed_map(events: Iterable[dict], exclude_period: Optional[str] = None) -> dict[str, str]:
    """Map currently claimed invoice keys to their original claim period."""
    evs = [e for e in events if e.get("period_label") != exclude_period]
    return {
        k: v["claim_period"] or "earlier period" 
        for k, v in net_state(evs).items() 
        if v["state"] == "claimed"
    }

def disallowed_map(events: Iterable[dict], exclude_period: Optional[str] = None) -> dict[str, str]:
    """Map disallowed invoice keys to the recorded reason."""
    evs = [e for e in events if e.get("period_label") != exclude_period]
    return {
        k: v["disallow_reason"] or "disallowed" 
        for k, v in net_state(evs).items() 
        if v["state"] == "disallowed"
    }

def signed_totals(events: Iterable[dict]) -> dict[str, float]:
    """Sum net ledger credit, subtracting credit-note events from invoices."""
    total = _zero()
    for st in net_state(events).values():
        total = _add(total, st["net"], -1 if st["kind"] == "credit" else 1)
    return total

def rule37_scan(
    states: dict[str, dict],
    payments_by_bill: dict[str, dict],
    period_start: Optional[date],
    period_end: date,
    *,
    tolerance: float = 1.0,
) -> dict[str, Any]:
    """Find claimed invoices requiring reversal under the 180-day payment rule.

    Returns separate lists for amounts due for reversal and claims where payment
    status is unknown. Payment records are keyed by the source bill ID.
    """
    due: list[dict] = []
    unknown: list[dict] = []
    for st in states.values():
        if st["state"] != "claimed" or st["kind"] != "invoice" or st["rule37_reversed"]:
            continue
        
        if any(str(e.get("reason", "")).lower().startswith("reverse charge") for e in st["events"]):
            continue
        
        inv_date = _parse_date(st["invoice_date"]) if not isinstance(st["invoice_date"], date) else st["invoice_date"]
        value = float(st["invoice_value"] or 0)
        if inv_date is None or value <= 0:
            continue
        
        day_181 = inv_date + timedelta(days=181)
        if day_181 > period_end:
            continue
        
        pay = payments_by_bill.get(st["bill_id"]) if st["bill_id"] else None
        base = {
            "key"       : st["key"], 
            "number"    : st["number"], 
            "vendor"    : st["vendor"], 
            "gstin"     : st["gstin"],
            "date"      : _fmt_date(inv_date), 
            "day_181"   : _fmt_date(day_181), 
            "claimed_in": st["claim_period"],
            "bill_id"   : st["bill_id"], 
            "invoice_value": value, 
            "invoice_date" : inv_date.isoformat(),
        }
        if pay is None:
            unknown.append({
                **base, 
                "amounts": dict(st["net"]),
                "note": f"Past 180 days (181st day {_fmt_date(day_181)}); no payment on record — confirm it was paid."
            })
            continue
        
        paid = float(pay.get("paid") or 0)
        if paid + tolerance >= value:
            continue
        
        fraction = round(1 - paid / value, 6)
        amounts = {h: _r2(st["net"][h] * fraction) for h in HEADS}
        late = period_start is not None and day_181 < period_start
        due.append({
            **base, 
            "amounts": amounts, 
            "unpaid_fraction": fraction, 
            "late": late,
            "note": ("Late reversal: the 181st day was before this period (interest applies). " if late else "") + f"Unpaid {fraction:.0%} beyond 180 days — reverse proportionately."
        })
    return {
        "due": due, 
        "payment_unknown": unknown
    }

def reclaim_candidates(
    states: dict[str, dict],
    payments_by_bill: dict[str, dict],
    *,
    tolerance: float = 1.0,
) -> list[dict]:
    """Find Rule 37-reversed invoices that are now paid in full and reclaimable."""
    out: list[dict] = []
    for st in states.values():
        if st["state"] != "reversed" or not st["rule37_reversed"] or st["kind"] != "invoice":
            continue
        
        pay = payments_by_bill.get(st["bill_id"]) if st["bill_id"] else None
        value = float(st["invoice_value"] or 0)
        if pay is None or value <= 0 or float(pay.get("paid") or 0) + tolerance < value:
            continue
        
        amounts = {h: _r2(st["reversed"][h] - 0) for h in HEADS}
        last_paid = pay.get("last_paid")
        out.append({
            "key"   : st["key"],
            "number": st["number"], 
            "vendor": st["vendor"], 
            "gstin" : st["gstin"],
            "bill_id": st["bill_id"],
            "amounts": amounts, 
            "date"   : _fmt_date(_parse_date(st["invoice_date"])),
            "paid_on": _fmt_date(last_paid) if isinstance(last_paid, date) else "",
            "note"   : "Reversed under Rule 37 and now paid in full — the credit can be reclaimed.",
        })
    return out

_ACTION_TO_EVENT = {
    "claim": "claim", 
    "disallow": "disallow", 
    "reverse": "reversal", 
    "reclaim": "reclaim"
}

def events_from_decisions(decisions: list[dict], period_label: str) -> list[dict]:
    """Convert GSTR-3B ITC decisions into event rows for ledger persistence."""
    events: list[dict] = []
    for d in decisions:
        action = d.get("action")
        if action == "withhold":
            continue
        
        if action not in _ACTION_TO_EVENT:
            raise ValueError(f"Unknown decision action {action!r}")
        
        amounts = d.get("amounts") or _zero()
        if action != "disallow" and _total(amounts) <= 0:
            continue
        
        events.append({
            "event"     : _ACTION_TO_EVENT[action], 
            "key"       : d["key"], 
            "kind"      : d.get("kind", "invoice"),
            "gstin"     : d.get("gstin", ""), 
            "vendor"    : d.get("vendor", ""), 
            "number"    : d.get("number", ""),
            "invoice_date" : d.get("invoice_date"), 
            "invoice_value": float(d.get("invoice_value") or 0),
            **{h: float(amounts.get(h, 0) or 0) for h in HEADS},
            "period_label" : period_label, 
            "reason"    : d.get("reason", ""),
            "bill_id"   : d.get("bill_id"), 
            "source"    : d.get("source", ""),
        })
    return events
