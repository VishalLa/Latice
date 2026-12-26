from __future__ import annotations

import os
import uuid
from typing import Optional, Any, List, Dict

from sqlalchemy.orm import Session, joinedload

from database import JournalEntryModel
from schema import journal_entries_to_ledger_records

from .rec_pipeline import RunBankRec
from .bill.bill_pipeline import RunBill

from ..ledger_service.rebuild_service_ledger import RebuildServiceLedger
from .._base import Base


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
            business_profile_id=business_profile_id,
        )
        
        reconciliation["bills"] = bill_results
        reconciliation["processed_bills"] = len(processed_bill_ids)
        reconciliation["ledger_records_created"] = len(ledger_records)
        
        return reconciliation
