from __future__ import annotations

import importlib
import json
import sys
import types
from datetime import date
from pathlib import Path

import pytest

GSTIN = "27AAPFU0939F1ZV"
ROOT = Path(__file__).resolve().parents[2]
_DATE_ARGS = {"as_on", "date_from", "date_to", "period_start", "period_end"}

@pytest.fixture()
def api(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("flask_jwt_extended")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s"),
                        "RATELIMIT_ENABLED": "false", "RATELIMIT_NORMAL": "1000 per minute",
                        "RATELIMIT_HEAVY": "1000 per hour", "RATELIMIT_DEFAULT": "1000 per minute"}.items():
        monkeypatch.setenv(name, value)
    from app.rate_limit import limiter
    from app.shared.settings import rate_limit_settings
    rate_limit_settings.cache_clear()
    limiter.reset()
    try:
        from database import DatabaseManager
        from Backend.database.tables.user import User
        from service.firm_service.firm_service import FirmService
        from service.ledger_service.itc_service import ItcLedgerService
        from service.payment_service import PaymentService
        from service.firm_service.profile_service import ProfileService
    except ImportError as exc:
        pytest.skip(f"service layer not importable here: {exc}")
    from flask import Flask
    from flask_jwt_extended import JWTManager, create_access_token

    db = DatabaseManager(f"sqlite:///{tmp_path / 'api.db'}")
    db.init_db()
    for uid in ("owner", "admin", "prep", "rev", "viewer", "stranger", "other_owner"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid, email=f"{uid}@x.in")))

    services = {"firm": FirmService(db), "profile": ProfileService(db), "itc": ItcLedgerService(db), "payment": PaymentService(db)}
    enqueued: list = []

    def _roundtrip(value):
        return json.loads(json.dumps(value))

    class FakeServiceClient:
        def __init__(self, target):
            self._svc = services[target]

        def __getattr__(self, name):
            method = getattr(self._svc, name)

            def call(**kwargs):
                for key in list(kwargs):
                    if key in _DATE_ARGS and isinstance(kwargs[key], str):
                        kwargs[key] = date.fromisoformat(kwargs[key])
                return _roundtrip(method(**kwargs))
            return call

    class _Task:
        id = "task-1"

    def fake_enqueue_task(task_name, *, args=None, kwargs=None, task_id=None):
        enqueued.append((task_name, args, kwargs))
        if task_name == "service.api_call":                 
            operation, arguments = args
            target, method = operation.split(".", 1)
            getattr(services[target], method)(**arguments)
        return _Task()

    fake_client = types.ModuleType("service.client")
    fake_client.ServiceClient, fake_client.enqueue_task = FakeServiceClient, fake_enqueue_task
    monkeypatch.setitem(sys.modules, "service.client", fake_client)

    for key in [k for k in sys.modules if k == "api" or k.startswith("api.")]:
        monkeypatch.delitem(sys.modules, key)
    pkg = types.ModuleType("api"); pkg.__path__ = [str(ROOT / "api")]
    v1 = types.ModuleType("api.v1"); v1.__path__ = [str(ROOT / "api" / "v1")]
    monkeypatch.setitem(sys.modules, "api", pkg)
    monkeypatch.setitem(sys.modules, "api.v1", v1)
    firm_api = importlib.import_module("api.v1.firm.firm_api")
    client_api = importlib.import_module("api.v1.firm.client_api")
    profile_api = importlib.import_module("api.v1.firm.profile_api")
    itc_api = importlib.import_module("api.v1.itc_api")
    payment_api = importlib.import_module("api.v1.payment_api")

    flask_app = Flask(__name__)
    flask_app.config.update(JWT_SECRET_KEY="k" * 40, TESTING=True, RATELIMIT_ENABLED=False)
    JWTManager(flask_app)
    flask_app.register_blueprint(firm_api.app, url_prefix="/api/firms")
    flask_app.register_blueprint(client_api.app, url_prefix="/api/clients")
    flask_app.register_blueprint(profile_api.app, url_prefix="/api/profile")
    flask_app.register_blueprint(itc_api.app, url_prefix="/api/itc")
    flask_app.register_blueprint(payment_api.app, url_prefix="/api/payments")

    class Api:
        pass
    a = Api()
    a.db, a.services, a.enqueued = db, services, enqueued
    a.client = flask_app.test_client()
    with flask_app.app_context():
        a.tokens = {uid: {"Authorization": f"Bearer {create_access_token(identity=uid)}"}
                    for uid in ("owner", "admin", "prep", "rev", "viewer", "stranger", "other_owner")}

    def call(method, path, who=None, *, json_body=None, client=None, **kw):
        headers = dict(a.tokens.get(who, {})) if who else {}
        if client:
            headers["X-Client-Id"] = client
        return getattr(a.client, method)(path, headers=headers, json=json_body, **kw)
    a.call = call

    firm = call("post", "/api/firms", "owner", json_body={"name": "Rao & Co"}).json["firm"]["id"]
    for uid, role in (("admin", "admin"), ("prep", "preparer"), ("rev", "reviewer"), ("viewer", "viewer")):
        assert call("post", f"/api/firms/{firm}/members", "owner", json_body={"member_user_id": uid, "role": role}).status_code == 201
    created = call("post", f"/api/firms/{firm}/clients", "owner", json_body={"display_name": "Acme", "profile": {"gstin": GSTIN}})
    assert created.status_code == 201
    a.firm, a.cid = firm, created.json["client"]["client_id"]
    a.enqueued.clear()
    yield a
    for key in [k for k in sys.modules if k == "api" or k.startswith("api.")]:
        sys.modules.pop(key, None)
    db.dispose()

