from __future__ import annotations

from datetime import date

import pytest

GSTIN = "27AAPFU0939F1ZV"
JUN = ("Jun-2025", date(2025, 6, 1), date(2025, 6, 30))

@pytest.fixture()
def env(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s")}.items():
        monkeypatch.setenv(name, value)
    try:
        from database import DatabaseManager
        from Backend.database.tables.user import User
        from service.firm_service.firm_service import FirmService
    except ImportError as exc:
        pytest.skip(f"service layer not importable here: {exc}")

    db = DatabaseManager(f"sqlite:///{tmp_path / 'firm.db'}")
    db.init_db()
    for uid in ("owner", "admin", "prep", "prep2", "rev", "viewer", "stranger", "other_owner"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid, email=f"{uid}@x.in")))

    class Env:
        pass
    e = Env()
    e.db, e.svc = db, FirmService(db)
    firm = e.svc.create_firm(user_id="owner", name="Rao & Co")["firm"]
    e.firm = firm["id"]
    for uid, role in (("admin", "admin"), ("prep", "preparer"), ("prep2", "preparer"), ("rev", "reviewer"), ("viewer", "viewer")):
        assert e.svc.add_member(user_id="owner", firm_id=e.firm, role=role, member_user_id=uid)["ok"]
    e.client = e.svc.create_client(user_id="owner", firm_id=e.firm, display_name="Acme Traders",
                                   profile={"gstin": GSTIN})["client"]["client_id"]
    e.other_firm = e.svc.create_firm(user_id="other_owner", name="Other LLP")["firm"]["id"]
    e.other_client = e.svc.create_client(user_id="other_owner", firm_id=e.other_firm, display_name="Beta")["client"]["client_id"]
    yield e
    db.dispose()

def scope(e, who, client=None, perm="view"):
    return e.svc.resolve_scope(actor_user_id=who, client_id=client or e.client, permission=perm)

class TestFirmsAndMembers:
    def test_creator_is_the_owner(self, env):
        firms = env.svc.list_firms(user_id="owner")["firms"]
        assert [(f["name"], f["role"], f["clients"]) for f in firms] == [("Rao & Co", "owner", 1)]
        assert env.svc.list_firms(user_id="stranger")["firms"] == []

    def test_validation(self, env):
        assert env.svc.create_firm(user_id="owner", name="  ")["code"] == "validation"
        assert env.svc.create_firm(user_id="owner", name="x", require_four_eyes="yes")["code"] == "validation"

    def test_only_owner_changes_firm_settings(self, env):
        assert env.svc.update_firm(user_id="owner", firm_id=env.firm, require_four_eyes=False)["ok"]
        assert env.svc.update_firm(user_id="admin", firm_id=env.firm, name="Hijacked")["code"] == "forbidden"
        assert env.svc.update_firm(user_id="stranger", firm_id=env.firm, name="Hijacked")["code"] == "forbidden"

    def test_adding_members(self, env):
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="viewer", member_email="STRANGER@x.in")["ok"]  
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="viewer", member_user_id="stranger")["code"] == "conflict"
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="viewer", member_email="nobody@x.in")["code"] == "not_found"
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="wizard", member_user_id="x")["code"] == "validation"
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="viewer")["code"] == "validation"

    def test_who_may_assign_which_role(self, env):
        assert env.svc.add_member(user_id="prep", firm_id=env.firm, role="viewer", member_user_id="stranger")["code"] == "forbidden"
        assert env.svc.add_member(user_id="admin", firm_id=env.firm, role="admin", member_user_id="stranger")["code"] == "forbidden"
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="owner", member_user_id="stranger")["code"] == "forbidden"
        assert env.svc.add_member(user_id="admin", firm_id=env.firm, role="reviewer", member_user_id="stranger")["ok"]

    def test_a_client_workspace_cannot_be_a_member_or_own_a_firm(self, env):
        assert env.svc.add_member(user_id="owner", firm_id=env.firm, role="viewer", member_user_id=env.client)["code"] == "validation"
        assert env.svc.create_firm(user_id=env.client, name="Sneaky")["code"] == "forbidden"

    def test_role_changes_and_removal(self, env):
        assert env.svc.change_role(user_id="owner", firm_id=env.firm, member_user_id="prep", role="reviewer")["ok"]
        assert env.svc.change_role(user_id="admin", firm_id=env.firm, member_user_id="admin", role="viewer")["code"] == "forbidden"
        assert env.svc.change_role(user_id="admin", firm_id=env.firm, member_user_id="owner", role="viewer")["code"] == "forbidden"
        assert env.svc.change_role(user_id="prep2", firm_id=env.firm, member_user_id="viewer", role="reviewer")["code"] == "forbidden"
        assert env.svc.remove_member(user_id="admin", firm_id=env.firm, member_user_id="viewer")["ok"]
        assert env.svc.remove_member(user_id="admin", firm_id=env.firm, member_user_id="owner")["code"] == "forbidden"
        assert env.svc.remove_member(user_id="owner", firm_id=env.firm, member_user_id="owner")["code"] == "forbidden"
        assert env.svc.remove_member(user_id="prep2", firm_id=env.firm, member_user_id="prep2")["ok"]     

    def test_removed_members_lose_access_immediately(self, env):
        assert scope(env, "viewer")["ok"]
        env.svc.remove_member(user_id="owner", firm_id=env.firm, member_user_id="viewer")
        assert scope(env, "viewer")["code"] == "forbidden"

    def test_member_list_is_visible_to_members_only(self, env):
        assert len(env.svc.list_members(user_id="viewer", firm_id=env.firm)["members"]) == 6
        assert env.svc.list_members(user_id="stranger", firm_id=env.firm)["code"] == "forbidden"

