from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

GSTIN = "27AAPFU0939F1ZV"

@pytest.fixture()
def env(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("celery")
    pytest.importorskip("flask_cors")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "SECRET_KEY": "s" * 40, "JWT_SECRET_KEY": "j" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s"),
                        "DEBUG": "true", "RATELIMIT_ENABLED": "false"}.items():
        monkeypatch.setenv(name, value)
    try:
        import app as appmod
        from api import _scope
        from api.v1 import bank_rec_api, bills_api, itc_api, pipeline_api, report_api
        from database import DatabaseManager
        from Backend.database.tables.user import User
        from flask_jwt_extended import create_access_token
        from service.firm_service.firm_service import FirmService
        from service.ledger_service.itc_service import ItcLedgerService
    except ImportError as exc:
        pytest.skip(f"application not importable here: {exc}")

    db = DatabaseManager(f"sqlite:///{tmp_path / 'r.db'}")
    db.init_db()
    for uid in ("owner", "prep", "rev", "viewer", "stranger"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid, email=f"{uid}@x.in")))
    firm_svc, itc_svc = FirmService(db), ItcLedgerService(db)

    class Env:
        pass
    e = Env()
    e.db, e.firm_svc, e.itc_svc = db, firm_svc, itc_svc
    e.calls = []                                   

    class FirmClient:                           
        def __getattr__(self, name):
            method = getattr(firm_svc, name)
            return lambda **kw: json.loads(json.dumps(method(**kw)))

    class Task:
        id = "task-1"

    def enqueue(task_name, *, args=None, kwargs=None, task_id=None):
        if task_name == "service.api_call":      
            operation, arguments = args
            getattr(firm_svc, operation.split(".", 1)[1])(**arguments)
        else:
            e.calls.append((task_name, args, kwargs))
        return Task()

    monkeypatch.setattr(_scope, "_firm", FirmClient())
    monkeypatch.setattr(_scope, "enqueue_task", enqueue)
    monkeypatch.setattr(report_api, "enqueue_task", enqueue)
    monkeypatch.setattr(pipeline_api, "enqueue_task", enqueue)

    class FakeRunBill:
        def list_bills(self, **kw):
            e.calls.append(("run_bill.list_bills", None, kw))
            return {"ok": True, "bills": []}

    class FakePosting:
        def approve_journal_entries(self, **kw):
            e.calls.append(("posting.approve_journal_entries", None, kw))
            return {"ok": True}

    class FakeResults:
        def find_run(self, run_id, user_id):
            e.calls.append(("results.find_run", None, {"run_id": run_id, "user_id": user_id}))
            return {"id": run_id}

    monkeypatch.setattr(bills_api, "_run_bill", FakeRunBill())
    monkeypatch.setattr(
        bills_api,
        "_user_service",
        SimpleNamespace(list_business_gstins=lambda **_: {"gstins": []}),
    )
    monkeypatch.setattr(bank_rec_api, "_services", lambda: (None, FakeResults(), FakePosting()))
    monkeypatch.setattr(itc_api, "_itc_service", lambda: itc_svc)

    flask_app = appmod.create_app()
    with flask_app.app_context():
        e.tokens = {uid: {"Authorization": f"Bearer {create_access_token(identity=uid)}"}
                    for uid in ("owner", "prep", "rev", "viewer", "stranger")}
    e.http = flask_app.test_client()

    def call(method, path, who, *, json_body=None, client=None):
        headers = dict(e.tokens[who])
        if client:
            headers["X-Client-Id"] = client
        return getattr(e.http, method)(path, headers=headers, json=json_body)
    e.call = call

    firm = firm_svc.create_firm(user_id="owner", name="Rao & Co")["firm"]["id"]
    for uid, role in (("prep", "preparer"), ("rev", "reviewer"), ("viewer", "viewer")):
        firm_svc.add_member(user_id="owner", firm_id=firm, role=role, member_user_id=uid)
    e.cid = firm_svc.create_client(user_id="owner", firm_id=firm, display_name="Acme", profile={"gstin": GSTIN})["client"]["client_id"]
    e.firm = firm
    yield e
    db.dispose()

