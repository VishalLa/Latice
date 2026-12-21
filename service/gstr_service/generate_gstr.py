from __future__ import annotations

from datetime import date as date_, timedelta
from typing import Optional, Any, List, Dict

from sqlalchemy.orm import Session

from database import DatabaseManager
from ledger import (
    GSTR1Builder,
    GSTR2BReconciler,
    GSTR3BBuilder,
    _parse_day,
    claimed_map,
    disallowed_map,
    events_from_decisions,
    net_state,
)
from database import (
    BillModel,
    BusinessProfileModel,
    ItcEventModel,
    ItcPeriodModel,
    BillPaymentModel,
)

from ..ledger_service.itc_service import ItcLedgerService
from ..ledger_service.store_ledger_data import PushLedgerData
from ..pipeline.bill.bill_pipeline import RunBill
from ..utils.helper import _log_call
from .._base import Base


class GenerateGSTR:
    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        ledger_service: Optional[PushLedgerData] = None,
    ) -> None:
        if db_manager is None:
            base = Base()
            db_manager = base.get_manager
        self.db_manager = db_manager
        self.ledger_service = (
            ledger_service
            if ledger_service is not None
            else PushLedgerData(db_manager=db_manager)
        )

    @staticmethod
    def _default_profile(
        session: Session,
        user_id: str,
    ) -> Optional[BusinessProfileModel]:
        return RunBill._default_profile(session, user_id)

    @staticmethod
    def _normalize_bill_dict(
        bill_dict: dict,
        fallback_direction: str,
        source_file: Optional[str] = None,
        business_gstin: Optional[str] = None,
    ) -> dict:
        return RunBill._normalize_bill_dict(
            bill_dict=bill_dict,
            fallback_direction=fallback_direction,
            source_file=source_file,
            business_gstin=business_gstin,
        )

    @_log_call
    def generate_gstr1(
        self,
        user_id: str,
        period_label: str,
        period_start: str,   # ISO "YYYY-MM-DD"
        period_end: str,     # ISO "YYYY-MM-DD"
        supplier_gstin: Optional[str] = None,
        turnover_over_5cr: Optional[bool] = None,
    ) -> Dict[str, Any]:

        def _op(session: Session) -> Dict[str, Any]:
            start = date_.fromisoformat(period_start)
            end = date_.fromisoformat(period_end)

            profile = self._default_profile(session=session, user_id=user_id)
            bills = session.query(BillModel).filter(
                BillModel.user_id == user_id,
                BillModel.status == "processed",
                BillModel.bill_date >= start,
                BillModel.bill_date <= end
            ).all()

            bill_dicts = []
            for bill in bills:
                if not bill.raw_extracted_data:
                    continue
                bill_dict = self._normalize_bill_dict(
                    bill_dict=dict(bill.raw_extracted_data),
                    source_file=bill.source_file,
                    fallback_direction=bill.direction,
                    business_gstin=(
                        bill.business_gstin
                        or (profile.gstin if profile else supplier_gstin)
                    ),
                )
                if bill_dict["direction"] == "output":
                    bill_dicts.append(bill_dict)

            return {
                "gstin": supplier_gstin or (profile.gstin if profile else None),
                "over_5cr": (
                    turnover_over_5cr if turnover_over_5cr is not None
                    else bool(profile.aato_over_5cr) if profile else False
                ),
                "profile_used": profile is not None,
                "bill_dicts": bill_dicts,
            }
            

        loaded = self.db_manager.run(_op)
        
        gstr1 = GSTR1Builder(
            bills=loaded["bill_dicts"],
            supplier_gstin=loaded["gstin"],
            turnover_over_5cr=loaded["over_5cr"]
        ).build(period_label=period_label)
        if not loaded["profile_used"] and not supplier_gstin:
            gstr1["warnings"].append(
                "No business profile is set up, so the supplier GSTIN was inferred from the invoices. "
                "Create a profile (POST /api/profile) to make this reliable."
            )
            
        ok = self.ledger_service.replace_gstr1_period(
            user_id=user_id,
            period_label=period_label,
            gstr1=gstr1
        )
        
        return {
            "status": "success" if ok else "failed",
            "period_label": period_label,
            "supplier_gstin": loaded["gstin"],
            "profile_used": loaded["profile_used"],
            "bills_considered": len(loaded["bill_dicts"]),
            "totals": gstr1.get("totals", {}),
            "reconciliation": gstr1.get("reconciliation", {}),
            "exceptions": len(gstr1.get("exceptions", [])),
            "warnings": gstr1.get("warnings", []),
        }
        
    _GSTR3B_OPTION_KEYS = {"opening_credit", "reclaim", "accept_probable", "include_unbooked_2b", "rule_86b", "books_from", "auto_reclaim", "use_ledger"}
    
    @staticmethod
    def _gstr3b_options(options: Optional[dict]) -> tuple:
        opts = dict(options or {})
        unknown = sorted(set(opts) - GenerateGSTR._GSTR3B_OPTION_KEYS)
        if unknown:
            return {}, f"Unknown option(s): {', '.join(unknown)}."
        
        for key in ("accept_probable", "include_unbooked_2b", "auto_reclaim", "use_ledger"):
            if key in opts and not isinstance(opts[key], bool):
                return {}, f"{key} must be true or false."
            
        if "rule_86b" in opts and opts["rule_86b"] is not None and not isinstance(opts["rule_86b"], bool):
            return {}, "rule_86b must be true, false or null."
        
        for key in ("opening_credit", "reclaim"):
            if key in opts:
                val = opts[key]
                if not isinstance(val, dict) or set(val) - {"igst", "cgst", "sgst", "cess"}:
                    return {}, f"{key} must be an object with igst / cgst / sgst / cess."
                try:
                    if any(float(v) < 0 for v in val.values()):
                        return {}, f"{key} amounts cannot be negative."
                except (TypeError, ValueError):
                    return {}, f"{key} amounts must be numbers."
                
        if opts.get("books_from"):
            try:
                date_.fromisoformat(str(opts["books_from"]))
            except ValueError:
                return {}, "books_from must be an ISO date (YYYY-MM-DD)."
            
        return opts, None

    @staticmethod
    def _default_books_from(start: date_) -> date_:
        prev_month_first = (start.replace(day=1) - timedelta(days=1)).replace(day=1)
        fy_start = date_(start.year if start.month >= 4 else start.year - 1, 4, 1)
        return min(prev_month_first, fy_start)

    def generate_gstr3b(
        self,
        user_id: str,
        period_label: str,
        period_start: str,     
        period_end: str,       
        gstr2b: Optional[dict] = None,       
        options: Optional[dict] = None,
        workbook_path: Optional[str] = None,
        commit: bool = False,
    ) -> Dict[str, Any]:
        def _failed(message: str) -> Dict[str, Any]:
            return {
                "status": "failed", 
                "period_label": period_label, 
                "error": message
            }
            
        opts, error = self._gstr3b_options(options)
        if error:
            return _failed(error)
        try:
            start = date_.fromisoformat(period_start)
            end = date_.fromisoformat(period_end)
        except ValueError:
            return _failed("period_start and period_end must be ISO dates (YYYY-MM-DD).")
        if end < start:
            return _failed("period_end is before period_start.")
        if commit and gstr2b is None:
            return _failed("A GSTR-2B is required to commit ITC: it cannot be recorded as claimed without one.")

        books_from = date_.fromisoformat(str(opts["books_from"])) if opts.get("books_from") else self._default_books_from(start)
        use_ledger = opts.get("use_ledger", True)

        parsed = None
        if gstr2b is not None:
            try:
                parsed = GSTR2BReconciler().parse_gstr2b(gstr2b)
            except ValueError as exc:
                return _failed(str(exc))

        def _load(session: Session) -> Dict[str, Any]:
            profile = self._default_profile(session=session, user_id=user_id)

            def _bills(direction: str, lo: date_, hi: date_) -> List[dict]:
                rows = session.query(BillModel).filter(
                    BillModel.user_id == user_id,
                    BillModel.status == "processed",
                    BillModel.bill_date >= lo,
                    BillModel.bill_date <= hi,
                ).all()
                result: List[dict] = []
                for bill in rows:
                    if not bill.raw_extracted_data:
                        continue
                    row = self._normalize_bill_dict(
                        bill_dict=dict(bill.raw_extracted_data),
                        source_file=bill.source_file,
                        fallback_direction=bill.direction,
                        business_gstin=(
                            bill.business_gstin or (profile.gstin if profile else None)
                        ),
                    )
                    if row["direction"] != direction:
                        continue
                    row["_bill_id"] = bill.id
                    result.append(row)
                return result

            inward = _bills("input", books_from, end)
            outward = _bills("output", start, end)

            event_rows = []
            if use_ledger:
                query = session.query(ItcEventModel).filter(ItcEventModel.user_id == user_id)
                query = query.filter(ItcEventModel.period_label != period_label)
                for row in query.order_by(ItcEventModel.created_at).all():
                    event_rows.append({
                        "id": row.id,
                        "event": row.event_type,
                        "key": row.itc_key,
                        "kind": row.kind,
                        "period_label": row.period_label,
                        "gstin": row.gstin or "",
                        "vendor": row.vendor_name or "",
                        "number": row.invoice_number or "",
                        "invoice_date": row.invoice_date,
                        "invoice_value": row.invoice_value or 0.0,
                        "igst": row.igst or 0.0,
                        "cgst": row.cgst or 0.0,
                        "sgst": row.sgst or 0.0,
                        "cess": row.cess or 0.0,
                        "reason": row.reason or "",
                        "source": row.source or "",
                        "bill_id": row.bill_id,
                    })

            states = net_state(event_rows) if event_rows else {}
            claimed_states = {
                key: value for key, value in states.items()
                if value["state"] in ("claimed", "reversed")
            }
            bill_ids = {row["_bill_id"] for row in inward}
            bill_ids.update(
                value["bill_id"] for value in claimed_states.values() if value.get("bill_id")
            )

            payments: Dict[str, dict] = {}
            if bill_ids:
                payment_rows = session.query(BillPaymentModel).filter(
                    BillPaymentModel.user_id == user_id,
                    BillPaymentModel.bill_id.in_(list(bill_ids)),
                ).all()
                for payment in payment_rows:
                    item = payments.setdefault(payment.bill_id, {
                        "paid": 0.0, "last_paid": None, "count": 0,
                    })
                    item["paid"] = round(item["paid"] + float(payment.amount or 0), 2)
                    item["count"] += 1
                    if item["last_paid"] is None or (
                        payment.paid_date and payment.paid_date > item["last_paid"]
                    ):
                        item["last_paid"] = payment.paid_date

            # Older bill records may store payment data directly in the OCR payload.
            raw_paid: Dict[str, dict] = {}
            if bill_ids:
                for bill in session.query(BillModel).filter(BillModel.id.in_(list(bill_ids))).all():
                    raw = bill.raw_extracted_data or {}
                    if raw.get("paid_amount") is not None:
                        raw_paid[bill.id] = {
                            "paid": float(raw["paid_amount"]),
                            "last_paid": _parse_day(raw.get("paid_date")),
                            "count": 0,
                        }
            payments_by_bill = {**raw_paid, **payments}

            for row in inward:
                payment = payments.get(row["_bill_id"])
                if payment and row.get("paid_amount") is None:
                    row["paid_amount"] = payment["paid"]
                    row["paid_date"] = (
                        payment["last_paid"].isoformat() if payment["last_paid"] else None
                    )

            return {
                "profile": None if profile is None else {
                    "gstin": profile.gstin,
                    "state_code": profile.state_code,
                    "aato_over_5cr": bool(profile.aato_over_5cr),
                },
                "outward": outward,
                "inward": inward,
                "claimed": claimed_map(event_rows),
                "disallowed": disallowed_map(event_rows),
                "states": claimed_states,
                "payments_by_bill": payments_by_bill,
                "committed_periods": [
                    row[0] for row in session.query(ItcPeriodModel.period_label)
                    .filter(ItcPeriodModel.user_id == user_id).all()
                ],
            }

        loaded = self.db_manager.run(_load)
        profile = loaded["profile"]

        if (
            parsed and profile and profile["gstin"] and parsed.receiver_gstin
            and parsed.receiver_gstin != profile["gstin"]
        ):
            return _failed(
                f"This GSTR-2B belongs to GSTIN {parsed.receiver_gstin}, but your profile's GSTIN is "
                f"{profile['gstin']}. Upload the 2B for the right registration."
            )

        gstr1 = GSTR1Builder(
            bills=loaded["outward"],
            supplier_gstin=profile["gstin"] if profile else None,
            turnover_over_5cr=bool(profile and profile["aato_over_5cr"]),
        ).build(period_label=period_label)

        recon = None
        if parsed:
            recon = GSTR2BReconciler(
                books=loaded["inward"], gstr2b=parsed,
            ).reconcile(
                as_on=end,
                claimed=loaded["claimed"],
                disallowed=loaded["disallowed"],
            )
        own_state = (profile["state_code"] if profile else None) or gstr1.get("supplier_state")

        result = GSTR3BBuilder(
            gstr1=gstr1,
            books=loaded["inward"],
            recon=recon,
            own_state=own_state,
            period_start=start,
            period_end=end,
            opening_credit=opts.get("opening_credit"),
            reclaim=opts.get("reclaim"),
            accept_probable=bool(opts.get("accept_probable", False)),
            include_unbooked_2b=bool(opts.get("include_unbooked_2b", False)),
            rule_86b=opts.get("rule_86b"),
            ledger_states=loaded["states"],
            payments_by_bill=loaded["payments_by_bill"],
            auto_reclaim=bool(opts.get("auto_reclaim", False)),
        ).build()
        result["period_label"] = period_label

        if profile is None:
            result["warnings"].append(
                "No business profile is set up: the filer's state could not be confirmed and the 2B owner was not "
                "checked. Create a profile (POST /api/profile)."
            )
        if (
            recon and use_ledger and not loaded["claimed"] and not loaded["disallowed"]
            and not loaded["committed_periods"]
        ):
            result["warnings"].append(
                "The ITC ledger is empty. If ITC was claimed for earlier months outside this system, invoices from "
                "those months may show as 'not in 2B'. Commit the earlier periods first, or narrow books_from."
            )

        ledger_info: Dict[str, Any] = {
            "used": use_ledger,
            "committed_periods": sorted(loaded["committed_periods"]),
            "hidden": (recon or {}).get("ledger_hidden", {}),
            "committed": False,
        }

        if commit:
            events = events_from_decisions(result["decisions"], period_label)
            snapshot = {
                "summary": result["summary"],
                "table_3_1_a": result["table_3_1"]["a_taxable"],
                "table_4": {
                    key: result["table_4"][key] for key in ("A", "B", "C_net_itc")
                },
                "payment": {
                    "cash_payable": result["payment"]["cash_payable"],
                    "total_cash": result["payment"]["total_cash"],
                },
            }
            committed = ItcLedgerService(self.db_manager).commit_period(
                user_id=user_id,
                period_label=period_label,
                events=events,
                summary=snapshot,
                period_start=period_start,
                period_end=period_end,
            )
            if not committed.get("ok"):
                return _failed(committed.get("error", "Could not commit the period."))
            ledger_info.update({
                "committed": True,
                "snapshot_hash": committed["snapshot_hash"],
                "event_count": committed["event_count"],
            })

        path = None
        if workbook_path:
            from ..reports.gstr3b_xlsx import write_gstr3b_xlsx
            path = write_gstr3b_xlsx(result, recon, workbook_path)

        return {
            "status": "success",
            "period_label": period_label,
            "profile_used": profile is not None,
            "supplier_gstin": profile["gstin"] if profile else None,
            "books_from": books_from.isoformat(),
            "documents": {
                "sales": len(loaded["outward"]),
                "purchases": len(loaded["inward"]),
                "gstr2b": len(parsed.docs) if parsed else 0,
            },
            "summary": result["summary"],
            "gstr3b": result,
            "reconciliation": recon,
            "ledger": ledger_info,
            "workbook_path": path,
        }
