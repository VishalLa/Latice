from __future__ import annotations

import sys
import types

import pytest

from ledger.business_profile import clean_profile, describe_entity

GSTIN = "27AAPFU0939F1ZV"      
GSTIN_KA = "29AAGCB7383J1Z4"     
BAD_CHECKSUM = "27AAPFU0939F1ZW"

def make(**kw):
    base = {"legal_name": "Acme Traders LLP", "gstin": GSTIN}
    base.update(kw)
    return base

class TestValidation:
    def test_minimal_registered_business_gets_derived_fields(self):
        v = clean_profile(make())
        assert v.ok, v.errors
        c = v.clean
        assert c["pan"] == "AAPFU0939F" and c["state_code"] == "27"
        assert c["registration_type"] == "regular" and c["filing_frequency"] == "monthly"
        assert (c["aato_over_5cr"], c["buyer_turnover_over_10cr"], c["tax_audit_liable"], c["is_default"]) == (False,) * 4

    def test_unregistered_business_needs_no_gstin(self):
        v = clean_profile({"legal_name": "Small Shop"})
        assert v.ok and v.clean["registration_type"] == "unregistered" and v.clean.get("gstin") is None

    def test_legal_name_is_required_for_new_profiles(self):
        assert "legal_name is required." in clean_profile({"gstin": GSTIN}).errors
        assert "legal_name is required." in clean_profile({"legal_name": "  ", "gstin": GSTIN}).errors

    def test_partial_update_does_not_require_a_name_but_rejects_blank(self):
        assert clean_profile({"aato_over_5cr": True}, partial=True).ok
        assert not clean_profile({"legal_name": ""}, partial=True).ok

    def test_unknown_fields_are_errors_not_ignored(self):
        v = clean_profile(make(gstn="x", turnover=5))
        assert any("Unknown field(s): gstn, turnover" in e for e in v.errors)

    @pytest.mark.parametrize("gstin", ["27AAPFU0939F1Z", "NOTAGSTIN", "27AAPFU0939F2XV", "99AAPFU0939F1ZV"[:14]])
    def test_malformed_gstin_is_rejected(self, gstin):
        assert any("gstin" in e for e in clean_profile(make(gstin=gstin)).errors)

    def test_checksum_failure_is_a_warning_not_an_error(self):
        v = clean_profile(make(gstin=BAD_CHECKSUM))
        assert v.ok and any("checksum" in w for w in v.warnings)

    def test_gstin_is_upper_cased_and_trimmed(self):
        assert clean_profile(make(gstin=f"  {GSTIN.lower()} ")).clean["gstin"] == GSTIN

    def test_pan_must_match_the_gstin(self):
        assert not clean_profile(make(pan="ABCDE1234F")).ok
        assert clean_profile(make(pan="AAPFU0939F")).ok

    def test_invalid_pan_and_tan_formats(self):
        assert any("pan" in e for e in clean_profile(make(pan="12345")).errors)
        assert any("tan" in e for e in clean_profile(make(tan="ABCD1234")).errors)
        assert clean_profile(make(tan="DELA12345B")).clean["tan"] == "DELA12345B"

    def test_state_code_must_match_the_gstin(self):
        assert not clean_profile(make(state_code="29")).ok
        assert clean_profile(make(state_code="27")).ok
        assert not clean_profile({"legal_name": "x", "state_code": "55"}).ok

    @pytest.mark.parametrize("reg,gstin,ok", [("regular", None, False), ("composition", None, False),
                                              ("unregistered", GSTIN, False), ("composition", GSTIN, True)])
    def test_registration_type_must_be_consistent_with_gstin(self, reg, gstin, ok):
        data = {"legal_name": "x", "registration_type": reg}
        if gstin:
            data["gstin"] = gstin
        assert clean_profile(data).ok is ok

    def test_enumerations_and_booleans_are_strict(self):
        assert not clean_profile(make(filing_frequency="weekly")).ok
        assert clean_profile(make(filing_frequency="Quarterly")).clean["filing_frequency"] == "quarterly"
        assert not clean_profile(make(registration_type="other")).ok
        assert not clean_profile(make(aato_over_5cr="yes")).ok
        assert not clean_profile(make(is_default=1)).ok

    def test_clearing_optional_fields(self):
        v = clean_profile({"trade_name": "", "tan": ""}, partial=True)
        assert v.ok and v.clean == {"trade_name": None, "tan": None}

    def test_overlong_names_are_rejected(self):
        assert not clean_profile(make(legal_name="x" * 256)).ok

    @pytest.mark.parametrize("pan,label", [("AAPFU0939F", "Firm / LLP"), ("ABCPD1234E", "Individual"),
                                           ("AAACH1234C", "Company"), ("bad", None), (None, None)])
    def test_entity_description_from_pan(self, pan, label):
        assert describe_entity(pan) == label