class TestClients:
    def test_the_workspace_cannot_be_logged_into(self, env):
        from Backend.database.tables.user import User, UserStatus
        row = env.db.run(lambda s: (lambda u: (u.email, u.status, u.phone_no, u.password_hash))(s.get(User, env.client)))
        assert row[0] is None and row[1] == UserStatus.INACTIVE and row[2].startswith("C")
        assert row[3].startswith("!")                                    
        from passlib.context import CryptContext
        with pytest.raises(Exception):                                      
            CryptContext(schemes=["bcrypt_sha256", "bcrypt"]).verify("anything", row[3])

    def test_the_initial_profile_is_created_inside_the_workspace(self, env):
        from database import BusinessProfileModel
        got = env.db.run(lambda s: [(p.user_id, p.gstin, p.state_code, p.is_default) for p in s.query(BusinessProfileModel).all()])
        assert (env.client, GSTIN, "27", True) in got

    def test_bad_profile_creates_nothing(self, env):
        before = len(env.svc.list_clients(user_id="owner", firm_id=env.firm)["clients"])
        res = env.svc.create_client(user_id="owner", firm_id=env.firm, display_name="Bad", profile={"gstin": "nope"})
        assert res["code"] == "validation"
        assert len(env.svc.list_clients(user_id="owner", firm_id=env.firm)["clients"]) == before

    def test_who_can_create_clients(self, env):
        for who in ("prep", "rev", "viewer", "stranger"):
            assert env.svc.create_client(user_id=who, firm_id=env.firm, display_name="X")["code"] == "forbidden"
        assert env.svc.create_client(user_id="admin", firm_id=env.firm, display_name="By admin")["ok"]

    def test_archiving(self, env):
        assert env.svc.update_client(user_id="owner", firm_id=env.firm, client_id=env.client, status="archived")["ok"]
        assert env.svc.list_clients(user_id="owner", firm_id=env.firm)["clients"] == []
        assert len(env.svc.list_clients(user_id="owner", firm_id=env.firm, include_archived=True)["clients"]) == 1
        assert scope(env, "owner", perm="view")["ok"]                              
        assert scope(env, "owner", perm="prepare")["code"] == "forbidden"         
        assert env.svc.update_client(user_id="owner", firm_id=env.firm, client_id=env.client, status="weird")["code"] == "validation"

    def test_a_client_belongs_to_exactly_one_firm(self, env):
        assert env.svc.update_client(user_id="owner", firm_id=env.firm, client_id=env.other_client, status="archived")["code"] == "not_found"
        assert env.svc.update_client(user_id="other_owner", firm_id=env.firm, client_id=env.client, status="archived")["code"] == "forbidden"

