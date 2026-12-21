from __future__ import annotations

from types import SimpleNamespace


def test_rpc_whitelist_includes_firm_profile_itc_and_payment_methods(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    from app.shared.settings import get_settings

    get_settings.cache_clear()
    from service.task.tasks import _RPC_METHODS

    expected = {
        "firm": {
            "list_firms", "create_firm", "update_firm", "list_members", "add_member",
            "change_role", "remove_member", "list_clients", "create_client", "update_client",
            "assign_client", "unassign_client", "portfolio_dashboard", "list_audit",
            "verify_audit", "list_approvals", "get_approval", "submit_for_review", "review", "reopen",
        },
        "profile": {"list_profiles", "get_profile", "create_profile", "update_profile", "delete_profile"},
        "itc": {"ledger_summary", "list_periods", "get_period", "uncommit_period", "list_invoices", "reset_invoice", "list_events"},
        "payment": {"list_payments", "delete_payment", "suggest", "confirm", "record_manual", "auto_link"},
        "generate_gstr": {"generate_gstr1", "generate_gstr3b"},
        "scan_bill": {"process_stored_bills"},
    }

    for target, methods in expected.items():
        assert methods <= _RPC_METHODS.get(target, set()), target


def test_generate_gstr_rpc_passes_iso_period_dates_as_strings(monkeypatch):
    from service.task import tasks

    calls = {}

    def generate_gstr1(**kwargs):
        calls.update(kwargs)
        return {"status": "success"}

    monkeypatch.setattr(
        tasks,
        "_get_service_instance",
        lambda target: SimpleNamespace(generate_gstr1=generate_gstr1),
    )

    result = tasks._run_api_call(
        "generate_gstr.generate_gstr1",
        {
            "user_id": "u1",
            "period_label": "Jun-2025",
            "period_start": "2025-06-01",
            "period_end": "2025-06-30",
        },
    )

    assert result == {"status": "success"}
    assert calls["period_start"] == "2025-06-01"
    assert calls["period_end"] == "2025-06-30"


def test_scan_bill_rpc_dispatches_to_scan_service(monkeypatch, caplog):
    import logging

    from service.task import tasks

    caplog.set_level(logging.INFO, logger=tasks.__name__)
    calls = {}

    def process_stored_bills(**kwargs):
        calls.update(kwargs)
        return {"accepted": [], "rejected": []}

    monkeypatch.setattr(
        tasks,
        "_get_service_instance",
        lambda target: SimpleNamespace(
            process_stored_bills=process_stored_bills
        ) if target == "scan_bill" else None,
    )

    result = tasks._run_api_call(
        "scan_bill.process_stored_bills",
        {
            "uploads": [{"file_ref": "bill-scan-inbox/s/u", "filename": "b.png"}],
            "user_id": "u1",
            "direction": "input",
            "business_gstin": None,
            "business_profile_id": None,
        },
    )

    assert result == {"accepted": [], "rejected": []}
    assert calls["user_id"] == "u1"
    assert calls["uploads"][0]["file_ref"] == "bill-scan-inbox/s/u"
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == tasks.__name__
    ] == ["Service operation scan_bill.process_stored_bills"]


def test_scan_bill_service_factory_uses_run_bill_and_task_enqueue(monkeypatch):
    from service.task import tasks

    bill_pipeline = object()
    instance = object()
    calls = {}

    def fake_scan_bill(pipeline, *, enqueue):
        calls["pipeline"] = pipeline
        calls["enqueue"] = enqueue
        return instance

    monkeypatch.setattr(tasks, "Base", lambda: SimpleNamespace(get_manager=object()))
    monkeypatch.setattr(tasks, "RunBill", lambda: bill_pipeline)
    monkeypatch.setattr(tasks, "ScanBill", fake_scan_bill)
    tasks._get_service_instance.cache_clear()
    try:
        assert tasks._get_service_instance("scan_bill") is instance
    finally:
        tasks._get_service_instance.cache_clear()

    assert calls["pipeline"] is bill_pipeline
    assert callable(calls["enqueue"])