@pytest.fixture()
def stack(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s"),
                        "RATELIMIT_ENABLED": "false", "RATELIMIT_NORMAL": "1000 per minute",
                        "RATELIMIT_HEAVY": "1000 per hour", "RATELIMIT_DEFAULT": "1000 per minute"}.items():
        monkeypatch.setenv(name, value)
    try:
        from database import DatabaseManager
        from Backend.database.tables.user import User
        from service.firm_service.profile_service import ProfileService
    except ImportError as exc:
        pytest.skip(f"service layer not importable here: {exc}")
    db = DatabaseManager(f"sqlite:///{tmp_path / 'p.db'}")
    db.init_db()
    for uid in ("u1", "u2"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid)))
    yield db, ProfileService(db)
    db.dispose()

class TestService:
    def test_first_profile_becomes_the_default(self, stack):
        _, svc = stack
        res = svc.create_profile(user_id="u1", data=make())
        assert res["ok"] and res["profile"]["is_default"] is True
        assert res["profile"]["entity_type"] == "Firm / LLP" and res["profile"]["state_code"] == "27"

    def test_second_profile_is_not_default_unless_asked(self, stack):
        _, svc = stack
        svc.create_profile(user_id="u1", data=make())
        second = svc.create_profile(user_id="u1", data=make(gstin=GSTIN_KA, legal_name="Acme Karnataka"))
        assert second["profile"]["is_default"] is False
        third = svc.create_profile(user_id="u1", data={"legal_name": "Acme Third", "is_default": True})
        assert third["profile"]["is_default"] is True
        listing = svc.list_profiles(user_id="u1")["profiles"]
        assert [p["is_default"] for p in listing].count(True) == 1 and listing[0]["legal_name"] == "Acme Third"

    def test_duplicate_gstin_for_the_same_user_conflicts(self, stack):
        _, svc = stack
        svc.create_profile(user_id="u1", data=make())
        res = svc.create_profile(user_id="u1", data=make(legal_name="Again"))
        assert not res["ok"] and res["code"] == "conflict"
        assert svc.create_profile(user_id="u2", data=make())["ok"]      

    def test_validation_errors_are_returned_not_raised(self, stack):
        _, svc = stack
        res = svc.create_profile(user_id="u1", data={"gstin": "bad"})
        assert not res["ok"] and res["code"] == "validation" and len(res["errors"]) >= 2

    def test_users_cannot_see_or_change_each_others_profiles(self, stack):
        _, svc = stack
        pid = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        assert svc.get_profile(user_id="u2", profile_id=pid)["code"] == "not_found"
        assert svc.update_profile(user_id="u2", profile_id=pid, data={"legal_name": "Hacked"})["code"] == "not_found"
        assert svc.delete_profile(user_id="u2", profile_id=pid)["code"] == "not_found"
        assert svc.list_profiles(user_id="u2")["profiles"] == []
        assert svc.get_profile(user_id="u1", profile_id=pid)["profile"]["legal_name"] == "Acme Traders LLP"

    def test_partial_update_changes_only_what_was_sent(self, stack):
        _, svc = stack
        pid = svc.create_profile(user_id="u1", data=make(tan="DELA12345B"))["profile"]["id"]
        res = svc.update_profile(user_id="u1", profile_id=pid, data={"aato_over_5cr": True, "tax_audit_liable": True})
        p = res["profile"]
        assert p["aato_over_5cr"] and p["tax_audit_liable"] and p["tan"] == "DELA12345B" and p["gstin"] == GSTIN

    def test_changing_the_gstin_rederives_pan_and_state(self, stack):
        _, svc = stack
        pid = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        res = svc.update_profile(user_id="u1", profile_id=pid, data={"gstin": GSTIN_KA})
        assert res["ok"], res
        assert (res["profile"]["pan"], res["profile"]["state_code"]) == ("AAGCB7383J", "29")
        assert res["profile"]["entity_type"] == "Company"

    def test_update_that_breaks_cross_field_rules_is_rejected(self, stack):
        _, svc = stack
        pid = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        assert svc.update_profile(user_id="u1", profile_id=pid, data={"gstin": ""})["code"] == "validation"   
        assert svc.update_profile(user_id="u1", profile_id=pid, data={"state_code": "29"})["code"] == "validation"

    def test_gstin_clash_on_update(self, stack):
        _, svc = stack
        svc.create_profile(user_id="u1", data=make())
        other = svc.create_profile(user_id="u1", data=make(gstin=GSTIN_KA, legal_name="B"))["profile"]["id"]
        assert svc.update_profile(user_id="u1", profile_id=other, data={"gstin": GSTIN})["code"] == "conflict"

    def test_setting_a_new_default_moves_the_flag(self, stack):
        _, svc = stack
        a = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        b = svc.create_profile(user_id="u1", data=make(gstin=GSTIN_KA, legal_name="B"))["profile"]["id"]
        assert svc.update_profile(user_id="u1", profile_id=b, data={"is_default": True})["ok"]
        assert svc.get_profile(user_id="u1")["profile"]["id"] == b
        assert svc.get_profile(user_id="u1", profile_id=a)["profile"]["is_default"] is False

    def test_the_only_default_cannot_simply_be_unset(self, stack):
        _, svc = stack
        a = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        res = svc.update_profile(user_id="u1", profile_id=a, data={"is_default": False})
        assert not res["ok"] and "another profile the default" in res["error"]

    def test_deleting_the_default_promotes_another(self, stack):
        _, svc = stack
        a = svc.create_profile(user_id="u1", data=make())["profile"]["id"]
        b = svc.create_profile(user_id="u1", data=make(gstin=GSTIN_KA, legal_name="B"))["profile"]["id"]
        assert svc.delete_profile(user_id="u1", profile_id=a)["ok"]
        assert svc.get_profile(user_id="u1")["profile"]["id"] == b
        assert svc.delete_profile(user_id="u1", profile_id=b)["ok"]
        assert svc.get_profile(user_id="u1")["code"] == "not_found"

    def test_default_lookup_used_by_the_other_services(self, stack):
        db, svc = stack
        from service.firm_service.profile_service import ProfileService
        svc.create_profile(user_id="u1", data=make(tan="DELA12345B", aato_over_5cr=True))
        row = db.run(lambda s: (lambda m: (m.gstin, m.tan, m.aato_over_5cr))(ProfileService.default_for(s, "u1")))
        assert row == (GSTIN, "DELA12345B", True)
        assert db.run(lambda s: ProfileService.default_for(s, "u2")) is None