def gstr1_for(a, taxable=100_000.0):
    from ledger import GSTR1Builder
    from service.ledger_service.store_ledger_data import PushLedgerData
    tax = round(taxable * 0.18, 2)
    bill = {"_status": "ok", "direction": "output", "vendor_gstin": GSTIN, "invoice_number": "S-1", "invoice_date": "10-06-2025",
            "buyer_name": "R", "taxable_amount": taxable, "grand_total": taxable + tax, "cgst_amount": tax / 2, "sgst_amount": tax / 2,
            "cgst_rate": 9, "sgst_rate": 9, "items": [{"hsn_sac": "8471", "amount": taxable, "quantity": 1, "unit": "NOS"}]}
    assert PushLedgerData(db_manager=a.db).replace_gstr1_period(user_id=a.cid, period_label="Jun-2025",
                                                                gstr1=GSTR1Builder([bill]).build("Jun-2025"))

class TestFirmRoutes:
    def test_authentication_is_required_everywhere(self, api):
        for method, path in (("get", "/api/firms"), ("post", "/api/firms"), ("get", f"/api/firms/{api.firm}/clients"),
                             ("get", f"/api/firms/{api.firm}/audit"), ("get", f"/api/clients/{api.cid}/approvals"),
                             ("get", "/api/profile")):
            assert getattr(api.client, method)(path).status_code == 401, path

    def test_status_codes(self, api):
        assert api.call("post", "/api/firms", "stranger", json_body={"name": ""}).status_code == 400
        assert api.call("post", "/api/firms", "stranger", data="nope").status_code == 400
        assert api.call("post", f"/api/firms/{api.firm}/members", "prep", json_body={"member_user_id": "stranger", "role": "viewer"}).status_code == 403
        assert api.call("post", f"/api/firms/{api.firm}/members", "owner", json_body={"member_user_id": "prep", "role": "viewer"}).status_code == 409
        assert api.call("post", f"/api/firms/{api.firm}/members", "owner", json_body={"member_email": "no@x.in", "role": "viewer"}).status_code == 404
        assert api.call("get", f"/api/firms/{api.firm}/members", "stranger").status_code == 403
        assert api.call("patch", f"/api/firms/{api.firm}", "admin", json_body={"name": "x"}).status_code == 403
        assert api.call("post", f"/api/firms/{api.firm}/clients/{api.cid}/assignments", "owner", json_body={}).status_code == 400

    def test_listing_and_member_changes(self, api):
        assert [f["name"] for f in api.call("get", "/api/firms", "viewer").json["firms"]] == ["Rao & Co"]
        assert api.call("patch", f"/api/firms/{api.firm}/members/viewer", "owner", json_body={"role": "preparer"}).status_code == 200
        assert api.call("delete", f"/api/firms/{api.firm}/members/viewer", "admin").status_code == 200
        assert api.call("get", f"/api/firms/{api.firm}/members", "owner").status_code == 200

    def test_firm_management_ignores_the_client_header(self, api):
        res = api.call("post", "/api/firms", "stranger", json_body={"name": "Mine"}, client=api.cid)
        assert res.status_code == 201 and res.json["firm"]["role"] == "owner"          

    def test_dashboard_requires_its_parameters_and_serialises(self, api):
        assert api.call("get", f"/api/firms/{api.firm}/dashboard", "owner").status_code == 400
        res = api.call("get", f"/api/firms/{api.firm}/dashboard?period_label=Jun-2025&period_start=2025-06-01&period_end=2025-06-30&as_on=2025-07-15", "owner")
        assert res.status_code == 200 and res.json["clients"][0]["client_id"] == api.cid and res.json["clients"][0]["ready"] is False
        assert api.call("get", f"/api/firms/{api.firm}/dashboard?period_label=x&period_start=bad&period_end=2025-06-30", "owner").status_code == 400
        assert api.call("get", f"/api/firms/{api.firm}/dashboard?period_label=Jun-2025&period_start=2025-06-01&period_end=2025-06-30", "stranger").status_code == 403

