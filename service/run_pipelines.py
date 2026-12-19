from __future__ import annotations

import os
import uuid
import dataclasses
from datetime import date as date_, timedelta
from typing import Optional, Any, List, Dict

from sqlalchemy.orm import Session, joinedload

from matcher import reconcile
from ledger import (
    TDSEngine, 
    JournalBuilder, 
    GSTR1Builder, 
    GSTR2BReconciler, 
    GSTR3BBuilder,
    
    _parse_day,
    claimed_map,
    disallowed_map,
    events_from_decisions,
    net_state
)
from database import (
    BillModel,
    JournalEntryModel,
    BusinessProfileModel,
    User,
    UserType,
    ItcEventModel,
    ItcPeriodModel,
    BillPaymentModel,
)

from entry_point import load_bank_statement, load_ledger, run_bill_extractor
from schema import journal_entries_to_ledger_records

from .bank_rec_service.store_bank_rec_data import PushBankRecData
from .bank_rec_service.run_result_service_bank_rec import ResultBankRec

from .ledger_service.store_ledger_data import PushLedgerData
from .ledger_service.rebuild_service_ledger import RebuildServiceLedger
from .ledger_service.itc_service import ItcLedgerService

from .utils.helper import _safe_float, fy_label_for_date, _log_call
from ._base import Base

