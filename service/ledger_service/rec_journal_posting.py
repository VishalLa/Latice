from __future__ import annotations

import uuid
from datetime import date as date_
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from schema import AccountGroup
from matcher import JournalAccountMemory, MatchMemory, SQLAlchemyBackend
from database import BusinessProfileModel
from database import (
    DatabaseManager,
    LedgerFormatModel,
    ReconciliationRunModel,
    BankStatementModel,
    MatchResultModel,
    JournalEntryModel,
    JournalLineModel
)

from ..utils.helper import _log_db_errors, _safe_float


class RecJournalPosting:
    
    _KEYWORD_GROUPS = [
        (("bank charges", "amc", "service charge", "fee"), AccountGroup.INDIRECT_EXPENSES),
        (("interest received", "interest income"),         AccountGroup.INDIRECT_INCOME),
        (("interest paid",),                               AccountGroup.INDIRECT_EXPENSES),
        (("suspense",),                                    AccountGroup.CURRENT_ASSETS),
        (("bank",),                                        AccountGroup.BANK_ACCOUNTS),
    ]

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db_manager = db_manager
    
    
    def _infer_account_group(
        self,
        account_name: str,
        dr_cr: str
    ) -> AccountGroup:
        name_lower = (account_name or "").lower()
        for keywords, group in self._KEYWORD_GROUPS:
            if any(k in name_lower for k in keywords):
                return group
            
        return AccountGroup.SUNDRY_CREDITORS if dr_cr == "Cr" else AccountGroup.SUNDRY_DEBTORS
    
    
    @_log_db_errors("approving and posting journal entries")
    def approve_journal_entries(
        self,
        approved_entries: List[Dict[str, Any]],
        user_id: str,
        run_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        approved_entries: the SUGGESTED_JOURNAL_ENTRIES drafts, each with an
        added/edited "status" field ("APPROVED" | "MODIFIED" | "REJECTED") from
        the human reviewer. Only APPROVED/MODIFIED entries get posted;
        REJECTED (or missing status) entries are skipped.
        """
        
        def _op(session: Session) -> Dict[str, Any]:
            posted, skipped, errors = 0, 0, []
            
            for entry in approved_entries:
                status = str(entry.get("status", "")).upper()
                if status not in {"APPROVED", "MODIFIED"}:
                    skipped += 1
                    continue
                
                dr_account = str(entry.get("debit_account", "")).strip()
                cr_account = str(entry.get("credit_account", "")).strip()
                amount     = _safe_float(entry.get("amount"))
                narration  = str(entry.get("entry_narrative") or entry.get("narration") or "").strip()
                bank_id    = entry.get("bank_id")
                entry_date = entry.get("date")
                
                if not dr_account or not cr_account or not amount:
                    errors.append(
                        f"Entry bank_id={bank_id}: missing debit_account, credit_account, "
                        f"or amount - skipped."
                    )
                    skipped += 1
                    continue
                
                try:
                    parsed_date = date_.fromisoformat(entry_date) if entry_date else date_.today()
                except ValueError:
                    parsed_date = date_.today()
                    
                try:
                    with session.begin_nested():
                        je = JournalEntryModel(
                            entry_id=str(uuid.uuid4())[:8].upper(),
                            user_id=user_id,
                            date=parsed_date,
                            voucher_type="Bank Reconciliation Adjustment",
                            narration=narration or f"Bank reconciliation entry - bank row {bank_id}",
                            direction=None,
                            source_reconciliation_run_id=run_id,
                        )
                        
                        je.lines.append(JournalLineModel(
                            account_name=dr_account,
                            account_group=self._infer_account_group(dr_account, "Dr").value,
                            dr_cr="Dr",
                            amount=amount,
                            narration=narration,
                        ))
                        
                        je.lines.append(JournalLineModel(
                            account_name=cr_account,
                            account_group=self._infer_account_group(cr_account, "Cr").value,
                            dr_cr="Cr",
                            amount=amount,
                            narration=narration,
                        ))
                        
                        session.add(je)
                        session.flush()

                        if run_id is not None:
                            bank_row = session.query(BankStatementModel).filter_by(
                                run_id=run_id,
                                row_index=bank_id,
                            ).first()
                        else:
                            bank_row = None
                        narration_for_memory = (
                            bank_row.narration if bank_row is not None
                            else str(entry.get("narration") or "").strip()
                        )
                        if bank_row is not None:
                            direction_for_memory = (
                                "out" if (bank_row.debit_amount or 0) > 0
                                else "in" if (bank_row.credit_amount or 0) > 0
                                else "unknown"
                            )
                        else:
                            direction_for_memory = str(entry.get("direction") or "unknown")
                        counter_account = dr_account if direction_for_memory == "out" else cr_account
                        if direction_for_memory in {"out", "in"}:
                            JournalAccountMemory.remember_in_session(
                                session=session,
                                user_id=user_id,
                                narration=narration_for_memory,
                                direction=direction_for_memory,
                                counter_account=counter_account,
                            )

                        if run_id is not None:
                            self._mark_draft_posted_internal(session, run_id, bank_id, je.id)

                    posted += 1

                except SQLAlchemyError as exc:
                    errors.append(f"Entry bank_id={bank_id}: {exc}")
                    skipped += 1
                    continue

            return {"posted": posted, "skipped": skipped, "errors": errors}

        return self.db_manager.run(_op)


    @_log_db_errors("reviewing reconciliation matches")
    def review_reconciliation_matches(
        self,
        reviewed_matches: List[Dict[str, Any]],
        user_id: str,
        run_id: int,
    ) -> Dict[str, Any]:
        """Apply approval, rejection, or ledger correction to stored matches."""

        def _op(session: Session) -> Dict[str, Any]:
            run = session.query(ReconciliationRunModel).filter_by(
                id=run_id, user_id=user_id
            ).first()
            if run is None:
                raise LookupError("Reconciliation run was not found for this user")

            decisions = []
            errors = []
            for decision in reviewed_matches:
                action = str(decision.get("status", "")).upper()
                if action not in {"APPROVED", "REJECTED", "MODIFIED"}:
                    errors.append("Each match status must be APPROVED, REJECTED, or MODIFIED.")
                    continue

                bank_id = decision.get("bank_id")
                ledger_id = str(decision.get("ledger_id") or "")
                query = (
                    session.query(MatchResultModel)
                    .join(BankStatementModel, MatchResultModel.bank_statement_id == BankStatementModel.id)
                    .filter(
                        MatchResultModel.run_id == run_id,
                        BankStatementModel.row_index == bank_id,
                        MatchResultModel.match_type.in_(["exact", "fuzzy", "ai", "memory"]),
                    )
                )
                if ledger_id:
                    query = query.join(
                        LedgerFormatModel,
                        MatchResultModel.ledger_format_id == LedgerFormatModel.id,
                    ).filter(LedgerFormatModel.ledger_id == ledger_id)
                match_row = query.first()
                if match_row is None:
                    errors.append(f"No stored match found for bank_id={bank_id}, ledger_id={ledger_id}.")
                    continue

                bank_row = match_row.bank_statement
                original_ledger = match_row.ledger_format
                corrected_ledger = None
                if action == "MODIFIED":
                    corrected_id = str(decision.get("corrected_ledger_id") or "")
                    if not corrected_id:
                        errors.append(f"Match bank_id={bank_id}: corrected_ledger_id is required.")
                        continue
                    corrected_ledger = session.query(LedgerFormatModel).filter_by(
                        run_id=run_id, ledger_id=corrected_id
                    ).first()
                    if corrected_ledger is None:
                        errors.append(
                            f"Match bank_id={bank_id}: corrected ledger row {corrected_id!r} was not found."
                        )
                        continue
                    match_row.ledger_format_id = corrected_ledger.id
                    match_row.ledger_id = corrected_ledger.ledger_id
                    match_row.review_status = "approved"
                    match_row.details = (match_row.details or "") + " | HUMAN CORRECTED"
                elif action == "APPROVED":
                    match_row.review_status = "approved"
                    match_row.details = (match_row.details or "") + " | HUMAN APPROVED"
                else:
                    match_row.review_status = "rejected"
                    match_row.details = (match_row.details or "") + " | HUMAN REJECTED"

                decisions.append((
                    action,
                    bank_row.narration if bank_row else "",
                    original_ledger.account_name if original_ledger else "",
                    corrected_ledger.account_name if corrected_ledger else None,
                ))

            return {"reviewed": len(decisions), "errors": errors, "decisions": decisions}

        result = self.db_manager.run(_op)
        if result["decisions"]:
            memory = MatchMemory(
                backend=SQLAlchemyBackend(
                    self.db_manager.new_session,
                    user_id=user_id,
                    business_profile_id=None,
                ),
                business_names=JournalAccountMemory(
                    self.db_manager.new_session, user_id=user_id
                ).business_names,
            )
            for action, narration, old_ledger_name, corrected_ledger_name in result.pop("decisions"):
                if action in {"REJECTED", "MODIFIED"}:
                    memory.reject_match(old_ledger_name, narration)
                if action in {"APPROVED", "MODIFIED"}:
                    ledger_name = corrected_ledger_name or old_ledger_name
                    memory.record_match(
                        ledger_name,
                        narration,
                        match_phase="approved",
                        adjustment_type=None,
                    )
            memory.save()
        else:
            result.pop("decisions", None)
        return result


    @_log_db_errors("marking reconciliation draft as posted")
    def _mark_draft_posted_internal(
        self,
        session: Session,
        run_id: int,
        bank_id: Any,
        journal_entry_id: int
    ) -> None:
        """
        Flags the MatchResultModel row (match_type="residual_draft") for
        this bank row as posted, so it doesn't show up as still-pending in the
        review UI, and links it back to the JournalEntryModel it produced.
        """
        bank_row = (
            session.query(BankStatementModel)
            .filter_by(run_id=run_id, row_index=bank_id)
            .first()
        )
        if bank_row is None:
            return

        mr = (
            session.query(MatchResultModel)
            .filter_by(run_id=run_id, match_type="residual_draft", bank_statement_id=bank_row.id)
            .first()
        )
        if mr is None:
            return

        mr.details = (mr.details or "") + "  | POSTED"