class TestScoping:
    def test_without_the_header_a_user_acts_for_themselves(self, api):
        assert api.call("get", "/api/profile", "prep").json["profiles"] == []
        assert api.call("get", "/api/profile", "prep", client=api.cid).json["profiles"][0]["gstin"] == GSTIN
        assert api.call("get", "/api/profile", "prep", client="prep").json["profiles"] == []         

    def test_the_query_parameter_works_where_a_header_cannot_be_sent(self, api):
        res = api.call("get", f"/api/profile?client_id={api.cid}", "viewer")
        assert res.status_code == 200 and res.json["profiles"][0]["gstin"] == GSTIN

    @pytest.mark.parametrize("who,expected", [("viewer", 403), ("rev", 403), ("stranger", 403), ("other_owner", 403),
                                              ("prep", 201), ("admin", 201), ("owner", 201)])
    def test_writing_to_a_clients_workspace_needs_prepare(self, api, who, expected):
        res = api.call("post", "/api/profile", who, client=api.cid, json_body={"legal_name": "Acme Karnataka", "gstin": "29AAGCB7383J1Z4"})
        assert res.status_code == expected

    def test_data_lands_in_the_clients_workspace_not_the_staff_members(self, api):
        from database import BusinessProfileModel
        api.call("post", "/api/profile", "prep", client=api.cid, json_body={"legal_name": "Second", "gstin": "29AAGCB7383J1Z4"})
        owners = api.db.run(lambda s: sorted({p.user_id for p in s.query(BusinessProfileModel).all()}))
        assert owners == [api.cid] and api.call("get", "/api/profile", "prep").json["profiles"] == []

    @pytest.mark.parametrize("who", ["viewer", "prep", "rev", "admin", "owner"])
    def test_every_member_can_read(self, api, who):
        assert api.call("get", "/api/profile", who, client=api.cid).status_code == 200

    def test_outsiders_are_refused_and_cannot_tell_a_real_client_from_a_fake_one(self, api):
        real = api.call("get", "/api/profile", "stranger", client=api.cid)
        fake = api.call("get", "/api/profile", "stranger", client="no-such-client")
        assert real.status_code == fake.status_code == 403 and real.json == fake.json

    def test_another_firms_staff_cannot_reach_the_client(self, api):
        other_firm = api.call("post", "/api/firms", "other_owner", json_body={"name": "Other"}).json["firm"]["id"]
        assert api.call("get", f"/api/firms/{other_firm}/clients", "other_owner").json["clients"] == []
        assert api.call("get", "/api/profile", "other_owner", client=api.cid).status_code == 403
        assert api.call("get", f"/api/firms/{api.firm}/clients", "other_owner").status_code == 403

    def test_archived_clients_are_read_only(self, api):
        api.call("patch", f"/api/firms/{api.firm}/clients/{api.cid}", "owner", json_body={"status": "archived"})
        assert api.call("get", "/api/profile", "prep", client=api.cid).status_code == 200
        assert api.call("post", "/api/profile", "prep", client=api.cid, json_body={"legal_name": "x"}).status_code == 403

    def test_assignments_restrict_the_client_to_named_staff(self, api):
        assert api.call("post", f"/api/firms/{api.firm}/clients/{api.cid}/assignments", "owner", json_body={"member_user_id": "rev"}).status_code == 201
        assert api.call("get", "/api/profile", "prep", client=api.cid).status_code == 403
        assert api.call("get", "/api/profile", "rev", client=api.cid).status_code == 200
        assert api.call("get", "/api/profile", "admin", client=api.cid).status_code == 200
        assert api.call("delete", f"/api/firms/{api.firm}/clients/{api.cid}/assignments/rev", "owner").status_code == 200
        assert api.call("get", "/api/profile", "prep", client=api.cid).status_code == 200

    def test_a_removed_member_is_locked_out_at_once(self, api):
        assert api.call("get", "/api/profile", "viewer", client=api.cid).status_code == 200
        api.call("delete", f"/api/firms/{api.firm}/members/viewer", "owner")
        assert api.call("get", "/api/profile", "viewer", client=api.cid).status_code == 403

    def test_the_payments_and_ledger_routes_are_scoped_too(self, api):
        res = api.call("get", "/api/payments/suggest?date_from=2025-06-01&date_to=2025-06-30", "viewer", client=api.cid)
        assert res.status_code == 200 and res.json["proposals"] == []              
        assert api.call("get", "/api/payments/suggest", "stranger", client=api.cid).status_code == 403
        assert api.call("get", "/api/itc/summary", "viewer", client=api.cid).status_code == 200
        assert api.call("post", "/api/payments/manual", "viewer", client=api.cid,
                        json_body={"bill_id": "x", "amount": 1, "paid_date": "2025-06-01"}).status_code == 403

