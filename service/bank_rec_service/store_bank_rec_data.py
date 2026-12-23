from __future__ import annotations

from typing import List, Dict, Any, Optional

from sqlalchemy.orm import Session

from database import (
    DatabaseManager,

    LedgerSource,
    LedgerFormatModel,
    BankStatementModel,
    IgnoredMetadataRecordModel,
    AuditInvestigationItemModel,
    MatchPatternModel,
    MatchResultModel,
    ReconciliationRunModel,
)

from ..utils.helper import _log_db_errors, _coerce_date, _coerce_row_dates


class PushBankRecData:
    """
    Writes bank-reconciliation data to the database.

    The class is constructed once with a `DatabaseManager` (see
    session.py), which owns the dedicated db thread and its SQLAlchemy
    Session factory. `__init__` stores that manager on the instance so
    callers no longer pass a `Session` into every method -- each method
    builds its own small `fn(session)` closure internally and hands it to
    `self.db_manager.run(...)`, which is what actually opens the session,
    runs the work on the db thread, and commits/rolls back.

    Usage:

        db_manager = DatabaseManager(db_url)
        pusher = PushBankRecData(db_manager)

        run = pusher.create_run(bank_name="HDFC", template_version="v1")
        pusher.push_ledgers(ledgers_data=rows, run_id=run.id)
        pusher.push_bank_statements(statements_data=statements, run_id=run.id)

    A single `PushBankRecData` instance is safe to reuse (and share)
    across as many calls/threads as you like -- the underlying
    `DatabaseManager` is what serializes actual db work onto its worker
    thread.
    """

    def __init__(self, db_manager: DatabaseManager):
        self.db_manager = db_manager


    @staticmethod
    def _bank_statement_payload(
        data: Dict[str, Any],
        run_id: Optional[str]
    ) -> Dict[str, Any]:
        """Translate parsed schema field names to the database column names."""
        payload = _coerce_row_dates(data, ["date"])
        payload["debit"] = payload.pop("debit_amount", payload.get("debit", 0.0))
        payload["credit"] = payload.pop("credit_amount", payload.get("credit", 0.0))
        payload["run_id"] = run_id
        return payload


    @_log_db_errors("creating reconciliation run")
    def create_run(
        self,
        celery_task_id: Optional[str] = None,
        user_id: Optional[str] = None,
        bank_name: Optional[str] = None,
        template_version: Optional[str] = None,
        ledger_source: Optional[str] = None,
        bank_csv_path: Optional[str] = None,
        ledger_csv_path: Optional[str] = None,
        run_name: Optional[str] = None,
    ) -> ReconciliationRunModel:

        def _op(session: Session) -> ReconciliationRunModel:
            run = ReconciliationRunModel(
                celery_task_id=celery_task_id,
                name=run_name,
                user_id=user_id,
                bank_name=bank_name,
                template_version=template_version,
                ledger_source=ledger_source,
                bank_csv_path=bank_csv_path,
                ledger_csv_path=ledger_csv_path,
            )

            session.add(run)
            session.flush()
            session.refresh(run, attribute_names=["run_at"])
            return run

        return self.db_manager.run(_op)


    @_log_db_errors("updating run summary")
    def update_run_summary(
        self,
        run_id: str,
        summary: Dict[str, Any]
    ) -> bool:

        def _op(session: Session) -> bool:
            run = session.query(ReconciliationRunModel).filter_by(id=run_id).first()
            if run is None:
                print(f"update_run_summary: no run found for run_id={run_id}")
                return False

            column_names = (
                "ledger_records",
                "bank_records",
                "exact_matches",
                "fuzzy_matches",
                "ai_matches",
                "unreconciled_ledger",
                "unreconciled_bank",
            )

            for column_name in column_names:
                if column_name in summary and summary[column_name] is not None:
                    setattr(run, column_name, summary[column_name])

            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting bank statements")
    def push_bank_statements(
        self,
        statements_data: List[Dict[str, Any]],
        run_id: Optional[str] = None
    ) -> bool:

        def _op(session: Session) -> bool:
            db_statements = [
                BankStatementModel(**self._bank_statement_payload(data, run_id))
                for data in statements_data
            ]
            session.add_all(db_statements)
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting ledgers")
    def push_ledgers(
        self,
        ledgers_data: List[Dict[str, Any]],
        run_id: Optional[str] = None
    ) -> bool:

        def _op(session: Session) -> bool:
            db_ledgers = []

            for data in ledgers_data:
                if "source" in data and isinstance(data["source"], str):
                    data["source"] = LedgerSource(data["source"])

                data = _coerce_row_dates(data, ["transaction_date"])
                db_ledgers.append(LedgerFormatModel(**{**data, "run_id": run_id}))

            session.add_all(db_ledgers)
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting reconciliation data")
    def push_all_data(
        self,
        statements_data: List[Dict[str, Any]],
        ledgers_data: List[Dict[str, Any]],
        run_id: Optional[str] = None,
    ) -> bool:

        def _op(session: Session) -> bool:
            db_statements = [
                BankStatementModel(**self._bank_statement_payload(data, run_id))
                for data in statements_data
            ]

            db_ledgers = []
            for data in ledgers_data:
                if "source" in data and isinstance(data["source"], str):
                    data["source"] = LedgerSource(data["source"])

                data = _coerce_row_dates(data, ["transaction_date"])
                db_ledgers.append(LedgerFormatModel(**{**data, "run_id": run_id}))

            session.add_all(db_statements)
            session.add_all(db_ledgers)
            return True

        return self.db_manager.run(_op)

    @_log_db_errors("persisting reconciliation inputs")
    def persist_run_inputs(
        self,
        celery_task_id: str,
        user_id: str,
        run_name: Optional[str],
        bank_name: Optional[str],
        template_version: Optional[str],
        ledger_source: Optional[str],
        bank_csv_path: str,
        ledger_csv_path: str,
        statements_data: List[Dict[str, Any]],
        ledgers_data: List[Dict[str, Any]],
    ) -> str:
        """Create a run and its parsed inputs atomically and idempotently."""
        def _op(session: Session) -> str:
            existing = session.query(ReconciliationRunModel).filter_by(
                celery_task_id=celery_task_id
            ).one_or_none()
            if existing is not None:
                if existing.user_id != user_id:
                    raise ValueError("Reconciliation run owner does not match")

                stored_bank_count = session.query(BankStatementModel).filter_by(
                    run_id=existing.id
                ).count()
                stored_ledger_count = session.query(LedgerFormatModel).filter_by(
                    run_id=existing.id
                ).count()

                if (
                    stored_bank_count != len(statements_data)
                    or stored_ledger_count != len(ledgers_data)
                ):
                    raise RuntimeError(
                        f"Run {celery_task_id} exists with incomplete input records"
                    )

                return existing.id

            run = ReconciliationRunModel(
                celery_task_id=celery_task_id,
                name=run_name,
                user_id=user_id,
                bank_name=bank_name,
                template_version=template_version,
                ledger_source=ledger_source,
                bank_csv_path=bank_csv_path,
                ledger_csv_path=ledger_csv_path,
                ledger_records=len(ledgers_data),
                bank_records=len(statements_data),
                status="processing",
            )
            session.add(run)
            session.flush()

            session.add_all([
                BankStatementModel(**self._bank_statement_payload(item, run.id))
                for item in statements_data
            ])

            ledger_rows = []
            for item in ledgers_data:
                data = dict(item)
                source = data.get("source")

                if isinstance(source, str):
                    data["source"] = LedgerSource(source)

                data = _coerce_row_dates(data, ["transaction_date"])
                ledger_rows.append(LedgerFormatModel(**{**data, "run_id": run.id}))

            session.add_all(ledger_rows)
            return run.id

        return self.db_manager.run(_op)


    @_log_db_errors("inserting match results")
    def push_match_results(
        self,
        matches_data: List[Dict[str, Any]]
    ) -> bool:

        def _op(session: Session) -> bool:
            db_matches = [
                MatchPatternModel(**data)
                for data in matches_data
            ]
            session.add_all(db_matches)
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting match result rows")
    def push_match_result_rows(
        self,
        run_id: str,
        timing_matches: Optional[List[Dict[str, Any]]] = None,
        split_matches: Optional[List[Dict[str, Any]]] = None,
        suggested_journal_entries: Optional[List[Dict[str, Any]]] = None,
        other_matches: Optional[List[Dict[str, Any]]] = None,
        replace_existing: bool = False,
    ) -> bool:
        timing_matches = timing_matches or []
        split_matches = split_matches or []
        suggested_journal_entries = suggested_journal_entries or []
        other_matches = other_matches or []

        if not (timing_matches or split_matches or suggested_journal_entries or other_matches):
            if not replace_existing:
                return True

        def _op(session: Session) -> bool:
            if replace_existing:
                session.query(MatchResultModel).filter_by(run_id=run_id).delete(
                    synchronize_session=False
                )

            ledger_lookup: Dict[str, int] = {
                ledger_id: pk
                for pk, ledger_id in session.query(
                    LedgerFormatModel.id, LedgerFormatModel.ledger_id
                ).filter(LedgerFormatModel.run_id == run_id).all()
            }
            bank_lookup: Dict[int, int] = {
                row_index: pk
                for pk, row_index in session.query(
                    BankStatementModel.id, BankStatementModel.row_index
                ).filter(BankStatementModel.run_id == run_id).all()
            }

            unresolved: List[str] = []

            def resolve_ledger(business_key: Optional[str]) -> Optional[int]:
                if business_key is None:
                    return None

                fk = ledger_lookup.get(business_key)
                if fk is None:
                    unresolved.append(f"ledger_id={business_key!r}")

                return fk

            def resolve_bank(business_key: Any) -> Optional[int]:
                if business_key is None:
                    return None

                try:
                    business_key = int(business_key)
                except (TypeError, ValueError):
                    unresolved.append(f"bank_id={business_key!r} (not an int)")
                    return None

                fk = bank_lookup.get(business_key)
                if fk is None:
                    unresolved.append(f"bank_id={business_key!r}")

                return fk

            db_rows: List[MatchResultModel] = []

            def base_row(
                m: Dict[str, Any],
                match_type: str,
                ledger_fk,
                bank_fk,
                amount,
                details
            ) -> MatchResultModel:
                return MatchResultModel(
                    run_id=run_id,
                    ledger_format_id=ledger_fk,
                    bank_statement_id=bank_fk,
                    match_type=match_type,
                    review_status=m.get(
                        "review_status",
                        "unconfirmed" if match_type == "ai" else "automatic",
                    ),
                    adjustment_type=m.get("adjustment_type"),
                    confidence_score=str(m.get("confidence_score")) if m.get("confidence_score") is not None else None,
                    matched_amount=amount,
                    matched_date=_coerce_date(m.get("date")),
                    details=details,
                )

            def expand_and_add(
                m: Dict[str, Any],
                default_match_type: str
            ) -> None:
                match_type = m.get("match_phase", default_match_type)
                details = m.get("details")
                raw_ledger_id = m.get("ledger_id")
                raw_bank_id = m.get("bank_id")

                if "ledger_components" in m and "bank_components" in m:
                    component_note = (
                        (details + " " if details else "")
                        + "(many-to-many group component relation)"
                    )
                    for ledger_component in m["ledger_components"]:
                        for bank_component in m["bank_components"]:
                            db_rows.append(
                                base_row(
                                    m=m,
                                    match_type=match_type,
                                    ledger_fk=resolve_ledger(
                                        ledger_component.get(
                                            "ledger_id", ledger_component.get("id")
                                        )
                                    ),
                                    bank_fk=resolve_bank(
                                        bank_component.get(
                                            "bank_id", bank_component.get("id")
                                        )
                                    ),
                                    amount=None,
                                    details=component_note,
                                )
                            )
                    return

                if "ledger_components" in m:
                    bank_fk = resolve_bank(raw_bank_id)
                    for comp in m["ledger_components"]:
                        db_rows.append(
                            base_row(
                                m=m,
                                match_type=match_type,
                                ledger_fk=resolve_ledger(comp.get("ledger_id")),
                                bank_fk=bank_fk,
                                amount=comp.get("amount"),
                                details=details,
                            )
                        )
                    return

                if "bank_components" in m:
                    ledger_fk = resolve_ledger(raw_ledger_id)
                    for comp in m["bank_components"]:
                        db_rows.append(
                            base_row(
                                m=m,
                                match_type=match_type,
                                ledger_fk=ledger_fk,
                                bank_fk=resolve_bank(comp.get("bank_id")),
                                amount=comp.get("amount"),
                                details=details,
                            )
                        )
                    return

                ledger_parts = [p.strip() for p in str(raw_ledger_id).split(" & ")] if raw_ledger_id else [None]
                bank_parts = [p.strip() for p in str(raw_bank_id).split(" & ")] if raw_bank_id is not None else [None]
                if len(ledger_parts) == 1 and len(bank_parts) == 1:
                    db_rows.append(
                        base_row(
                            m, match_type, resolve_ledger(ledger_parts[0]), resolve_bank(bank_parts[0]),
                            m.get("amount"), details,
                        )
                    )
                    return

                joined_note = (
                    (details + " " if details else "")
                    + "(expanded from a joined multi-id match; per-row amount is the "
                    "combined total, not this row's individual share.)"
                )
                if len(bank_parts) == 1:
                    bank_fk = resolve_bank(bank_parts[0])
                    for lp in ledger_parts:
                        db_rows.append(
                            base_row(m, match_type, resolve_ledger(lp), bank_fk, m.get("amount"), joined_note)
                        )
                else:
                    ledger_fk = resolve_ledger(ledger_parts[0])
                    for bp in bank_parts:
                        db_rows.append(
                            base_row(m, match_type, ledger_fk, resolve_bank(bp), m.get("amount"), joined_note)
                        )

            for m in timing_matches:
                expand_and_add(m, "residual_timing")
            for m in split_matches:
                expand_and_add(m, "residual_split")
            for m in other_matches:
                expand_and_add(m, "match")

            for d in suggested_journal_entries:
                narrative = (
                    f"DRAFT ({d.get('status', 'pending_review')}, "
                    f"confidence {d.get('confidence')}, source {d.get('source')}): "
                    f"{d.get('debit_account')} Dr / {d.get('credit_account')} Cr - "
                    f"{d.get('entry_narrative')}"
                )
                db_rows.append(
                    MatchResultModel(
                        run_id=run_id,
                        ledger_format_id=None,
                        bank_statement_id=resolve_bank(d.get("bank_id")),
                        match_type="residual_draft",
                        review_status="pending_review",
                        adjustment_type=f"{d.get('debit_account')} Dr / {d.get('credit_account')} Cr",
                        confidence_score=str(d.get("confidence")) if d.get("confidence") is not None else None,
                        matched_amount=d.get("amount"),
                        details=narrative,
                    )
                )

            session.add_all(db_rows)

            if unresolved:
                print(
                    f"push_match_result_rows: writing {len(db_rows)} row(s) for run_id={run_id}, "
                    f"but {len(unresolved)} business key(s) could not be resolved to a DB row "
                    f"(row written with that side's FK left NULL): {unresolved[:10]}"
                    + (" ...(truncated)" if len(unresolved) > 10 else "")
                )
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting ignored records")
    def push_ignored_records(
        self,
        ignored_data: List[Dict[str, Any]],
        run_id: Optional[str] = None,
    ) -> bool:

        def _op(session: Session) -> bool:
            if run_id is not None:
                session.query(IgnoredMetadataRecordModel).filter_by(
                    run_id=run_id
                ).delete(synchronize_session=False)

            db_ignored = [
                IgnoredMetadataRecordModel(**{**data, "run_id": run_id})
                for data in ignored_data
            ]
            session.add_all(db_ignored)
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting audit items")
    def push_audit_items(
        self,
        audit_data: List[Dict[str, Any]],
        run_id: Optional[str] = None,
    ) -> bool:
        def _op(session: Session) -> bool:
            if run_id is not None:
                session.query(AuditInvestigationItemModel).filter_by(
                    run_id=run_id
                ).delete(synchronize_session=False)
            db_audit_items = [
                AuditInvestigationItemModel(**{**data, "run_id": run_id})
                for data in audit_data
            ]
            session.add_all(db_audit_items)
            return True

        return self.db_manager.run(_op)


    @_log_db_errors("inserting complete reconciliation results")
    def push_reconciliation_results(
        self,
        matches_data: List[Dict[str, Any]],
        ignored_data: List[Dict[str, Any]],
        audit_data: List[Dict[str, Any]],
        run_id: Optional[str] = None,
    ) -> bool:

        # MatchPatternModel is long-lived user memory. Per-run reconciliation
        # results belong in MatchResultModel and must be tied to their run.
        if matches_data:
            if run_id is None:
                return False
            if not self.push_match_result_rows(run_id=run_id, other_matches=matches_data):
                return False

        def _op(session: Session) -> bool:
            db_ignored = [
                IgnoredMetadataRecordModel(**{**data, "run_id": run_id})
                for data in ignored_data
            ]
            db_audit = [
                AuditInvestigationItemModel(**{**data, "run_id": run_id})
                for data in audit_data
            ]

            session.add_all(db_ignored)
            session.add_all(db_audit)

            return True

        return self.db_manager.run(_op)