class TestScope:
    @pytest.mark.parametrize("who,perm,ok", [
        ("owner", "manage_members", True), ("admin", "approve", True), ("admin", "manage_firm", False),
        ("prep", "view", True), ("prep", "prepare", True), ("prep", "approve", False),
        ("rev", "view", True), ("rev", "approve", True), ("rev", "prepare", False),
        ("viewer", "view", True), ("viewer", "prepare", False),
        ("stranger", "view", False), ("other_owner", "view", False), ("other_owner", "prepare", False),
    ])
    def test_permissions_on_a_client(self, env, who, perm, ok):
        res = scope(env, who, perm=perm)
        assert res["ok"] is ok
        if ok:
            assert res["tenant_user_id"] == env.client and res["firm_id"] == env.firm

    def test_without_a_client_the_caller_acts_for_themselves(self, env):
        res = env.svc.resolve_scope(actor_user_id="stranger", client_id=None)
        assert res == {"ok": True, "tenant_user_id": "stranger", "firm_id": None, "role": "self"}
        assert env.svc.resolve_scope(actor_user_id="stranger", client_id="stranger")["role"] == "self"

    def test_unknown_and_forbidden_clients_look_identical(self, env):
        nonexistent = scope(env, "stranger", client="does-not-exist")
        forbidden = scope(env, "stranger")
        assert nonexistent == forbidden

    def test_a_member_of_one_firm_cannot_reach_another_firms_client(self, env):
        assert scope(env, "owner", client=env.other_client)["code"] == "forbidden"
        assert scope(env, "other_owner", client=env.client)["code"] == "forbidden"

    def test_assignments_restrict_non_admins(self, env):
        assert scope(env, "prep2")["ok"]                                           
        assert env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="prep")["ok"]
        assert scope(env, "prep", perm="prepare")["ok"]
        assert scope(env, "prep2")["code"] == "forbidden" and scope(env, "rev")["code"] == "forbidden"
        assert scope(env, "admin")["ok"] and scope(env, "owner")["ok"]              
        listed = {c["client_id"] for c in env.svc.list_clients(user_id="prep2", firm_id=env.firm)["clients"]}
        assert env.client not in listed
        assert env.svc.unassign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="prep")["ok"]
        assert scope(env, "prep2")["ok"]                                           

    def test_assignment_rules(self, env):
        assert env.svc.assign_client(user_id="prep", firm_id=env.firm, client_id=env.client, member_user_id="prep")["code"] == "forbidden"
        assert env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="stranger")["code"] == "not_found"
        assert env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.other_client, member_user_id="prep")["code"] == "not_found"
        env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="prep")
        assert env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="prep")["already"]
        env.svc.remove_member(user_id="owner", firm_id=env.firm, member_user_id="prep")                
        assert scope(env, "prep2")["ok"]

    def test_unknown_permission_is_rejected(self, env):
        assert env.svc.resolve_scope(actor_user_id="owner", client_id=env.client, permission="root")["code"] == "validation"

def generate_gstr1(e, taxable=100_000.0, *, with_exception=False, client=None):
    from ledger import GSTR1Builder
    from service.ledger_service.store_ledger_data import PushLedgerData
    tax = round(taxable * 0.18, 2)
    bills = [{"_status": "ok", "direction": "output", "vendor_gstin": GSTIN, "invoice_number": "S-1", "invoice_date": "10-06-2025",
              "buyer_name": "R", "taxable_amount": taxable, "grand_total": taxable + tax, "cgst_amount": tax / 2, "sgst_amount": tax / 2,
              "cgst_rate": 9, "sgst_rate": 9, "items": [{"hsn_sac": "8471", "amount": taxable, "quantity": 1, "unit": "NOS"}]}]
    if with_exception:
        bills.append({**bills[0], "invoice_number": "BAD", "buyer_gstin": "27AAPFU0939F1Z"})
    g = GSTR1Builder(bills).build("Jun-2025")
    assert PushLedgerData(db_manager=e.db).replace_gstr1_period(user_id=client or e.client, period_label="Jun-2025", gstr1=g)
    return g

def submit(e, who="prep", kind="gstr1"):
    return e.svc.submit_for_review(actor_user_id=who, client_id=e.client, kind=kind, period_label="Jun-2025")

def review(e, who="rev", decision="approve", kind="gstr1", note=""):
    return e.svc.review(actor_user_id=who, client_id=e.client, kind=kind, period_label="Jun-2025", decision=decision, note=note)