class TestAuditTrail:
    def entries(self, api, **query):
        qs = "&".join(f"{k}={v}" for k, v in query.items())
        return api.call("get", f"/api/firms/{api.firm}/audit?{qs}", "owner").json["entries"]

    def test_a_write_on_a_client_is_logged_once_with_who_and_where(self, api):
        api.call("post", "/api/profile", "prep", client=api.cid, json_body={"legal_name": "Second", "gstin": "29AAGCB7383J1Z4"})
        rows = self.entries(api, action="POST")
        assert len(rows) == 1
        assert rows[0]["actor_user_id"] == "prep" and rows[0]["client_user_id"] == api.cid
        assert rows[0]["action"] == "POST /profile" or "profile" in rows[0]["action"]
        assert rows[0]["details"]["permission"] == "prepare"

    def test_reads_and_own_workspace_requests_are_not_logged(self, api):
        before = len(self.entries(api))
        api.call("get", "/api/profile", "prep", client=api.cid)
        api.call("post", "/api/profile", "prep", json_body={"legal_name": "Mine"})                 
        assert len(self.entries(api)) == before

    def test_refused_requests_are_not_logged_as_actions(self, api):
        before = len(self.entries(api))
        api.call("post", "/api/profile", "viewer", client=api.cid, json_body={"legal_name": "x"})
        assert len(self.entries(api)) == before

    def test_the_log_is_readable_by_owners_and_admins_only_and_verifies(self, api):
        api.call("post", "/api/profile", "prep", client=api.cid, json_body={"legal_name": "S", "gstin": "29AAGCB7383J1Z4"})
        for who, code in (("owner", 200), ("admin", 200), ("prep", 403), ("rev", 403), ("viewer", 403), ("stranger", 403)):
            assert api.call("get", f"/api/firms/{api.firm}/audit", who).status_code == code
            assert api.call("get", f"/api/firms/{api.firm}/audit/verify", who).status_code == code
        assert api.call("get", f"/api/firms/{api.firm}/audit/verify", "owner").json["verification"]["ok"] is True
        assert api.call("get", f"/api/firms/{api.firm}/audit?limit=abc", "owner").status_code == 400