def test_firm_and_profile_writes_log_database_errors(caplog):
    import logging
    from types import SimpleNamespace

    from sqlalchemy.exc import SQLAlchemyError

    from service.firm_service.firm_service import FirmService
    from service.firm_service.profile_service import ProfileService

    def fail_database_operation(_operation):
        raise SQLAlchemyError("database unavailable")

    caplog.set_level(logging.ERROR, logger="service.utils.helper")
    firm_service = FirmService(SimpleNamespace(run=fail_database_operation))
    profile_service = ProfileService(SimpleNamespace(run=fail_database_operation))

    with pytest.raises(SQLAlchemyError, match="database unavailable"):
        firm_service.create_firm(user_id="u1", name="Test Firm")
    with pytest.raises(SQLAlchemyError, match="database unavailable"):
        profile_service.create_profile(user_id="u1", data=make())

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "service.utils.helper"
    ] == [
        "Database error while creating firm",
        "Database error while creating business profile",
    ]


class TestGstr1Wiring:

    @staticmethod
    def generate_gstr(db):
        from service.gstr_service.generate_gstr import GenerateGSTR
        return GenerateGSTR(db_manager=db)

    @staticmethod
    def add_sale(db, user_id="u1"):
        from datetime import date
        from database import BillModel
        raw = {"direction": "output", "_status": "ok", "vendor_gstin": GSTIN, "vendor_name": "Acme",
               "invoice_number": "S-1", "invoice_date": "10-06-2025", "buyer_name": "Retail",
               "taxable_amount": 1000.0, "grand_total": 1180.0, "cgst_amount": 90.0, "sgst_amount": 90.0,
               "cgst_rate": 9, "sgst_rate": 9, "items": [{"hsn_sac": "8471", "amount": 1000.0, "quantity": 1, "unit": "NOS"}]}
        db.run(lambda s: s.add(BillModel(user_id=user_id, direction="output", status="processed",
                                         bill_date=date(2025, 6, 10), raw_extracted_data=raw)))

    def test_without_a_profile_the_gstin_is_inferred_and_the_user_is_told(self, stack):
        db, _ = stack
        self.add_sale(db)
        res = self.generate_gstr(db).generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30")
        assert res["status"] == "success" and res["profile_used"] is False and res["supplier_gstin"] is None
        assert any("No business profile" in w for w in res["warnings"])
        assert res["reconciliation"]["balanced"]

    def test_the_profile_supplies_gstin_and_turnover_flag(self, stack):
        db, svc = stack
        svc.create_profile(user_id="u1", data=make(aato_over_5cr=True))
        self.add_sale(db)
        res = self.generate_gstr(db).generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30")
        assert res["profile_used"] is True and res["supplier_gstin"] == GSTIN
        assert not any("No business profile" in w for w in res["warnings"])
        assert any("fewer than 6 digits" in w for w in res["warnings"])        

    def test_explicit_arguments_override_the_profile(self, stack):
        db, svc = stack
        svc.create_profile(user_id="u1", data=make(aato_over_5cr=True))
        self.add_sale(db)
        res = self.generate_gstr(db).generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30",
                                               supplier_gstin=GSTIN_KA, turnover_over_5cr=False)
        assert res["supplier_gstin"] == GSTIN_KA
        assert not any("fewer than 6 digits" in w for w in res["warnings"])

    def test_generation_does_not_deadlock_with_a_single_db_worker(self, stack):
        import threading
        db, _ = stack
        self.add_sale(db)
        generator = self.generate_gstr(db)
        out = {}
        t = threading.Thread(target=lambda: out.update(generator.generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30")), daemon=True)
        t.start()
        t.join(timeout=30)
        assert not t.is_alive(), "generate_gstr1 hung: nested DatabaseManager.run() with one worker"
        assert out["status"] == "success"

    def test_another_users_profile_is_not_used(self, stack):
        db, svc = stack
        svc.create_profile(user_id="u2", data=make())
        self.add_sale(db)
        res = self.generate_gstr(db).generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30")
        assert res["profile_used"] is False

@pytest.fixture()
def client(stack, monkeypatch):
    pytest.importorskip("flask_jwt_extended")
    from app.rate_limit import limiter
    from app.shared.settings import rate_limit_settings
    rate_limit_settings.cache_clear()
    limiter.reset()
    from flask import Flask
    from flask_jwt_extended import JWTManager, create_access_token

    db, svc = stack

    class FakeServiceClient:
        def __init__(self, target):
            assert target == "profile"

        def __getattr__(self, name):
            return getattr(svc, name)

    fake = types.ModuleType("service.client")
    fake.ServiceClient = FakeServiceClient
    fake.enqueue_task = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "service.client", fake)

    import importlib
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for key in [k for k in sys.modules if k == "api" or k.startswith("api.")]:
        monkeypatch.delitem(sys.modules, key)
    pkg = types.ModuleType("api"); pkg.__path__ = [str(root / "api")]
    v1 = types.ModuleType("api.v1"); v1.__path__ = [str(root / "api" / "v1")]
    monkeypatch.setitem(sys.modules, "api", pkg)
    monkeypatch.setitem(sys.modules, "api.v1", v1)
    module = importlib.import_module("api.v1.firm.profile_api")

    flask_app = Flask(__name__)
    flask_app.config.update(JWT_SECRET_KEY="k" * 40, TESTING=True, RATELIMIT_ENABLED=False)
    JWTManager(flask_app)
    flask_app.register_blueprint(module.app, url_prefix="/api/profile")
    with flask_app.app_context():
        tokens = {uid: {"Authorization": f"Bearer {create_access_token(identity=uid)}"} for uid in ("u1", "u2")}
    c = flask_app.test_client()
    c.tokens = tokens
    return c

class TestHttp:
    def test_authentication_is_required(self, client):
        assert client.get("/api/profile").status_code == 401
        assert client.post("/api/profile", json=make()).status_code == 401

    def test_create_list_get_update_delete(self, client):
        h = client.tokens["u1"]
        created = client.post("/api/profile", json=make(), headers=h)
        assert created.status_code == 201 and created.json["profile"]["is_default"]
        pid = created.json["profile"]["id"]
        assert client.get("/api/profile", headers=h).json["profiles"][0]["id"] == pid
        assert client.get("/api/profile/default", headers=h).json["profile"]["id"] == pid
        assert client.get(f"/api/profile/{pid}", headers=h).status_code == 200
        updated = client.patch(f"/api/profile/{pid}", json={"aato_over_5cr": True}, headers=h)
        assert updated.status_code == 200 and updated.json["profile"]["aato_over_5cr"] is True
        assert client.put(f"/api/profile/{pid}", json={"trade_name": "Acme"}, headers=h).status_code == 200
        assert client.delete(f"/api/profile/{pid}", headers=h).status_code == 200
        assert client.get(f"/api/profile/{pid}", headers=h).status_code == 404

    def test_status_codes_for_failures(self, client):
        h = client.tokens["u1"]
        assert client.post("/api/profile", json={"gstin": "bad"}, headers=h).status_code == 400
        assert client.post("/api/profile", data="not json", headers=h).status_code == 400
        assert client.post("/api/profile", json=[1, 2], headers=h).status_code == 400
        client.post("/api/profile", json=make(), headers=h)
        assert client.post("/api/profile", json=make(), headers=h).status_code == 409
        assert client.get("/api/profile/nope", headers=h).status_code == 404

    def test_a_user_only_sees_their_own_profiles(self, client):
        pid = client.post("/api/profile", json=make(), headers=client.tokens["u1"]).json["profile"]["id"]
        other = client.tokens["u2"]
        assert client.get("/api/profile", headers=other).json["profiles"] == []
        assert client.get(f"/api/profile/{pid}", headers=other).status_code == 404
        assert client.delete(f"/api/profile/{pid}", headers=other).status_code == 404