class TestApprovals:
    def test_the_happy_path(self, env):
        generate_gstr1(env)
        sub = submit(env)
        assert sub["ok"] and sub["approval"]["status"] == "submitted" and sub["approval"]["prepared_by"] == "prep"
        rev = review(env)
        assert rev["ok"] and rev["approval"]["status"] == "approved" and rev["approval"]["reviewed_by"] == "rev"
        assert env.svc.get_approval(actor_user_id="viewer", client_id=env.client, kind="gstr1", period_label="Jun-2025")["approval"]["status"] == "approved"
        assert env.svc.check_period_open(client_id=env.client, kind="gstr1", period_label="Jun-2025") == {"ok": True, "locked": True, "status": "approved"}

    def test_nothing_to_submit_before_the_return_exists(self, env):
        res = submit(env)
        assert res["code"] == "validation" and "generate GSTR-1" in res["error"]
        assert submit(env, kind="gstr3b")["code"] == "validation"
        assert env.svc.submit_for_review(actor_user_id="prep", client_id=env.client, kind="gstr9", period_label="Jun-2025")["code"] == "validation"

    def test_who_may_submit_and_who_may_review(self, env):
        generate_gstr1(env)
        assert submit(env, "rev")["code"] == "forbidden" and submit(env, "viewer")["code"] == "forbidden"
        assert submit(env, "stranger")["code"] == "forbidden"
        submit(env, "prep")
        assert review(env, "prep2")["code"] == "forbidden" and review(env, "viewer")["code"] == "forbidden"
        assert review(env, "stranger")["code"] == "forbidden"

    def test_four_eyes(self, env):
        generate_gstr1(env)
        submit(env, "admin")                             
        res = review(env, "admin")
        assert res["code"] == "forbidden" and "four-eyes" in res["error"]      
        assert review(env, "owner")["ok"]

    def test_four_eyes_can_be_switched_off_for_a_solo_firm(self, env):
        env.svc.update_firm(user_id="owner", firm_id=env.firm, require_four_eyes=False)
        generate_gstr1(env)
        submit(env, "admin")
        assert review(env, "admin")["ok"]

    def test_data_changed_after_submission_cannot_be_approved(self, env):
        generate_gstr1(env)
        submit(env)
        generate_gstr1(env, taxable=250_000.0)         
        res = review(env)
        assert res["code"] == "conflict" and "changed after it was submitted" in res["error"]
        assert env.svc.get_approval(actor_user_id="prep", client_id=env.client, kind="gstr1", period_label="Jun-2025")["approval"]["status"] == "stale"

    def test_an_approval_goes_stale_when_the_data_changes_and_unlocks(self, env):
        generate_gstr1(env)
        submit(env)
        review(env)
        generate_gstr1(env, taxable=250_000.0)
        assert env.svc.get_approval(actor_user_id="rev", client_id=env.client, kind="gstr1", period_label="Jun-2025")["approval"]["status"] == "stale"
        assert env.svc.check_period_open(client_id=env.client, kind="gstr1", period_label="Jun-2025")["locked"] is False
        assert submit(env)["ok"]                        
        assert review(env)["ok"]

    def test_an_approved_period_cannot_be_resubmitted_until_reopened(self, env):
        generate_gstr1(env)
        submit(env)
        review(env)
        assert submit(env)["code"] == "conflict"
        assert env.svc.reopen(actor_user_id="rev", client_id=env.client, kind="gstr1", period_label="Jun-2025", note="client sent a credit note")["ok"]
        assert env.svc.check_period_open(client_id=env.client, kind="gstr1", period_label="Jun-2025")["locked"] is False
        assert submit(env)["ok"]

    def test_rejection_and_reopen_need_a_reason(self, env):
        generate_gstr1(env)
        submit(env)
        assert review(env, decision="reject")["code"] == "validation"
        res = review(env, decision="reject", note="HSN missing on two invoices")
        assert res["ok"] and res["approval"]["status"] == "rejected" and "HSN" in res["approval"]["note"]
        assert env.svc.reopen(actor_user_id="rev", client_id=env.client, kind="gstr1", period_label="Jun-2025", note="")["code"] == "validation"
        assert submit(env)["ok"]                         

    def test_only_a_submitted_return_can_be_reviewed(self, env):
        generate_gstr1(env)
        assert review(env)["code"] == "conflict"
        submit(env)
        review(env)
        assert review(env)["code"] == "conflict"
        assert review(env, decision="maybe")["code"] == "validation"

    def test_a_gstr1_that_does_not_reconcile_cannot_be_approved(self, env):
        from database import GSTR1RecordModel
        generate_gstr1(env)
        env.db.run(lambda s: [setattr(r, "raw", {**r.raw, "balanced": False}) for r in
                              s.query(GSTR1RecordModel).filter_by(user_id=env.client, table_type="recon").all()])
        submit(env)
        res = review(env)
        assert res["code"] == "validation" and "does not reconcile" in res["error"]

    def test_gstr3b_approval_follows_the_committed_period(self, env):
        from service.ledger_service.itc_service import ItcLedgerService
        itc = ItcLedgerService(env.db)
        assert submit(env, kind="gstr3b")["code"] == "validation"
        itc.commit_period(user_id=env.client, period_label="Jun-2025", events=[], summary={"summary": {"cash_payable": 100.0}})
        assert submit(env, kind="gstr3b")["ok"] and review(env, kind="gstr3b")["ok"]
        itc.commit_period(user_id=env.client, period_label="Jun-2025", events=[], summary={"summary": {"cash_payable": 999.0}})
        assert env.svc.get_approval(actor_user_id="rev", client_id=env.client, kind="gstr3b", period_label="Jun-2025")["approval"]["status"] == "stale"

    def test_approvals_are_per_client_and_per_kind(self, env):
        generate_gstr1(env)
        submit(env)
        review(env)
        assert env.svc.get_approval(actor_user_id="other_owner", client_id=env.other_client, kind="gstr1", period_label="Jun-2025")["approval"]["status"] == "draft"
        assert env.svc.get_approval(actor_user_id="rev", client_id=env.client, kind="gstr3b", period_label="Jun-2025")["approval"]["status"] == "draft"
        assert env.svc.get_approval(actor_user_id="other_owner", client_id=env.client, kind="gstr1", period_label="Jun-2025")["code"] == "forbidden"

    def test_listing(self, env):
        generate_gstr1(env)
        submit(env)
        rows = env.svc.list_approvals(actor_user_id="viewer", client_id=env.client)["approvals"]
        assert [(r["kind"], r["status"]) for r in rows] == [("gstr1", "submitted")]