def last(e, name):
    return next(c for c in reversed(e.calls) if c[0] == name)

GSTR1 = {"period_label": "Jun-2025", "period_start": "2025-06-01", "period_end": "2025-06-30"}

def approve_period(e, kind, period="Jun-2025"):
    if kind == "gstr3b":
        e.itc_svc.commit_period(user_id=e.cid, period_label=period, events=[], summary={"summary": {"x": 1}})
    else:
        from ledger import GSTR1Builder
        from service.ledger_service.store_ledger_data import PushLedgerData
        PushLedgerData(db_manager=e.db).replace_gstr1_period(user_id=e.cid, period_label=period, gstr1=GSTR1Builder([]).build(period))
    assert e.firm_svc.submit_for_review(actor_user_id="prep", client_id=e.cid, kind=kind, period_label=period)["ok"]
    assert e.firm_svc.review(actor_user_id="rev", client_id=e.cid, kind=kind, period_label=period, decision="approve")["ok"]

class TestRealRoutesAreScoped:
    def test_itc_period_list_calls_the_available_service_method(self, env):
        response = env.call("get", "/api/itc/periods", "viewer", client=env.cid)
        assert response.status_code == 200
        assert response.get_json()["periods"] == []

    def test_bills_list_uses_the_clients_workspace(self, env):
        assert env.call("get", "/api/bills", "viewer", client=env.cid).status_code == 200
        assert last(env, "run_bill.list_bills")[2]["user_id"] == env.cid
        env.call("get", "/api/bills", "viewer")
        assert last(env, "run_bill.list_bills")[2]["user_id"] == "viewer"               

    def test_bills_list_is_refused_for_outsiders(self, env):
        assert env.call("get", "/api/bills", "stranger", client=env.cid).status_code == 403
        assert not any(c[0] == "run_bill.list_bills" for c in env.calls)

    @pytest.mark.parametrize("who,status", [("viewer", 202), ("prep", 202), ("rev", 202), ("owner", 202), ("stranger", 403)])
    def test_report_exports_are_posts_but_only_need_view(self, env, who, status):
        res = env.call("post", "/api/reports/gstr1", who, json_body={"period_label": "Jun-2025"}, client=env.cid)
        assert res.status_code == status
        if status == 202:
            assert last(env, "tasks.generate_gstr1_reprot")[2]["user_id"] == env.cid

    def test_gstr1_generation_needs_prepare_and_runs_for_the_client(self, env):
        assert env.call("post", "/api/pipeline/gstr1", "viewer", json_body=GSTR1, client=env.cid).status_code == 403
        assert env.call("post", "/api/pipeline/gstr1", "rev", json_body=GSTR1, client=env.cid).status_code == 403
        res = env.call("post", "/api/pipeline/gstr1", "prep", json_body=GSTR1, client=env.cid)
        assert res.status_code == 202 and last(env, "tasks.generate_gstr1")[1][0] == env.cid
        assert res.get_json()["download_url"] == f"/api/reports/tasks/{res.get_json()['task_id']}/download"

    def test_gstr1_generation_for_oneself_is_unchanged(self, env):
        assert env.call("post", "/api/pipeline/gstr1", "viewer", json_body=GSTR1).status_code == 202
        assert last(env, "tasks.generate_gstr1")[1][0] == "viewer"

    def test_an_approved_gstr1_cannot_be_regenerated_until_reopened(self, env):
        approve_period(env, "gstr1")
        locked = env.call("post", "/api/pipeline/gstr1", "prep", json_body=GSTR1, client=env.cid)
        assert locked.status_code == 409 and "approved and locked" in locked.get_json()["error"]
        assert not any(c[0] == "tasks.generate_gstr1" for c in env.calls)            
        env.firm_svc.reopen(actor_user_id="rev", client_id=env.cid, kind="gstr1", period_label="Jun-2025", note="client sent a credit note")
        assert env.call("post", "/api/pipeline/gstr1", "prep", json_body=GSTR1, client=env.cid).status_code == 202

    def test_other_periods_are_not_locked_by_an_approved_one(self, env):
        approve_period(env, "gstr1")
        assert env.call("post", "/api/pipeline/gstr1", "prep", json_body={**GSTR1, "period_label": "Jul-2025"}, client=env.cid).status_code == 202

    def test_a_gstr3b_dry_run_needs_only_view_but_committing_needs_prepare(self, env):
        assert env.call("post", "/api/pipeline/gstr3b", "viewer", json_body=GSTR1, client=env.cid).status_code == 202
        assert last(env, "tasks.generate_gstr3b")[1][0] == env.cid
        assert env.call("post", "/api/pipeline/gstr3b", "viewer", json_body={**GSTR1, "commit": True}, client=env.cid).status_code == 403
        assert env.call("post", "/api/pipeline/gstr3b", "rev", json_body={**GSTR1, "commit": True}, client=env.cid).status_code == 403
        res = env.call("post", "/api/pipeline/gstr3b", "prep", json_body={**GSTR1, "commit": True}, client=env.cid)
        assert res.status_code == 202 and last(env, "tasks.generate_gstr3b")[2]["commit"] is True
        assert res.get_json()["download_url"] == f"/api/reports/tasks/{res.get_json()['task_id']}/download"

    def test_bill_upload_process_and_status_flow_succeeds(self, env, monkeypatch):
        from api.v1 import pipeline_api
        from database import BillModel, BusinessProfileModel
        from service.pipeline.bill.bill_pipeline import RunBill

        run_bill = RunBill.__new__(RunBill)
        run_bill.db_manager = env.db
        ledger_calls = {}
        profile = BusinessProfileModel(
            user_id="owner",
            legal_name="Owner Business",
            gstin=GSTIN,
            is_default=True,
        )
        env.db.run(lambda session: session.add(profile))

        class FakeLedgerData:
            def prime_tds_engine_aggregates(self, **kwargs):
                ledger_calls["deductee_key"] = kwargs["deductee_key"]

            def persist_tds_engine_aggregates(self, **_kwargs):
                pass

            def push_journal_entry(self, **_kwargs):
                return SimpleNamespace(entry_id="J-E2E-100")

            def push_tds_entry(self, **_kwargs):
                return SimpleNamespace(entry_id="TDS-E2E-100")

        run_bill.ledger_service = FakeLedgerData()
        statuses = {}

        def enqueue(task_name, *, args=None, kwargs=None, task_id=None):
            assert task_name == "tasks.process_bills"
            bill_id = args[0]
            try:
                statuses[bill_id] = (
                    "SUCCESS",
                    run_bill.process_bill(bill_id, args[1]),
                )
            except Exception as exc:
                statuses[bill_id] = ("FAILURE", exc)
            return SimpleNamespace(id=task_id or bill_id)

        monkeypatch.setattr(pipeline_api, "_get_run_bill", lambda: run_bill)
        monkeypatch.setattr(pipeline_api, "enqueue_task", enqueue)
        monkeypatch.setattr(
            pipeline_api,
            "AsyncResult",
            lambda task_id, **_: SimpleNamespace(
                state=statuses[task_id][0], result=statuses[task_id][1]
            ),
        )

        raw = {
            "direction": "input",
            "invoice_number": "E2E-100",
            "invoice_date": "10-06-2025",
            "vendor_name": "Sharma Associates",
            "taxable_amount": 90000,
            "grand_total": 90000,
            "cgst_amount": 0,
            "sgst_amount": 0,
            "igst_amount": 0,
            "narration": "professional fees",
            "account_name": "Professional Fees",
        }
        uploaded = env.http.post(
            "/api/pipeline/bills",
            headers=env.tokens["owner"],
            data={
                "direction": "input",
                "gstin": GSTIN,
                "business_profile_id": profile.id,
                "raw_data": json.dumps(raw),
            },
        )
        assert uploaded.status_code == 202
        bill_id = uploaded.get_json()["bill_id"]

        status = env.call("get", f"/api/pipeline/bills/{bill_id}/status", "owner")
        assert status.status_code == 200
        assert status.get_json()["state"] == "SUCCESS"
        assert status.get_json()["result"]["status"] == "success"
        assert isinstance(ledger_calls["deductee_key"], str)
        persisted = env.db.run(lambda session: session.query(BillModel).filter_by(id=bill_id).one())
        assert persisted.status == "processed"
        assert persisted.business_gstin == GSTIN
        assert persisted.business_profile_id == profile.id

    def test_a_gstr3b_commit_is_blocked_on_an_approved_period_but_a_dry_run_is_not(self, env):
        approve_period(env, "gstr3b")
        assert env.call("post", "/api/pipeline/gstr3b", "prep", json_body={**GSTR1, "commit": True}, client=env.cid).status_code == 409
        assert env.call("post", "/api/pipeline/gstr3b", "prep", json_body=GSTR1, client=env.cid).status_code == 202

    def test_the_commit_flag_must_be_a_boolean(self, env):
        assert env.call("post", "/api/pipeline/gstr3b", "prep", json_body={**GSTR1, "commit": "yes"}, client=env.cid).status_code == 400

    def test_approving_journal_entries_needs_the_approve_permission(self, env):
        url = "/api/bank-rec/reconciliation/run-1/journal-entries/approve"
        body = {"entries": [{"id": 1}]}
        assert env.call("post", url, "prep", json_body=body, client=env.cid).status_code == 403          
        assert env.call("post", url, "viewer", json_body=body, client=env.cid).status_code == 403
        assert env.call("post", url, "rev", json_body=body, client=env.cid).status_code == 200
        assert last(env, "posting.approve_journal_entries")[2]["user_id"] == env.cid
        assert last(env, "results.find_run")[2]["user_id"] == env.cid

    def test_approving_journal_entries_for_oneself_is_unchanged(self, env):
        url = "/api/bank-rec/reconciliation/run-1/journal-entries/approve"
        assert env.call("post", url, "prep", json_body={"entries": [{"id": 1}]}).status_code == 200
        assert last(env, "posting.approve_journal_entries")[2]["user_id"] == "prep"

    def test_uncommitting_an_approved_period_is_locked(self, env):
        approve_period(env, "gstr3b")
        assert env.call("delete", "/api/itc/periods/Jun-2025", "prep", client=env.cid).status_code == 409

    def test_writes_made_for_a_client_reach_the_audit_log(self, env):
        env.call("post", "/api/pipeline/gstr1", "prep", json_body=GSTR1, client=env.cid)
        env.call("get", "/api/bills", "prep", client=env.cid)                                            
        rows = env.firm_svc.list_audit(user_id="owner", firm_id=env.firm, action="POST")["entries"]
        assert len(rows) == 1 and rows[0]["actor_user_id"] == "prep" and rows[0]["client_user_id"] == env.cid
        assert "gstr1" in rows[0]["action"]
        assert env.firm_svc.verify_audit(user_id="owner", firm_id=env.firm)["verification"]["ok"]

    def test_every_data_route_refuses_a_header_pointing_at_someone_elses_client(self, env):
        probes = [("get", "/api/bills"), ("post", "/api/pipeline/gstr1"), ("post", "/api/reports/tds"),
                  ("post", "/api/pipeline/gstr3b"), ("get", "/api/itc/summary"), ("get", "/api/payments"), ("get", "/api/profile")]
        for method, path in probes:
            res = env.call(method, path, "stranger", json_body=GSTR1 if method == "post" else None, client=env.cid)
            assert res.status_code == 403, (method, path, res.status_code)
