from __future__ import annotations

import os
import dataclasses
from typing import Optional, Any, List, Dict

from matcher import MatchMemory, reconcile
from matcher import JournalAccountMemory, SQLAlchemyBackend
from entry_point import (
    load_bank_statement,
    load_ledger
)

from ..bank_rec_service.store_bank_rec_data import PushBankRecData
from ..bank_rec_service.run_result_service_bank_rec import ResultBankRec

from .._base import Base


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
    
    
    def process_post_data(
        self, 
        matches_data: List[Dict[str, Any]], 
        ignored_data: List[Dict[str, Any]], 
        audit_data: List[Dict[str, Any]],
        run_id: Optional[str] = None,
    ) -> Dict[str, str]:
        success = self.bank_rec_service.push_reconciliation_results(
            matches_data=matches_data,
            ignored_data=ignored_data,
            audit_data=audit_data,
            run_id=run_id,
        )
        return {"status": "success" if success else "failed"}
        
        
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
        business_profile_id: Optional[str] = None,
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
        memory = None
        journal_account_memory = None
        if user_id:
            journal_account_memory = JournalAccountMemory(
                self.db_manager.new_session,
                user_id=user_id,
            )
            memory = MatchMemory(backend=SQLAlchemyBackend(
                self.db_manager.new_session,
                user_id=user_id,
                business_profile_id=None,
            ), business_names=journal_account_memory.business_names)
        result = reconcile(
            config=self.config,
            ledger_result=ledger_data,
            bank_result=bank_data,
            all_warnings=all_warnings,
            enable_ai_matching=enable_ai_matching,
            memory=memory,
            journal_account_memory=journal_account_memory,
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
                if memory is not None:
                    memory.save()
                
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
            from ..reports.bank_recon_xlsx import write_bank_recon_xlsx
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