class TestAudit:
    def test_every_management_action_is_logged_in_order(self, env):
        actions = [e["action"] for e in env.svc.list_audit(user_id="owner", firm_id=env.firm, limit=100)["entries"]][::-1]
        assert actions == ["firm.create"] + ["member.add"] * 5 + ["client.create"]

    def test_approval_actions_are_logged_with_who_and_what(self, env):
        generate_gstr1(env)
        submit(env)
        review(env)
        entries = env.svc.list_audit(user_id="admin", firm_id=env.firm, action="approval")["entries"]
        assert [(e["action"], e["actor_user_id"]) for e in entries][::-1] == [("approval.submit.gstr1", "prep"), ("approval.approve.gstr1", "rev")]
        assert entries[0]["client_user_id"] == env.client and entries[0]["details"]["period"] == "Jun-2025"

    def test_the_chain_verifies_and_reports_its_head(self, env):
        res = env.svc.verify_audit(user_id="owner", firm_id=env.firm)
        assert res["verification"]["ok"] and res["head_seq"] == 7 and len(res["head_hash"]) == 64

    def test_editing_a_row_is_detected(self, env):
        from database import AuditLogModel
        env.db.run(lambda s: setattr(s.query(AuditLogModel).filter_by(firm_id=env.firm, seq=3).one(), "actor_user_id", "someone-else"))
        res = env.svc.verify_audit(user_id="owner", firm_id=env.firm)["verification"]
        assert not res["ok"] and res["first_bad_seq"] == 3

    def test_deleting_a_row_is_detected(self, env):
        from database import AuditLogModel
        env.db.run(lambda s: s.query(AuditLogModel).filter_by(firm_id=env.firm, seq=4).delete())
        res = env.svc.verify_audit(user_id="owner", firm_id=env.firm)["verification"]
        assert not res["ok"] and res["first_bad_seq"] == 4

    def test_each_firm_has_its_own_chain(self, env):
        assert env.svc.verify_audit(user_id="other_owner", firm_id=env.other_firm)["head_seq"] == 2
        assert env.svc.verify_audit(user_id="other_owner", firm_id=env.firm)["code"] == "forbidden"

    def test_only_owners_and_admins_can_read_it(self, env):
        for who in ("prep", "rev", "viewer", "stranger"):
            assert env.svc.list_audit(user_id=who, firm_id=env.firm)["code"] == "forbidden"
            assert env.svc.verify_audit(user_id=who, firm_id=env.firm)["code"] == "forbidden"

    def test_filtering(self, env):
        assert len(env.svc.list_audit(user_id="owner", firm_id=env.firm, client_id=env.client)["entries"]) == 1
        assert len(env.svc.list_audit(user_id="owner", firm_id=env.firm, action="member")["entries"]) == 5
        page = env.svc.list_audit(user_id="owner", firm_id=env.firm, before_seq=3)["entries"]
        assert [e["seq"] for e in page] == [2, 1]

    def test_scope_audit_requires_membership(self, env):
        assert env.svc.record_scope_audit(actor_user_id="prep", client_id=env.client, action="POST /x", details={"a": 1})["ok"]
        assert env.svc.record_scope_audit(actor_user_id="stranger", client_id=env.client, action="POST /x")["code"] == "forbidden"
        assert env.svc.list_audit(user_id="owner", firm_id=env.firm, action="POST")["entries"][0]["actor_user_id"] == "prep"

    def test_failed_actions_leave_no_audit_row(self, env):
        before = env.svc.verify_audit(user_id="owner", firm_id=env.firm)["head_seq"]
        env.svc.add_member(user_id="prep", firm_id=env.firm, role="viewer", member_user_id="stranger")     
        env.svc.create_client(user_id="owner", firm_id=env.firm, display_name="Bad", profile={"gstin": "x"}) 
        assert env.svc.verify_audit(user_id="owner", firm_id=env.firm)["head_seq"] == before