class TestApprovalsOverHttp:
    base = "Jun-2025"

    def url(self, api, kind="gstr1", tail=""):
        return f"/api/clients/{api.cid}/approvals/{kind}/{self.base}{tail}"

    def test_the_full_flow_including_path_routing(self, api):
        gstr1_for(api)
        assert api.call("get", self.url(api), "viewer").json["approval"]["status"] == "draft"
        sub = api.call("post", self.url(api, tail="/submit"), "prep", json_body={"note": "ready"})
        assert sub.status_code == 200 and sub.json["approval"]["status"] == "submitted"
        assert api.call("post", self.url(api, tail="/review"), "prep", json_body={"decision": "approve"}).status_code == 403
        approved = api.call("post", self.url(api, tail="/review"), "rev", json_body={"decision": "approve", "note": "ok"})
        assert approved.status_code == 200 and approved.json["approval"]["status"] == "approved"
        assert api.call("get", self.url(api), "viewer").json["approval"]["status"] == "approved"
        assert [a["status"] for a in api.call("get", f"/api/clients/{api.cid}/approvals", "viewer").json["approvals"]] == ["approved"]

    def test_rejections_and_bad_input(self, api):
        gstr1_for(api)
        api.call("post", self.url(api, tail="/submit"), "prep")
        assert api.call("post", self.url(api, tail="/review"), "rev", json_body={"decision": "reject"}).status_code == 400
        assert api.call("post", self.url(api, tail="/review"), "rev", data="x").status_code == 400
        assert api.call("post", self.url(api, tail="/review"), "rev", json_body={"decision": "reject", "note": "fix HSN"}).status_code == 200
        assert api.call("post", self.url(api, "gstr9", "/submit"), "prep").status_code == 400
        assert api.call("post", self.url(api, tail="/submit"), "stranger").status_code == 403
        assert api.call("post", self.url(api, tail="/submit"), "viewer").status_code == 403

    def test_four_eyes_over_http(self, api):
        gstr1_for(api)
        api.call("post", self.url(api, tail="/submit"), "admin")
        res = api.call("post", self.url(api, tail="/review"), "admin", json_body={"decision": "approve"})
        assert res.status_code == 403 and "four-eyes" in res.json["error"]

    def test_an_approved_period_cannot_be_uncommitted_until_reopened(self, api):
        api.services["itc"].commit_period(user_id=api.cid, period_label=self.base, events=[], summary={"summary": {"cash_payable": 1.0}})
        assert api.call("post", self.url(api, "gstr3b", "/submit"), "prep").status_code == 200
        assert api.call("post", self.url(api, "gstr3b", "/review"), "rev", json_body={"decision": "approve"}).status_code == 200

        locked = api.call("delete", f"/api/itc/periods/{self.base}", "prep", client=api.cid)
        assert locked.status_code == 409 and "approved and locked" in locked.json["error"]
        assert api.services["itc"].get_period(user_id=api.cid, period_label=self.base)["ok"]       # still committed

        assert api.call("post", self.url(api, "gstr3b", "/reopen"), "rev", json_body={}).status_code == 400    # needs a reason
        assert api.call("post", self.url(api, "gstr3b", "/reopen"), "prep", json_body={"note": "x"}).status_code == 403
        assert api.call("post", self.url(api, "gstr3b", "/reopen"), "rev", json_body={"note": "supplier amended an invoice"}).status_code == 200
        assert api.call("delete", f"/api/itc/periods/{self.base}", "prep", client=api.cid).status_code == 200

    def test_the_owner_workspace_is_never_locked(self, api):
        api.services["itc"].commit_period(user_id="stranger", period_label=self.base, events=[], summary={})
        assert api.call("delete", f"/api/itc/periods/{self.base}", "stranger").status_code == 200

    def test_the_approval_trail_is_audited(self, api):
        gstr1_for(api)
        api.call("post", self.url(api, tail="/submit"), "prep")
        api.call("post", self.url(api, tail="/review"), "rev", json_body={"decision": "approve"})
        rows = api.call("get", f"/api/firms/{api.firm}/audit?action=approval", "owner").json["entries"]
        assert [(r["action"], r["actor_user_id"]) for r in reversed(rows)] == [("approval.submit.gstr1", "prep"), ("approval.approve.gstr1", "rev")]
