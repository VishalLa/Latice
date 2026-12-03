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
    }

    for target, methods in expected.items():
        assert methods <= _RPC_METHODS.get(target, set()), target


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
        "get_shared_run_bill",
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