def test_database_error_decorator_only_logs_database_failures(caplog):
    import logging

    import pytest
    from sqlalchemy.exc import SQLAlchemyError

    from service.utils.helper import _log_db_errors

    @_log_db_errors("loading test data")
    def successful_database_operation():
        return "ok"

    @_log_db_errors("loading test data")
    def failed_database_operation():
        raise SQLAlchemyError("database unavailable")

    caplog.set_level(logging.INFO, logger="service.utils.helper")
    assert successful_database_operation() == "ok"
    assert caplog.records == []

    with pytest.raises(SQLAlchemyError, match="database unavailable"):
        failed_database_operation()
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "service.utils.helper"
    ] == ["Database error while loading test data"]


def test_generate_gstr_rpc_service_factory_injects_database_manager(monkeypatch):
    from service.task import tasks

    manager = object()
    instance = object()
    monkeypatch.setattr(
        tasks,
        "Base",
        lambda: SimpleNamespace(get_manager=manager),
    )
    monkeypatch.setattr(
        tasks,
        "GenerateGSTR",
        lambda db_manager: instance if db_manager is manager else None,
    )
    tasks._get_service_instance.cache_clear()
    try:
        assert tasks._get_service_instance("generate_gstr") is instance
    finally:
        tasks._get_service_instance.cache_clear()


def test_gstr1_task_generates_report_after_building_return(monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", "/tmp/latice-stage1-reports")
    from app.shared.settings import get_settings

    get_settings.cache_clear()
    from service.task import bill_tasks, report_tasks

    generated = {
        "status": "success",
        "period_label": "Jun-2025",
        "totals": {"total_taxable": 100.0},
    }
    generation_calls = []
    export_calls = []

    monkeypatch.setattr(
        bill_tasks,
        "get_shared_generate_gstr",
        lambda: SimpleNamespace(
            generate_gstr1=lambda **kwargs: generation_calls.append(kwargs)
            or generated.copy()
        ),
    )
    monkeypatch.setattr(
        report_tasks,
        "get_generate_report_service",
        lambda: SimpleNamespace(
            export_gstr1_report=lambda **kwargs: export_calls.append(kwargs)
            or ("/safe/reports/gstr1_Jun-2025.xlsx", True)
        ),
    )

    result = bill_tasks.generate_gstr1.run(
        user_id="u1",
        period_label="Jun-2025",
        period_start="2025-06-01",
        period_end="2025-06-30",
    )

    assert generation_calls == [{
        "user_id": "u1",
        "period_label": "Jun-2025",
        "period_start": "2025-06-01",
        "period_end": "2025-06-30",
    }]
    assert export_calls == [{"period_label": "Jun-2025", "owner_id": "u1"}]
    assert result["status"] == "success"
    assert result["file_path"] == "/safe/reports/gstr1_Jun-2025.xlsx"


def test_gstr3b_task_exports_workbook_and_returns_generic_download_key(monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", "/tmp/latice-stage1-reports")
    from app.shared.settings import get_settings

    get_settings.cache_clear()
    from service.task import bill_tasks, report_tasks

    generated = {
        "status": "success",
        "period_label": "Jun-2025",
        "gstr3b": {"period_label": "Jun-2025", "summary": {}},
        "reconciliation": {"rows": []},
        "workbook_path": None,
    }
    export_calls = []

    monkeypatch.setattr(
        bill_tasks,
        "get_shared_generate_gstr",
        lambda: SimpleNamespace(generate_gstr3b=lambda **_: generated.copy()),
    )
    monkeypatch.setattr(
        report_tasks,
        "get_generate_report_service",
        lambda: SimpleNamespace(
            export_gstr3b_report=lambda **kwargs: export_calls.append(kwargs)
            or ("/safe/reports/gstr3b_u1_Jun-2025.xlsx", True)
        ),
    )

    result = bill_tasks.generate_gstr3b.run(
        user_id="u1",
        period_label="Jun-2025",
        period_start="2025-06-01",
        period_end="2025-06-30",
    )

    assert export_calls == [{
        "result": generated["gstr3b"],
        "recon": generated["reconciliation"],
        "owner_id": "u1",
    }]
    assert result["status"] == "success"
    assert result["file_path"] == "/safe/reports/gstr3b_u1_Jun-2025.xlsx"
