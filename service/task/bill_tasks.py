from __future__ import annotations

from typing import Optional, Any, Dict

from ..celery_app import celery_app
from ..gstr_service.generate_gstr import GenerateGSTR
from ..pipeline.bill.bill_pipeline import RunBill


_run_bill: Optional[RunBill] = None
_generate_gstr: Optional[GenerateGSTR] = None


def get_shared_run_bill() -> RunBill:
    global _run_bill
    if _run_bill is None:
        _run_bill = RunBill()
    return _run_bill


def get_shared_generate_gstr() -> GenerateGSTR:
    global _generate_gstr
    if _generate_gstr is None:
        _generate_gstr = GenerateGSTR(
            db_manager=get_shared_run_bill().db_manager
        )
    return _generate_gstr


@celery_app.task(
    bind=True,
    max_retries=3,
    name="tasks.process_bills"
)
def process_bill(
    self,
    bill_id: str,
    gstin: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        return get_shared_run_bill().process_bill(bill_id=bill_id, gstin=gstin)
    except Exception as exc:
        raise self.retry(exc=exc, countdown=10)


@celery_app.task(
    bind=True,
    max_retries=3,
    name="tasks.generate_gstr1"
)
def generate_gstr1(
    self,
    user_id: str,
    period_label: str,
    period_start: str,   # ISO "YYYY-MM-DD"
    period_end: str,     # ISO "YYYY-MM-DD"
) -> Dict[str, Any]:
    try:
        result = get_shared_generate_gstr().generate_gstr1(
            user_id=user_id,
            period_label=period_label,
            period_start=period_start,
            period_end=period_end
        )
        if result.get("status") != "success":
            return result

        from .report_tasks import get_generate_report_service

        path, is_ok = get_generate_report_service().export_gstr1_report(
            period_label=period_label,
            owner_id=user_id,
        )
        if not is_ok:
            return {"status": "error", "message": path}

        result["file_path"] = path
        return result
    except Exception as exc:
        raise self.retry(exc=exc, countdown=10)


@celery_app.task(
    bind=True,
    max_retries=3,
    name="tasks.generate_gstr3b"
)
def generate_gstr3b(
    self,
    user_id: str,
    period_label: str,
    period_start: str,   
    period_end: str,     
    gstr2b: Optional[Dict[str, Any]] = None,
    options: Optional[Dict[str, Any]] = None,
    commit: bool = False,
) -> Dict[str, Any]:
    try:
        result = get_shared_generate_gstr().generate_gstr3b(
            user_id=user_id,
            period_label=period_label,
            period_start=period_start,
            period_end=period_end,
            gstr2b=gstr2b,
            options=options,
            commit=commit,
        )
        if result.get("status") != "success":
            return result

        from .report_tasks import get_generate_report_service

        path, is_ok = get_generate_report_service().export_gstr3b_report(
            result=result["gstr3b"],
            recon=result.get("reconciliation"),
            owner_id=user_id,
        )
        if not is_ok:
            return {"status": "error", "message": path}

        result["file_path"] = path
        return result
    except Exception as exc:
        raise self.retry(exc=exc, countdown=10)

    