def add_bill(e, status, when=date(2025, 6, 10), client=None):
    from database import BillModel
    e.db.run(lambda s: s.add(BillModel(user_id=client or e.client, direction="input", status=status, bill_date=when, raw_extracted_data={})))

class TestDashboard:
    AS_ON = "2025-07-15"

    def dash(self, e, who="owner", as_on=None):
        return e.svc.portfolio_dashboard(user_id=who, firm_id=e.firm, period_label="Jun-2025", period_start="2025-06-01",
                                         period_end="2025-06-30", as_on=as_on or self.AS_ON)

    def row(self, e, client=None, who="owner"):
        return next(r for r in self.dash(e, who)["clients"] if r["client_id"] == (client or e.client))

    def test_a_new_client_is_blocked_on_everything_that_matters(self, env):
        r = self.row(env)
        assert not r["ready"] and {b["code"] for b in r["blockers"]} >= {"gstr1_missing", "gstr3b_missing"}
        assert r["gstin"] == GSTIN and r["due"]["gstr1"] == "2025-07-11" and r["due"]["gstr3b"] == "2025-07-20"
        assert r["days_to_due"]["gstr1"] == -4

    def test_exceptions_carry_their_exposure_and_rank_the_client_first(self, env):
        other = env.svc.create_client(user_id="owner", firm_id=env.firm, display_name="Zeta Clean")["client"]["client_id"]
        generate_gstr1(env, with_exception=True)
        d = self.dash(env)
        assert d["clients"][0]["client_id"] == env.client              
        r = d["clients"][0]
        exc = next(b for b in r["blockers"] if b["code"] == "gstr1_exceptions")
        assert exc["amount"] == 100_000 and r["exposure"] >= 100_000
        assert d["totals"]["clients"] == 2 and d["totals"]["ready"] == 0
        assert other in {c["client_id"] for c in d["clients"]}

    def test_bill_problems_are_counted_for_the_period_only(self, env):
        add_bill(env, "failed")
        add_bill(env, "pending")
        add_bill(env, "failed", when=date(2025, 3, 1))                    
        codes = {b["code"]: b["text"] for b in self.row(env)["blockers"]}
        assert "1 bill(s) failed" in codes["bills_failed"] and "1 bill(s) still processing" in codes["bills_pending"]

    def test_a_fully_approved_client_is_ready(self, env):
        from service.ledger_service.itc_service import ItcLedgerService
        generate_gstr1(env)
        ItcLedgerService(env.db).commit_period(user_id=env.client, period_label="Jun-2025", events=[],
                                              summary={"summary": {"itc_at_risk_not_in_2b": 5_000.0}})
        for kind in ("gstr1", "gstr3b"):
            assert submit(env, kind=kind)["ok"] and review(env, kind=kind)["ok"]
        r = self.row(env)
        assert r["ready"] and r["blockers"] == [] and r["approvals"] == {"gstr1": "approved", "gstr3b": "approved"}
        assert r["exposure"] == 5_000 and r["warnings"][0]["code"] == "itc_at_risk"

    def test_a_stale_approval_shows_as_a_blocker(self, env):
        from service.ledger_service.itc_service import ItcLedgerService
        generate_gstr1(env)
        ItcLedgerService(env.db).commit_period(user_id=env.client, period_label="Jun-2025", events=[], summary={"summary": {}})
        for kind in ("gstr1", "gstr3b"):
            submit(env, kind=kind)
            review(env, kind=kind)
        generate_gstr1(env, taxable=999.0)
        texts = [b["text"] for b in self.row(env)["blockers"]]
        assert any("GSTR-1 changed since it was approved" in t for t in texts)

    def test_pending_tds_becomes_a_blocker_once_the_deposit_date_passes(self, env):
        from database import TDSEntryModel
        env.db.run(lambda s: s.add(TDSEntryModel(user_id=env.client, entry_id="T1", date=date(2025, 6, 12), deductee_name="V",
                                                 section_code="194J_b", gross_amount=50_000, tds_base=50_000, tds_rate=10.0,
                                                 tds_amount=5_000, net_payment=45_000)))
        late = self.row(env)                                                  
        assert any(b["code"] == "tds_deposit" and "deposit date passed" in b["text"] for b in late["blockers"])
        assert late["exposure"] >= 5_000
        early = env.svc.portfolio_dashboard(user_id="owner", firm_id=env.firm, period_label="Jun-2025", period_start="2025-06-01",
                                            period_end="2025-06-30", as_on="2025-07-05")["clients"][0]
        assert any(w["code"] == "tds_deposit" for w in early["warnings"]) and all(b["code"] != "tds_deposit" for b in early["blockers"])

    def test_restricted_clients_are_hidden_from_unassigned_staff(self, env):
        env.svc.assign_client(user_id="owner", firm_id=env.firm, client_id=env.client, member_user_id="prep")
        assert [r["client_id"] for r in self.dash(env, "prep")["clients"]] == [env.client]
        assert self.dash(env, "prep2")["clients"] == []
        assert len(self.dash(env, "admin")["clients"]) == 1

    def test_archived_clients_are_left_out(self, env):
        env.svc.update_client(user_id="owner", firm_id=env.firm, client_id=env.client, status="archived")
        assert self.dash(env)["clients"] == []

    def test_other_firms_data_never_appears(self, env):
        generate_gstr1(env, client=env.other_client)
        assert all(r["client_id"] != env.other_client for r in self.dash(env)["clients"])
        assert self.dash(env, "stranger")["code"] == "forbidden"

    def test_works_when_the_rpc_layer_has_already_turned_the_dates_into_date_objects(self, env):
        res = env.svc.portfolio_dashboard(user_id="owner", firm_id=env.firm, period_label="Jun-2025",
                                          period_start=date(2025, 6, 1), period_end=date(2025, 6, 30), as_on=date(2025, 7, 15))
        assert res["ok"] and res["as_on"] == "2025-07-15"

    def test_bad_input(self, env):
        bad = env.svc.portfolio_dashboard(user_id="owner", firm_id=env.firm, period_label="x", period_start="June", period_end="2025-06-30")
        assert bad["code"] == "validation"
        assert env.svc.portfolio_dashboard(user_id="owner", firm_id=env.firm, period_label="x", period_start="2025-06-30",
                                           period_end="2025-06-01")["code"] == "validation"

    def test_result_is_json_serialisable(self, env):
        import json
        generate_gstr1(env, with_exception=True)
        json.dumps(self.dash(env))