class RunBankRec:
    
    def __init__(self) -> None:
        base = Base()
        self.db_manager = base.get_manager
        self.config = base.config
        self.bank_rec_service = PushBankRecData(db_manager=self.db_manager)
        self.result_service = ResultBankRec(db_manager=self.db_manager)

    
    @staticmethod
    def _report_filename(run_id: str) -> str:
        return f"bank-recon-{run_id}.xlsx"
    
    
    @staticmethod
    def _collect_all_matches(result: dict) -> list:
        return (
            result.get("EXACT_MATCHES", []) +
            result.get("FUZZY_MATCHES", []) +
            result.get("MEMORY_MATCHES", []) +
            result.get("AI_MATCHES", [])
        )
    
    
    def _report_path(self, run_id: str) -> str:
        return os.path.join(self.config.STORAGE_DIR, self._report_filename(run_id))
    
    
    @staticmethod
    def _serialize_for_celery(data_list):
        if not data_list:
            return []
        if dataclasses.is_dataclass(data_list[0]):
            return [dataclasses.asdict(item) for item in data_list]
        elif hasattr(data_list[0], "to_dict"):
            return [item.to_dict() for item in data_list]
        elif hasattr(data_list[0], "model_dump"):
            return [item.model_dump(mode="json") for item in data_list]
        return data_list
    
    
    @staticmethod
    def _deep_serialize(obj: Any) -> Any:
        if obj is None or isinstance(obj, (str, int, float, bool)):
            return obj

        if dataclasses.is_dataclass(obj):
            return dataclasses.asdict(obj)

        if hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump")):
            return RunBankRec._deep_serialize(obj.model_dump(mode="json"))

        if hasattr(obj, "to_dict") and callable(getattr(obj, "to_dict")):
            try:
                return RunBankRec._deep_serialize(obj.to_dict())
            except Exception:
                pass

        if isinstance(obj, dict):
            return {
                k: RunBankRec._deep_serialize(v) 
                for k, v in obj.items()
            }

        if isinstance(obj, (list, tuple, set)):
            return [
                RunBankRec._deep_serialize(i) 
                for i in obj
            ]

        try:
            attrs = getattr(obj, "__dict__", None)
            if isinstance(attrs, dict):
                return {
                    k: RunBankRec._deep_serialize(v) 
                    for k, v in attrs.items() 
                    if not k.startswith("_")
                }
        except Exception:
            pass

        return str(obj)
    
    
    @staticmethod
    def _cleanup_input_files(
        ledger_path: str, 
        bank_path: str
    ) -> None:
        if os.path.exists(ledger_path):
            os.remove(ledger_path)
        if os.path.exists(bank_path):
            os.remove(bank_path)
    
    
    @_log_call
    def process_pre_data(
        self,
        statements_data: List[Dict[str, Any]],
        ledgers_data: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        success = self.bank_rec_service.push_all_data(
            statements_data=statements_data,
            ledgers_data=ledgers_data,
        )
        return {"status": "success" if success else "failed"}
    
    
    @_log_call
    def process_post_data(
        self, 
        matches_data: List[Dict[str, Any]], 
        ignored_data: List[Dict[str, Any]], 
        audit_data: List[Dict[str, Any]]
    ) -> Dict[str, str]:
        success = self.bank_rec_service.push_reconciliation_results(
            matches_data=matches_data,
            ignored_data=ignored_data,
            audit_data=audit_data
        )
        return {"status": "success" if success else "failed"}
        
        
    @_log_call
    def run_reconciliation_pipeline(
        self,
        run_id: str,
        ledger_path: Optional[str],
        bank_path: str,
        run_name: Optional[str] = None,
        date_format: str = "%d-%m-%Y",
        ledger_data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        bank_name: Optional[str] = None,
        enable_ai_matching: bool = True,
    ) -> Dict[str, Any]:
        """
        Full pipeline: load files → reconcile → persist → generate report.
        
        Deliberately raises on failure rather than swallowing into a celery
        retry — retry semantics belong to the @app.task wrapper (which has
        access to `self.retry`/`self.request.retries`), not to this service.
        The wrapper is responsible for catching exceptions from this method
        and deciding whether/how to retry; see the module docstring at the
        bottom of this file for the expected wrapper shape.
        """
        if ledger_data is None and not ledger_path:
            raise ValueError("ledger_path or ledger_data is required")

        print(f"DEBUG: Task received! run_id={run_id} Processing: {ledger_path or 'in-memory ledger'}")
        
        if ledger_data is None:
            ledger_data = load_ledger(filepath=ledger_path, date_format=date_format)
        bank_data = load_bank_statement(filepath=bank_path)
        if bank_name:
            bank_data["bank_name"] = bank_name
            for record in bank_data.get("records", []):
                record.bank_name = bank_name
        
        gl_records = ledger_data.get("records", [])
        bank_records = bank_data.get("records", [])
        
        statements_list = self._serialize_for_celery(bank_records)
        ledgers_list = self._serialize_for_celery(gl_records)
        
        db_run_id = None
        try:
            self.bank_rec_service.persist_run_inputs(
                celery_task_id=run_id,
                user_id=user_id,
                run_name=run_name,
                bank_name=bank_data.get("bank_name"),
                template_version=bank_data.get("template_version"),
                ledger_source=ledger_data.get("source"),
                bank_csv_path=bank_path,
                ledger_csv_path=ledger_path,
                statements_data=statements_list,
                ledgers_data=ledgers_list,
            )
            
            run_row = self.result_service.find_run(run_id, user_id)
            if run_row is None:
                raise RuntimeError(
                    f"Run {run_id} was persisted but could not be retrieved"
                )
            db_run_id = run_row.id

        except Exception as e:
            raise RuntimeError(
                f"DB run creation/persistence failed for run_id={run_id}: {e}"
            ) from e
                    
        
        all_warnings = ledger_data.get("war")
        all_warnings = ledger_data.get("warnings", []) + bank_data.get("warnings", [])
        print(f"[bank-rec-pipeline] run_id={run_id} enable_ai_matching={enable_ai_matching}")
        result = reconcile(
            config=self.config,
            ledger_result=ledger_data,
            bank_result=bank_data,
            all_warnings=all_warnings,
            enable_ai_matching=enable_ai_matching,
        )
        result["ai_matching_enabled"] = enable_ai_matching
        result.setdefault("summary", {})["ai_matching_enabled"] = enable_ai_matching
        
        all_matches = self._collect_all_matches(result)
        matches_list = self._serialize_for_celery(all_matches)
        raw_ignored = self._deep_serialize(result.get("IGNORED_METADATA", []))
        
        for item in raw_ignored:
            if not isinstance(item, dict):
                continue
            
            if "ledger_id" in item:
                item["row_ref"] = item.pop("ledger_id")
            elif "row_index" in item:
                item["row_ref"] = str(item.pop("row_index"))
                
        ignored_list = self._serialize_for_celery(raw_ignored)
        audit_list = self._serialize_for_celery(result.get("AUDIT_INVESTIGATION", []))
        
        # print("\n\n" + "=" * 50)
        # print(f"CELERY WORKER: MATCHING COMPLETE for run_id={run_id}! PRINTING RESULTS:")
        # print_reconciliation_results(results=result)
        # print("=" * 50 + "\n\n")
        
        if db_run_id is not None:
            try:
                self.bank_rec_service.push_match_result_rows(
                    run_id=db_run_id,
                    timing_matches=result.get("RESIDUAL_TIMING_MATCHES", []),
                    split_matches=result.get("RESIDUAL_SPLIT_MATCHES", []),
                    suggested_journal_entries=result.get("SUGGESTED_JOURNAL_ENTRIES", []),
                    other_matches=all_matches,
                )
                self.bank_rec_service.update_run_summary(
                    run_id=db_run_id,
                    summary=result.get("summary", {})
                )
                
            except Exception as e:
                print(f"Match-result persistence failed for run_id={run_id}: {e}")
                
            if ignored_list:
                try:
                    if not self.bank_rec_service.push_ignored_records(ignored_data=ignored_list):
                        print(f"Ignored-record persistence failed for run_id={run_id}.")
                except Exception as e:
                    print(f"Ignored-record persistence failed for run_id={run_id}: {e}")
                    
            if audit_list:
                try:
                    if not self.bank_rec_service.push_audit_items(audit_data=audit_list):
                        print(f"Audit-item persistence failed for run_id={run_id}.")
                except Exception as e:
                    print(f"Audit-item persistence failed for run_id={run_id}: {e}")
                    
        
        report_name = self._report_filename(run_id)
        out_path = self._report_path(run_id)
        
        try:
            from .reports.bank_recon_xlsx import write_bank_recon_xlsx
            write_bank_recon_xlsx(result, gl_records, bank_records, out_path)
            report_ready = True
        except Exception as report_exc:
            print(f"Report generation failed for run_id={run_id}: {report_exc}")
            report_name = None
            report_ready = False
        
        
        if ledger_path:
            self._cleanup_input_files(ledger_path=ledger_path, bank_path=bank_path)
        elif os.path.exists(bank_path):
            os.remove(bank_path)
        
        safe_result = self._deep_serialize(result)
        if db_run_id is not None:
            updated = self.result_service.mark_run_status(
                run_id=run_id,
                status="success",
            )
            if not updated:
                raise RuntimeError(
                    f"Could not mark reconciliation run {run_id} as successful"
                )
        
        return {
            "status": "success",
            "run_id": run_id,
            "ai_matching_enabled": enable_ai_matching,
            "summary": safe_result.get("summary", {}),
            "matches_found": len(matches_list),
            "reconciliation_data": safe_result,
            "report_ready": report_ready,
            "report_file": report_name,
            "result_url": f"/run_result/{run_id}",
            "download_url": f"/download_report/run/{run_id}" if report_ready else None,
        }


class RunBill:
    def __init__(self) -> None:
        base = Base()
        self.db_manager = base.get_manager
        self.config = base.config
        self.ledger_service = PushLedgerData(db_manager=self.db_manager)
        
    
    @staticmethod
    def _default_profile(
        session: Session,
        user_id: str
    ) -> Optional[BusinessProfileModel]:
        return (
            session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id,
                BusinessProfileModel.is_default.is_(True)
            ).order_by(BusinessProfileModel.created_at).first()
        )

    @staticmethod
    def _normalized_gstin(gstin: Optional[str]) -> Optional[str]:
        value = "".join((gstin or "").split()).upper()
        return value or None

    @staticmethod
    def _resolve_bill_business(
        session: Session,
        user_id: str,
        gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        user = session.get(User, user_id)
        if user is None:
            return {"ok": False, "error": "User not found."}

        requested_gstin = RunBill._normalized_gstin(gstin)
        user_gstin = RunBill._normalized_gstin(user.gstin)

        if business_profile_id:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.id == business_profile_id,
                BusinessProfileModel.user_id == user_id,
            ).one_or_none()
            if profile is None:
                return {
                    "ok": False,
                    "error": "Business profile not found."
                }
            profile_gstin = RunBill._normalized_gstin(profile.gstin)
            if requested_gstin and requested_gstin != profile_gstin:
                return {
                    "ok": False,
                    "error": "GSTIN does not match the selected business profile.",
                }
            return {
                "ok": True,
                "gstin": profile_gstin,
                "business_profile_id": profile.id,
            }

        if requested_gstin:
            if requested_gstin == user_gstin:
                return {
                    "ok": True,
                    "gstin": user_gstin,
                    "business_profile_id": None,
                }

            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id,
                BusinessProfileModel.gstin == requested_gstin,
            ).one_or_none()
            if profile is None:
                return {
                    "ok": False,
                    "error": "GSTIN is not associated with this user.",
                }
            return {
                "ok": True,
                "gstin": requested_gstin,
                "business_profile_id": profile.id,
            }

        if user.user_type == UserType.INDIVIDUAL and user_gstin:
            return {
                "ok": True,
                "gstin": user_gstin,
                "business_profile_id": None,
            }

        profile = RunBill._default_profile(session, user_id)
        if profile is None:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id
            ).order_by(BusinessProfileModel.created_at).first()
        if profile is not None:
            return {
                "ok": True,
                "gstin": RunBill._normalized_gstin(profile.gstin),
                "business_profile_id": profile.id,
            }

        return {
            "ok": True,
            "gstin": user_gstin,
            "business_profile_id": None,
        }

    @_log_call
    def resolve_bill_business(
        self,
        user_id: str,
        gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.db_manager.run(
            lambda session: self._resolve_bill_business(
                session,
                user_id,
                gstin=gstin,
                business_profile_id=business_profile_id,
            )
        )

    @staticmethod
    def _profile_for_bill(
        session: Session,
        bill: BillModel,
    ) -> Optional[BusinessProfileModel]:
        if bill.business_profile_id:
            return session.query(BusinessProfileModel).filter(
                BusinessProfileModel.id == bill.business_profile_id,
                BusinessProfileModel.user_id == bill.user_id,
            ).one_or_none()
        if bill.business_gstin:
            profile = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == bill.user_id,
                BusinessProfileModel.gstin == bill.business_gstin,
            ).one_or_none()
            if profile is not None:
                return profile
        return RunBill._default_profile(session, bill.user_id)
    
    @staticmethod
    def _normalize_bill_dict(
        bill_dict: dict,
        fallback_direction: str,
        source_file: Optional[str] = None,
    ) -> dict:
        normalized = dict(bill_dict)
        document = bill_dict.get("document") or {}
        seller = (
            bill_dict.get("seller")
            or bill_dict.get("supplier")
            or bill_dict.get("vendor")
            or {}
        )
        buyer = bill_dict.get("buyer") or {}
        totals = bill_dict.get("totals") or {}
        tax_rates = bill_dict.get("tax_rates") or {}

        if document or totals or seller or buyer:
            return_type = document.get("return_type")
            return_type = {
                "sales_return": "credit_note",
                "purchase_return": "debit_note",
            }.get(return_type, return_type)
            fields = {
                "invoice_number": document.get("invoice_number"),
                "invoice_date"  : document.get("invoice_date"),
                "document_type" : document.get("document_type"),
                "invoice_type"  : document.get("invoice_type"),
                "return_type"   : return_type,
                "place_of_supply": document.get("place_of_supply"),
                "payment_mode"  : document.get("payment_mode"),
                "amount_in_words": document.get("amount_in_words"),
                "notes"         : document.get("notes"),
                "currency"      : document.get("currency"),
                "vendor_name"   : seller.get("name"),
                "vendor_gstin"  : seller.get("gstin"),
                "vendor_pan"    : seller.get("pan"),
                "vendor_address": seller.get("address"),
                "buyer_name"    : buyer.get("name"),
                "buyer_gstin"   : buyer.get("gstin"),
                "buyer_pan"     : buyer.get("pan"),
                "buyer_address" : buyer.get("address"),
                "subtotal"      : totals.get("subtotal"),
                "taxable_amount": totals.get("taxable_amount"),
                "discount"      : totals.get("discount"),
                "cgst_amount"   : totals.get("cgst_amount"),
                "sgst_amount"   : totals.get("sgst_amount"),
                "igst_amount"   : totals.get("igst_amount"),
                "cess_amount"   : totals.get("cess_amount"),
                "total_tax"     : totals.get("total_tax"),
                "other_charges" : totals.get("other_charges"),
                "round_off"     : totals.get("round_off"),
                "grand_total"   : totals.get("grand_total"),
                "cgst_rate"     : tax_rates.get("cgst"),
                "sgst_rate"     : tax_rates.get("sgst"),
                "igst_rate"     : tax_rates.get("igst"),
                "cess_rate"     : tax_rates.get("cess"),
            }
            for key, value in fields.items():
                if normalized.get(key) is None and value is not None:
                    normalized[key] = value

            items = []
            for item in bill_dict.get("items") or []:
                normalized_item = dict(item)
                if normalized_item.get("hsn_sac") is None:
                    normalized_item["hsn_sac"] = (
                        normalized_item.get("sac_code")
                        or normalized_item.get("hsn_code")
                    )
                if normalized_item.get("amount") is None:
                    normalized_item["amount"] = (
                        normalized_item.get("taxable_amount")
                        if normalized_item.get("taxable_amount") is not None
                        else normalized_item.get("total")
                    )
                items.append(normalized_item)
            normalized["items"] = items

        fallback = fallback_direction.strip().lower()
        if fallback not in {"input", "output"}:
            raise ValueError("fallback_direction must be 'input' or 'output'.")
        parser_direction = str(normalized.get("direction") or "").strip().lower()
        direction = {
            "sale": "output",
            "purchase": "input",
        }.get(parser_direction, fallback)

        normalized["direction"] = direction
        normalized["_direction"] = direction
        
        if "_status" not in normalized:
            normalized["_status"] = (
                "ok" if _safe_float(normalized.get("grand_total")) > 0 else "failed"
            )
        
        if source_file and "_source_file" not in normalized:
            normalized["_source_file"] = source_file
        
        return normalized
    
    
    @staticmethod
    def _run_ocr_and_extract(
        image_path: str,
        direction: str,
        gstin: Optional[str] = None
    ) -> dict:
        bill_dict = run_bill_extractor(
            file_path=image_path, 
            provided_gstin=gstin
        )
        return RunBill._normalize_bill_dict(
            bill_dict=bill_dict,
            source_file=image_path,
            fallback_direction=direction,
        )


    @_log_call
    def create_bill(
        self,
        user_id: str,
        direction: str,
        source_file: Optional[str] = None,
        raw_extracted_data: Optional[dict] = None,
        business_gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> str:
        def _op(session: Session) -> str:
            bill = BillModel(
                user_id=user_id,
                direction=direction,
                business_gstin=business_gstin,
                business_profile_id=business_profile_id,
                source_file=source_file,
                raw_extracted_data=raw_extracted_data,
                status="pending",
            )
            session.add(bill)
            session.flush()
            return bill.id

        return self.db_manager.run(_op)


    @_log_call
    def list_bills(
        self,
        user_id: str,
        status: Optional[str] = None,
        direction: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List a user's bills, optionally filtered by processing status or direction."""
        def _op(session: Session) -> Dict[str, Any]:
            query = session.query(BillModel).filter(BillModel.user_id == user_id)
            if status:
                query = query.filter(BillModel.status == status)
            if direction:
                query = query.filter(BillModel.direction == direction)

            bills = query.order_by(BillModel.created_at.desc()).limit(200).all()
            return {
                "count": len(bills),
                "bills": [
                    {
                        "id": bill.id,
                        "vendor_name": bill.vendor_name,
                        "invoice_number": bill.invoice_number,
                        "direction": bill.direction,
                        "business_gstin": bill.business_gstin,
                        "business_profile_id": bill.business_profile_id,
                        "bill_date": bill.bill_date.isoformat() if bill.bill_date else None,
                        "status": bill.status,
                        "error_message": bill.error_message,
                        "created_at": bill.created_at.isoformat() if bill.created_at else None,
                    }
                    for bill in bills
                ],
            }

        return self.db_manager.run(_op)
    
    
    @_log_call
    def process_bill(
        self,
        bill_id: str,
        gstin: Optional[str] = None,
    ) -> Dict[str, Any]:

        def _op(session: Session) -> Dict[str, Any]:
            bill = session.query(BillModel).filter(
                BillModel.id == bill_id
            ).first()
            if bill is None:
                return {
                    "status": "error",
                    "message": f"Bill {bill_id} not found"
                }

            try:
                if bill.business_gstin is None and bill.business_profile_id is None:
                    business = self._resolve_bill_business(
                        session,
                        bill.user_id,
                        gstin=gstin,
                    )
                    if not business["ok"]:
                        raise ValueError(business["error"])
                    bill.business_gstin = business["gstin"]
                    bill.business_profile_id = business["business_profile_id"]

                bill_dict = bill.raw_extracted_data
                if not bill_dict:
                    if not bill.source_file:
                        raise ValueError("Bill has neither raw_extracted_data nor source_file")

                    bill_dict = self._run_ocr_and_extract(
                        bill.source_file,
                        direction=bill.direction,
                        gstin=bill.business_gstin,
                    )
                    bill.raw_extracted_data = bill_dict
                    session.commit()
                
                else:
                    bill_dict = self._normalize_bill_dict(
                        bill_dict=bill_dict,
                        source_file=bill.source_file,
                        fallback_direction=bill.direction
                    )
                    bill.raw_extracted_data = bill_dict

                bill.invoice_number = bill.invoice_number or bill_dict.get("invoice_number")
                bill.vendor_name = bill.vendor_name or bill_dict.get("vendor_name")
                bill.direction = bill_dict.get("_direction", bill.direction or "input")

                journal_entry = JournalBuilder(bill=bill_dict).to_journal_entry()
                if journal_entry is None:
                    bill.status = "failed"
                    bill.error_message = "Could not build a journal entry from this bill (bad/incomplete extraction)."
                    session.commit()
                    return {
                        "status": "failed",
                        "bill_id": bill_id,
                        "direction": bill.direction,
                        "business_gstin": bill.business_gstin,
                        "reason": bill.error_message
                    }

                profile = self._profile_for_bill(session, bill)
                tds_engine = TDSEngine(
                    financial_year=fy_label_for_date(journal_entry.date),
                    deductor_tan=profile.tan if profile else None,
                    deductor_name=profile.legal_name if profile else None
                )

                identity = tds_engine.resolve_identity(bill=bill_dict)
                self.ledger_service.prime_tds_engine_aggregates(
                    user_id=bill.user_id,
                    deductee_name=bill_dict.get("vendor_name") or bill_dict.get("buyer_name") or "Unknown Vendor",
                    financial_year=tds_engine.financial_year,
                    tds_engine=tds_engine,
                    deductee_key=identity.key
                )

                tds_result = tds_engine.process_bill(
                    bill=bill_dict,
                    journal_entry=journal_entry
                )
                
                self.ledger_service.persist_tds_engine_aggregates(
                    user_id=bill.user_id,
                    financial_year=tds_engine.financial_year,
                    tds_engine=tds_engine,
                )

                journal_model = self.ledger_service.push_journal_entry(
                    user_id=bill.user_id,
                    journal_entry=tds_result.journal_entry,
                    bill=bill
                )
                if journal_model is None:
                    raise RuntimeError("Failed to persist journal entry")

                tds_model = None
                if tds_result.tds_applied and tds_result.tds_entry is not None:
                    tds_model = self.ledger_service.push_tds_entry(
                        user_id=bill.user_id,
                        tds_entry=tds_result.tds_entry,
                        journal_entry_model=journal_model,
                    )

                bill.status = "processed"
                bill.error_message = None
                session.commit()

                return {
                    "status": "success",
                    "bill_id": bill_id,
                    "journal_entry_id": journal_model.entry_id,
                    "direction": bill.direction,
                    "business_gstin": bill.business_gstin,
                    "business_profile_id": bill.business_profile_id,
                    "tds_applied": bool(tds_model),
                    "tds_entry_id": tds_model.entry_id if tds_model else None,
                    "warnings": tds_result.warnings,
                }

            except Exception as e:
                bill.status = "failed"
                bill.error_message = str(e)
                session.commit()
                raise
            
        return self.db_manager.run(_op)

        
        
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
                BillModel.direction == "output",
                BillModel.status == "processed",
                BillModel.bill_date >= start,
                BillModel.bill_date <= end
            ).all()

            return {
                "gstin": supplier_gstin or (profile.gstin if profile else None),
                "over_5cr": (
                    turnover_over_5cr if turnover_over_5cr is not None
                    else bool(profile.aato_over_5cr) if profile else False
                ),
                "profile_used": profile is not None,
                "bill_dicts": [
                    self._normalize_bill_dict(
                        bill_dict=dict(b.raw_extracted_data),
                        source_file=b.source_file,
                        fallback_direction=b.direction
                    ) for b in bills if b.raw_extracted_data
                ],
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
        unknown = sorted(set(opts) - RunBill._GSTR3B_OPTION_KEYS)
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
                    BillModel.direction == direction,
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
                    )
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
            from .reports.gstr3b_xlsx import write_gstr3b_xlsx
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


class FullRun:
    def __init__(self) -> None:
        base = Base()
        self.db_manager = base.get_manager
        self.config = base.config
        self.bull_pipeleine = RunBill()
        self.bank_rec_pipeline = RunBankRec()


    def run_full_pipeline(
        self,
        user_id: str,
        image_paths: List[str],
        bank_path: str,
        run_id: Optional[str] = None,
        direction: str = "input",
        gstin: Optional[str] = None,
        business_profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Process uploaded bills, form their bank-facing ledger, then reconcile it.

        Bills are deliberately persisted and journalised before reconciliation.
        The reconciliation ledger is rebuilt from those persisted journal
        entries, so it is an auditable representation of the database ledger.
        """
        if not user_id:
            raise ValueError("user_id is required")
        if direction not in {"input", "output"}:
            raise ValueError("direction must be 'input' or 'output'")
        if not image_paths:
            raise ValueError("at least one bill image is required")
        if not bank_path or not os.path.isfile(bank_path):
            raise ValueError("bank_path must reference an uploaded bank statement")

        business = self.bull_pipeleine.resolve_bill_business(
            user_id=user_id,
            gstin=gstin,
            business_profile_id=business_profile_id,
        )
        if not business["ok"]:
            raise ValueError(business["error"])
        gstin = business["gstin"]
        business_profile_id = business["business_profile_id"]

        run_id = run_id or uuid.uuid4().hex
        bill_results: List[Dict[str, Any]] = []
        processed_bill_ids: List[str] = []

        for image_path in image_paths:
            if not image_path or not os.path.isfile(image_path):
                bill_results.append({
                    "status": "failed",
                    "source_file": image_path,
                    "reason": "Uploaded bill file was not found",
                })
                continue

            try:
                extracted = self.bull_pipeleine._run_ocr_and_extract(
                    image_path,
                    direction=direction,
                    gstin=gstin
                )
                bill_id = self.bull_pipeleine.create_bill(
                    user_id=user_id,
                    direction=extracted.get("_direction", "input"),
                    source_file=image_path,
                    raw_extracted_data=extracted,
                    business_gstin=gstin,
                    business_profile_id=business_profile_id,
                )
                
                result = self.bull_pipeleine.process_bill(bill_id)
                bill_results.append(result)
                
                if result.get("status") == "success":
                    processed_bill_ids.append(bill_id)
                    
            except Exception as exc:
                bill_results.append({
                    "status": "failed",
                    "source_file": image_path,
                    "reason": str(exc),
                })

        if not processed_bill_ids:
            if os.path.exists(bank_path):
                os.remove(bank_path)
                
            raise RuntimeError("No uploaded bill produced a journal entry; reconciliation was not run")

        def _load_entries(session: Session):
            models = (
                session.query(JournalEntryModel)
                .options(joinedload(JournalEntryModel.lines))
                .filter(
                    JournalEntryModel.user_id == user_id,
                    JournalEntryModel.bill_id.in_(processed_bill_ids),
                )
                .order_by(JournalEntryModel.date.asc(), JournalEntryModel.id.asc())
                .all()
            )
            return RebuildServiceLedger.rebuild_journal_entries(models)

        journal_entries = self.db_manager.run(_load_entries)
        ledger_records = journal_entries_to_ledger_records(journal_entries)
        ledger_data = {
            "records": ledger_records,
            "source": "auto",
            "warnings": ([] if ledger_records else [
                "No uploaded bill has a Cash/Bank posting; ledger has no bank-reconcilable rows."
            ]),
        }

        reconciliation = self.bank_rec_pipeline.run_reconciliation_pipeline(
            run_id=run_id,
            ledger_path=None,
            bank_path=bank_path,
            ledger_data=ledger_data,
            user_id=user_id,
        )
        
        reconciliation["bills"] = bill_results
        reconciliation["processed_bills"] = len(processed_bill_ids)
        reconciliation["ledger_records_created"] = len(ledger_records)
        
        return reconciliation
