from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from database import DatabaseManager, ItcEventModel, ItcPeriodModel
from ledger import EVENT_TYPES, net_state, signed_totals, HEADS

from ..utils.helper import _fail, _to_date
    

class ItcLedgerService:
    """Read and update ITC claim history for a user's filings.

    Each mutating method runs through the injected ``DatabaseManager`` so its
    database callback executes in a managed transaction. A period commit
    replaces that period's events and stores a hashed summary snapshot.
    """

    def __init__(self, db_manager: DatabaseManager) -> None:
        """Create the service with the shared application database manager."""
        self.db_manager = db_manager
    
    @staticmethod
    def snapshot_hash(summary: Any) -> str:
        """Return a stable SHA-256 digest for a JSON-compatible period snapshot."""
        return hashlib.sha256(
            json.dumps(
                summary, 
                sort_keys=True, 
                default=str, 
                separators=(",", ":")
            ).encode()).hexdigest()

    @staticmethod
    def event_to_dict(m: ItcEventModel) -> Dict[str, Any]:
        """Convert a persisted ITC event into the ledger engine's event shape."""
        return {
            "id": m.id, 
            "event": m.event_type, 
            "key": m.itc_key, 
            "kind": m.kind, 
            "period_label": m.period_label,
            "gstin": m.gstin or "", 
            "vendor": m.vendor_name or "", 
            "number": m.invoice_number or "",
            "invoice_date": m.invoice_date, 
            "invoice_value": m.invoice_value or 0.0,
            **{h: float(getattr(m, h) or 0.0) for h in HEADS},
            "reason": m.reason or "", 
            "source": m.source or "", 
            "bill_id": m.bill_id,
        }

    def commit_period(
        self,
        user_id: str,
        period_label: str,
        events: List[Dict[str, Any]],
        summary: Dict[str, Any],
        period_start: Optional[str] = None,
        period_end: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Replace one period's ITC events and save its filing snapshot.

        ``events`` are normalized ledger decisions, while ``summary`` is the
        compact result used for audit and approval checks. Repeating a commit
        for the same user and period replaces the existing event set. The
        returned snapshot hash can be used to identify the committed version.
        Invalid period labels or events return ``ok=False`` without writing.
        """
        if not period_label or not str(period_label).strip():
            return _fail("validation", "period_label is required.")
        
        bad = [e for e in events if e.get("event") not in EVENT_TYPES or not e.get("key")]
        if bad:
            return _fail("validation", f"{len(bad)} event(s) have an unknown type or no key.")
        
        digest = self.snapshot_hash(summary)

        def _op(session: Session) -> Dict[str, Any]:
            session.query(ItcEventModel).filter(
                ItcEventModel.user_id == user_id, 
                ItcEventModel.period_label == period_label
            ).delete(synchronize_session=False)
            
            for e in events:
                session.add(ItcEventModel(
                    user_id=user_id, 
                    event_type=e["event"], 
                    itc_key=e["key"][:320], 
                    kind=e.get("kind", "invoice"),
                    period_label=period_label, 
                    gstin=(e.get("gstin") or None), 
                    vendor_name=(e.get("vendor") or None),
                    invoice_number=(e.get("number") or None), 
                    invoice_date=_to_date(e.get("invoice_date")),
                    invoice_value=float(e.get("invoice_value") or 0), 
                    reason=(e.get("reason") or "")[:255],
                    source=(e.get("source") or None), 
                    bill_id=e.get("bill_id"),
                    **{h: float(e.get(h, 0) or 0) for h in HEADS},
                ))
            row = session.query(ItcPeriodModel).filter(
                ItcPeriodModel.user_id == user_id, 
                ItcPeriodModel.period_label == period_label
            ).one_or_none()
            
            if row is None:
                row = ItcPeriodModel(
                    user_id=user_id, 
                    period_label=period_label
                )
                session.add(row)
                
            row.summary, row.snapshot_hash, row.event_count = summary, digest, len(events)
            row.period_start, row.period_end = _to_date(period_start), _to_date(period_end)
            row.committed_at = datetime.utcnow()
            
            return {
                "ok": True, 
                "period_label": period_label, 
                "event_count": len(events), 
                "snapshot_hash": digest
            }

        return self.db_manager.run(_op)

    def uncommit_period(
        self, 
        user_id: str, 
        period_label: str
    ) -> Dict[str, Any]:
        """Remove a period's committed events and snapshot record."""
        def _op(session: Session) -> Dict[str, Any]:
            n = session.query(ItcEventModel).filter(
                ItcEventModel.user_id == user_id, 
                ItcEventModel.period_label == period_label
            ).delete(synchronize_session=False)
            gone = session.query(ItcPeriodModel).filter(
                ItcPeriodModel.user_id == user_id, 
                ItcPeriodModel.period_label == period_label
            ).delete(synchronize_session=False)
            
            if not n and not gone:
                return _fail("not_found", f"Period {period_label!r} has not been committed.")
            
            return {
                "ok": True, 
                "events_removed": n
            }

        return self.db_manager.run(_op)

    def reset_invoice(
        self, 
        user_id: str, 
        key: str
    ) -> Dict[str, Any]:
        """Delete all ledger events associated with one invoice key."""
        def _op(session: Session) -> Dict[str, Any]:
            n = session.query(ItcEventModel).filter(
                ItcEventModel.user_id == user_id, 
                ItcEventModel.itc_key == key
            ).delete(synchronize_session=False)
            
            return {
                "ok": True, 
                "events_removed": n
            } if n else _fail("not_found", "No events for that invoice.")

        return self.db_manager.run(_op)

    def list_periods(self, user_id: str) -> Dict[str, Any]:
        """List committed periods with dates, event counts, hashes, and summaries."""
        def _op(session: Session) -> Dict[str, Any]:
            rows = (
                session.query(ItcPeriodModel).
                filter(ItcPeriodModel.user_id == user_id).
                order_by(
                    ItcPeriodModel.period_end, 
                    ItcPeriodModel.committed_at
                ).all()
            )
            return {
                "ok": True, 
                "periods": [{
                    "period_label": r.period_label, 
                    "period_start": r.period_start.isoformat() if r.period_start else None,
                    "period_end": r.period_end.isoformat() if r.period_end else None, 
                    "snapshot_hash": r.snapshot_hash,
                    "event_count": r.event_count, 
                    "committed_at": r.committed_at.isoformat() if r.committed_at else None,
                    "summary": r.summary,
                } for r in rows]
            }

        return self.db_manager.run(_op)

    def get_period(
        self, 
        user_id: str, 
        period_label: str
    ) -> Dict[str, Any]:
        """Return one committed period, or a not-found result."""
        res = self.list_periods(user_id=user_id)
        for p in res["periods"]:
            if p["period_label"] == period_label:
                return {
                    "ok": True, 
                    "period": p
                }
            
        return _fail("not_found", f"Period {period_label!r} has not been committed.")

    def list_events(
        self, 
        user_id: str, 
        period_label: Optional[str] = None, 
        key: Optional[str] = None,
        limit: int = 500
    ) -> Dict[str, Any]:
        """List a user's ITC events, optionally filtered by period or invoice key."""
        def _op(session: Session) -> Dict[str, Any]:
            q = session.query(ItcEventModel).filter(ItcEventModel.user_id == user_id)
            if period_label:
                q = q.filter(ItcEventModel.period_label == period_label)
                
            if key:
                q = q.filter(ItcEventModel.itc_key == key)
                
            rows = q.order_by(ItcEventModel.created_at).limit(max(1, min(int(limit), 5000))).all()
            events = []
            for m in rows:
                d = self.event_to_dict(m)
                d["invoice_date"] = d["invoice_date"].isoformat() if d["invoice_date"] else None
                events.append(d)
                
            return {
                "ok": True, 
                "events": events
            }

        return self.db_manager.run(_op)
    
    @staticmethod
    def load_events(
        session: Session, 
        user_id: str, 
        exclude_period: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Load ledger events using an existing session, optionally excluding a period.

        This helper is intended for larger service operations that already own
        a database transaction and need event dictionaries for ledger
        reconciliation without opening a nested ``DatabaseManager`` call.
        """
        q = session.query(ItcEventModel).filter(ItcEventModel.user_id == user_id)
        if exclude_period:
            q = q.filter(ItcEventModel.period_label != exclude_period)
        return [
            ItcLedgerService.event_to_dict(m) 
            for m in q.order_by(ItcEventModel.created_at).all()
        ]

    def list_invoices(
        self, 
        user_id: str, 
        state: Optional[str] = None
    ) -> Dict[str, Any]:
        """Aggregate events into invoice-level states and optionally filter by state."""
        def _op(session: Session) -> Dict[str, Any]:
            states = net_state(self.load_events(session, user_id))
            rows = []
            for st in states.values():
                if state and st["state"] != state:
                    continue
                inv_date = st["invoice_date"]
                rows.append({
                    "key": st["key"], 
                    "state": st["state"], 
                    "kind": st["kind"], 
                    "number": st["number"],
                    "vendor": st["vendor"], 
                    "gstin": st["gstin"], 
                    "claim_period": st["claim_period"],
                    "invoice_date": inv_date.isoformat() if isinstance(inv_date, date) else inv_date,
                    "invoice_value": st["invoice_value"], 
                    "net": st["net"], 
                    "periods": st["periods"],
                    "disallow_reason": st["disallow_reason"],
                })
            rows.sort(key=lambda r: (r["claim_period"] or "", r["number"]))
            return {
                "ok": True, 
                "invoices": rows
            }

        return self.db_manager.run(_op)

    def ledger_summary(
        self, 
        user_id: str
    ) -> Dict[str, Any]:
        """Summarize net ITC by invoice state and reporting period."""
        def _op(session: Session) -> Dict[str, Any]:
            events = self.load_events(session, user_id)
            by_period: Dict[str, Dict[str, float]] = defaultdict(lambda: {h: 0.0 for h in HEADS})
            counts: Dict[str, int] = defaultdict(int)
            
            for e in events:
                sign = (
                    (1 if e["event"] in ("claim", "reclaim") else -1 if e["event"] == "reversal" else 0) * 
                    (-1 if e["kind"] == "credit" else 1))
                counts[e["period_label"]] += 1
                
                for h in HEADS:
                    by_period[e["period_label"]][h] = round(by_period[e["period_label"]][h] + sign * e[h], 2)
                    
            states = net_state(events)
            
            return {
                "ok": True, "net_itc_held": signed_totals(events),
                "invoices": {
                    s: sum(1 for v in states.values() if v["state"] == s) 
                    for s in ("claimed", "reversed", "disallowed")
                },
                "by_period": {
                    p: {
                        "net": by_period[p], 
                        "events": counts[p]
                    }
                    for p in sorted(by_period)
                },
            }

        return self.db_manager.run(_op)

