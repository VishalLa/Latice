from __future__ import annotations

from datetime import date

import pytest

OWN = "27AAPFU0939F1ZV"         
SUP1 = "29AAGCB7383J1Z4"      

JUN = dict(period_label="Jun-2025", period_start="2025-06-01", period_end="2025-06-30")
JUL = dict(period_label="Jul-2025", period_start="2025-07-01", period_end="2025-07-31")

@pytest.fixture()
def env(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("openpyxl")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s")}.items():
        monkeypatch.setenv(name, value)
    try:
        from database import BankStatementModel, BillModel, DatabaseManager, ReconciliationRunModel, TDSEntryModel
        from Backend.database.tables.user import User
        from service.ledger_service.itc_service import ItcLedgerService
        from service.ledger_service.store_ledger_data import PushLedgerData
        from service.payment_service import PaymentService
        from service.firm_service.profile_service import ProfileService
        from service.gstr_service.generate_gstr import GenerateGSTR
        from service.pipeline.bill.bill_pipeline import RunBill
    except ImportError as exc:
        pytest.skip(f"service layer not importable here: {exc}")

    db = DatabaseManager(f"sqlite:///{tmp_path / 'itc.db'}")          
    db.init_db()
    for uid in ("u1", "u2"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid)))

    class Env:
        pass
    e = Env()
    e.db, e.itc, e.pay, e.profiles = db, ItcLedgerService(db), PaymentService(db), ProfileService(db)
    e.rb = RunBill.__new__(RunBill)
    e.rb.db_manager, e.rb.ledger_service = db, PushLedgerData(db_manager=db)
    e.gstr = GenerateGSTR(db_manager=db, ledger_service=e.rb.ledger_service)
    e.profiles.create_profile(user_id="u1", data={"legal_name": "Acme", "gstin": OWN})

    def bill(direction, number, taxable, when, *, user="u1", rate=18.0, inter=True, vendor="Supplier", gstin=SUP1,
             desc="supplies", buyer_gstin=None, pos=None, **extra):
        tax = round(taxable * rate / 100, 2)
        raw = {"direction": direction, "_status": "ok", "invoice_number": number, "invoice_date": when.strftime("%d-%m-%Y"),
               "taxable_amount": taxable, "grand_total": round(taxable + tax, 2),
               "cgst_amount": 0 if inter else tax / 2, "sgst_amount": 0 if inter else tax / 2, "igst_amount": tax if inter else 0,
               "cgst_rate": 0 if inter else rate / 2, "sgst_rate": 0 if inter else rate / 2, "igst_rate": rate if inter else 0,
               "narration": desc, "items": [{"hsn_sac": "8471", "amount": taxable, "quantity": 1, "unit": "NOS", "description": desc}]}
        if direction == "output":
            raw.update({"vendor_gstin": OWN, "vendor_name": "Me", "buyer_name": "Customer", "buyer_gstin": buyer_gstin, "place_of_supply": pos})
        else:
            raw.update({"vendor_gstin": gstin, "vendor_name": vendor})
        raw.update(extra)

        def _add(session):
            m = BillModel(user_id=user, direction=direction, status="processed", bill_date=when,
                          invoice_number=number, raw_extracted_data=raw)
            session.add(m)
            session.flush()
            return m.id
        return db.run(_add)
    e.bill = bill

    def bank(rows, *, user="u1", run=None):
        def _add(session):
            r = run
            if r is None:
                rm = ReconciliationRunModel(user_id=user)
                session.add(rm)
                session.flush()
                r = rm.id
            ids = []
            for i, (d, debit, narration) in enumerate(rows):
                m = BankStatementModel(row_index=i + (1000 if run else 0), bank_name="HDFC", template_version="1", date=d,
                                       narration=narration, debit=debit, credit=0.0, run_id=r)
                session.add(m)
                session.flush()
                ids.append(m.id)
            return ids
        return db.run(_add)
    e.bank = bank
    e.tmp = tmp_path
    yield e
    db.dispose()

def two_b(invs, ctin=SUP1, receiver=OWN):
    return {"data": {"gstin": receiver, "rtnprd": "062025", "docdata": {"b2b": [{"ctin": ctin, "trdnm": "S", "inv": invs}]}}}

def inv(number, taxable, dt, itcavl="Y"):
    return {"inum": number, "dt": dt, "itcavl": itcavl, "rev": "N", "txval": taxable,
            "igst": round(taxable * 0.18, 2), "cgst": 0.0, "sgst": 0.0, "cess": 0.0}

def sales(e, when, taxable=100_000):
    e.bill("output", f"S-{when:%m%d}", taxable, when, inter=False, pos="Maharashtra")

def statuses(res):
    return {r["number"]: r["status"] for r in res["reconciliation"]["rows"]}

def claim_event(number="A1", igst=1_800.0, period="Jun-2025", **kw):
    from ledger.gstr.gstr2b import GSTR2BReconciler
    itc_key = GSTR2BReconciler().itc_key
    base = {"event": "claim", "key": itc_key(SUP1, number, "invoice"), "kind": "invoice", "gstin": SUP1, "vendor": "S",
            "number": number, "invoice_date": "2025-06-05", "invoice_value": 11_800.0, "igst": igst, "cgst": 0.0, "sgst": 0.0,
            "cess": 0.0, "reason": "", "bill_id": None, "source": "2b"}
    base.update(kw)
    return base

class TestLedgerService:
    def test_recommitting_a_period_replaces_its_events(self, env):
        s1 = env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1"), claim_event("A2")], summary={"n": 1})
        assert s1["ok"] and s1["event_count"] == 2
        s2 = env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1")], summary={"n": 1})
        assert s2["event_count"] == 1 and s2["snapshot_hash"] == s1["snapshot_hash"]      
        assert len(env.itc.list_events(user_id="u1", period_label="Jun-2025")["events"]) == 1
        s3 = env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1")], summary={"n": 2})
        assert s3["snapshot_hash"] != s1["snapshot_hash"]
        assert len(env.itc.list_periods(user_id="u1")["periods"]) == 1

    def test_validation(self, env):
        assert env.itc.commit_period(user_id="u1", period_label="  ", events=[], summary={})["code"] == "validation"
        assert env.itc.commit_period(user_id="u1", period_label="P", events=[{"event": "refund", "key": "k"}], summary={})["code"] == "validation"
        assert env.itc.commit_period(user_id="u1", period_label="P", events=[{"event": "claim"}], summary={})["code"] == "validation"

    def test_uncommit_and_reset(self, env):
        env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1")], summary={})
        assert env.itc.uncommit_period(user_id="u1", period_label="Jun-2025")["events_removed"] == 1
        assert env.itc.uncommit_period(user_id="u1", period_label="Jun-2025")["code"] == "not_found"
        env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1")], summary={})
        key = claim_event("A1")["key"]
        assert env.itc.reset_invoice(user_id="u1", key=key)["ok"] and env.itc.reset_invoice(user_id="u1", key=key)["code"] == "not_found"

    def test_invoice_states_and_summary(self, env):
        env.itc.commit_period(user_id="u1", period_label="Jun-2025", summary={}, events=[
            claim_event("A1", 1_800), claim_event("A2", 900), claim_event("A3", event="disallow", igst=0, reason="Blocked credit")])
        env.itc.commit_period(user_id="u1", period_label="Jul-2025", summary={}, events=[
            claim_event("A2", 900, period="Jul-2025", event="reversal", reason="Rule 37")])
        inv_states = {i["number"]: i["state"] for i in env.itc.list_invoices(user_id="u1")["invoices"]}
        assert inv_states == {"A1": "claimed", "A2": "reversed", "A3": "disallowed"}
        assert [i["number"] for i in env.itc.list_invoices(user_id="u1", state="claimed")["invoices"]] == ["A1"]
        summary = env.itc.ledger_summary(user_id="u1")
        assert summary["net_itc_held"]["igst"] == 1_800 and summary["invoices"] == {"claimed": 1, "reversed": 1, "disallowed": 1}
        assert summary["by_period"]["Jul-2025"]["net"]["igst"] == -900

    def test_ledgers_are_private_to_each_user(self, env):
        env.itc.commit_period(user_id="u1", period_label="Jun-2025", events=[claim_event("A1")], summary={})
        assert env.itc.list_events(user_id="u2")["events"] == [] and env.itc.list_periods(user_id="u2")["periods"] == []
        assert env.itc.uncommit_period(user_id="u2", period_label="Jun-2025")["code"] == "not_found"

class TestPayments:
    def test_suggest_confirm_and_do_not_suggest_again(self, env):
        b1 = env.bill("input", "INV-1001", 10_000, date(2025, 6, 5), vendor="Alpha Steel Pvt Ltd")
        (row,) = env.bank([(date(2025, 6, 20), 11_800.0, "NEFT ALPHA STEEL PVT LTD INV 1001")])
        sug = env.pay.suggest(user_id="u1")
        assert sug["counts"] == {"high": 1, "medium": 0} and sug["proposals"][0]["bills"][0]["bill_id"] == b1
        link = {"bill_id": b1, "amount": 11_800.0, "paid_date": "2025-06-20", "bank_statement_id": row, "confidence": "high"}
        res = env.pay.confirm(user_id="u1", links=[link])
        assert res["ok"] and len(res["created"]) == 1 and res["created"][0]["source"] == "bank"
        assert env.pay.confirm(user_id="u1", links=[link])["skipped_existing"] == 1                
        assert env.pay.suggest(user_id="u1")["proposals"] == []

    def test_payment_net_of_tds_is_recognised(self, env):
        from database import TDSEntryModel
        b = env.bill("input", "S-77", 50_000, date(2025, 6, 6), vendor="Sharma Associates", rate=0.0)
        env.db.run(lambda s: s.add(TDSEntryModel(
            user_id="u1", entry_id="TDS-0001", date=date(2025, 6, 6), deductee_name="Sharma Associates", section_code="194J_b", gross_amount=50_000,
            tds_base=50_000, tds_rate=10.0, tds_amount=5_000, net_payment=45_000, invoice_number="S-77")))
        env.bank([(date(2025, 6, 25), 45_000.0, "IMPS SHARMA ASSOC payment")])
        p = env.pay.suggest(user_id="u1")["proposals"][0]
        assert p["bills"][0]["bill_id"] == b and any("net of TDS" in r for r in p["reasons"])

    def test_overpayment_and_bank_row_overuse_are_rejected(self, env):
        b1 = env.bill("input", "INV-1001", 10_000, date(2025, 6, 5))
        b2 = env.bill("input", "INV-1002", 10_000, date(2025, 6, 5))
        (row,) = env.bank([(date(2025, 6, 20), 11_800.0, "NEFT")])
        too_much = env.pay.confirm(user_id="u1", links=[{"bill_id": b1, "amount": 20_000, "paid_date": "2025-06-20"}])
        assert too_much["code"] == "validation" and "exceed the invoice total" in too_much["error"]
        over_row = env.pay.confirm(user_id="u1", links=[
            {"bill_id": b1, "amount": 11_800, "paid_date": "2025-06-20", "bank_statement_id": row},
            {"bill_id": b2, "amount": 5_000, "paid_date": "2025-06-20", "bank_statement_id": row}])
        assert over_row["code"] == "validation" and "debited in that bank row" in over_row["error"]
        assert env.pay.list_payments(user_id="u1")["payments"] == []           

    def test_one_bank_row_can_pay_several_bills(self, env):
        b1 = env.bill("input", "D-9", 10_000, date(2025, 6, 7), vendor="Delta Logistics")
        b2 = env.bill("input", "D-10", 15_000, date(2025, 6, 8), vendor="Delta Logistics")
        (row,) = env.bank([(date(2025, 6, 28), 29_500.0, "RTGS DELTA LOGISTICS")])
        prop = env.pay.suggest(user_id="u1")["proposals"][0]
        assert prop["kind"] == "multi" and prop["confidence"] == "medium"
        res = env.pay.confirm(user_id="u1", links=[
            {"bill_id": b1, "amount": 11_800, "paid_date": "2025-06-28", "bank_statement_id": row},
            {"bill_id": b2, "amount": 17_700, "paid_date": "2025-06-28", "bank_statement_id": row}])
        assert res["ok"] and len(res["created"]) == 2

    def test_manual_payment_list_and_delete(self, env):
        b = env.bill("input", "INV-1", 10_000, date(2025, 6, 5))
        res = env.pay.record_manual(user_id="u1", bill_id=b, amount=4_000, paid_date="2025-06-10", note="cash")
        assert res["ok"] and res["created"][0]["source"] == "manual"
        assert [p["amount"] for p in env.pay.list_payments(user_id="u1", bill_id=b)["payments"]] == [4_000]
        assert env.pay.record_manual(user_id="u1", bill_id=b, amount=0, paid_date="2025-06-10")["code"] == "validation"
        assert env.pay.record_manual(user_id="u1", bill_id=b, amount=1, paid_date="not a date")["code"] == "validation"
        pid = res["created"][0]["id"]
        assert env.pay.delete_payment(user_id="u2", payment_id=pid)["code"] == "not_found"
        assert env.pay.delete_payment(user_id="u1", payment_id=pid)["ok"]

    def test_users_cannot_link_each_others_bills_or_bank_rows(self, env):
        b_other = env.bill("input", "X-1", 10_000, date(2025, 6, 5), user="u2")
        (row_other,) = env.bank([(date(2025, 6, 20), 11_800.0, "NEFT")], user="u2")
        b_mine = env.bill("input", "M-1", 10_000, date(2025, 6, 5))
        assert env.pay.confirm(user_id="u1", links=[{"bill_id": b_other, "amount": 100, "paid_date": "2025-06-20"}])["code"] == "validation"
        assert env.pay.confirm(user_id="u1", links=[{"bill_id": b_mine, "amount": 100, "paid_date": "2025-06-20",
                                                     "bank_statement_id": row_other}])["code"] == "validation"
        assert env.pay.suggest(user_id="u1")["proposals"] == []                   

    def test_the_same_statement_uploaded_twice_is_not_double_counted(self, env):
        b = env.bill("input", "INV-1001", 10_000, date(2025, 6, 5), vendor="Alpha Steel")
        rows = [(date(2025, 6, 20), 11_800.0, "NEFT ALPHA STEEL INV 1001")]
        first = env.bank(rows)
        env.bank(rows)                                                          
        sug = env.pay.suggest(user_id="u1")
        assert len(sug["proposals"]) == 1
        env.pay.confirm(user_id="u1", links=[{"bill_id": b, "amount": 11_800, "paid_date": "2025-06-20", "bank_statement_id": first[0]}])
        assert env.pay.suggest(user_id="u1")["proposals"] == []                     

    def test_auto_link_confirms_only_high_confidence_proposals(self, env):
        env.bill("input", "INV-1001", 10_000, date(2025, 6, 5), vendor="Alpha Steel")
        env.bill("input", "D-9", 10_000, date(2025, 6, 7), vendor="Delta Logistics")
        env.bill("input", "D-10", 15_000, date(2025, 6, 8), vendor="Delta Logistics")
        env.bank([(date(2025, 6, 20), 11_800.0, "NEFT ALPHA STEEL INV 1001"), (date(2025, 6, 28), 29_500.0, "RTGS DELTA LOGISTICS")])
        res = env.pay.auto_link(user_id="u1")
        assert res["ok"] and len(res["created"]) == 1 and res["remaining_for_review"] == 1
        assert len(env.pay.list_payments(user_id="u1")["payments"]) == 1

def june_world(e):
    sales(e, date(2025, 6, 10))
    e.bill("input", "P1", 100_000, date(2025, 6, 5))
    e.bill("input", "P2", 20_000, date(2025, 6, 5), desc="Catering for annual day")
    e.bill("input", "P3", 50_000, date(2025, 6, 6))
    return two_b([inv("P1", 100_000, "05-06-2025"), inv("P2", 20_000, "05-06-2025")])

class TestMultiMonth:
    def test_commit_records_claims_and_disallowances(self, env):
        june_2b = june_world(env)
        res = env.gstr.generate_gstr3b("u1", gstr2b=june_2b, commit=True, **JUN)
        assert res["status"] == "success" and res["ledger"]["committed"] and res["ledger"]["event_count"] == 2
        assert res["summary"]["itc_claimed_net"] == 18_000 and res["summary"]["itc_at_risk_not_in_2b"] == 9_000
        states = {i["number"]: i["state"] for i in env.itc.list_invoices(user_id="u1")["invoices"]}
        assert states == {"P1": "claimed", "P2": "disallowed"}                      # P3 is still open
        assert env.itc.get_period(user_id="u1", period_label="Jun-2025")["period"]["summary"]["summary"]["itc_claimed_net"] == 18_000

    def test_a_dry_run_changes_nothing(self, env):
        env.gstr.generate_gstr3b("u1", gstr2b=june_world(env), **JUN)
        assert env.itc.list_events(user_id="u1")["events"] == []

    def test_commit_needs_a_2b(self, env):
        june_world(env)
        res = env.gstr.generate_gstr3b("u1", gstr2b=None, commit=True, **JUN)
        assert res["status"] == "failed" and "GSTR-2B is required" in res["error"]

    def test_july_stops_the_noise_and_catches_a_duplicate_claim(self, env):
        env.gstr.generate_gstr3b("u1", gstr2b=june_world(env), commit=True, **JUN)
        sales(env, date(2025, 7, 10), 10_000)
        env.bill("input", "P4", 10_000, date(2025, 7, 4))
        july_2b = two_b([inv("P3", 50_000, "06-06-2025"), inv("P4", 10_000, "04-07-2025"), inv("P1", 100_000, "05-06-2025")])
        res = env.gstr.generate_gstr3b("u1", gstr2b=july_2b, **JUL)

        assert statuses(res) == {"P3": "matched", "P4": "matched", "P1": "already_claimed"}
        assert res["ledger"]["hidden"] == {"already_claimed": 0, "disallowed": 1}  
        t4 = res["gstr3b"]["table_4"]
        assert t4["A"]["5_all_other"]["igst"] == 18_000 + 9_000 + 1_800            
        assert t4["C_net_itc"]["igst"] == 10_800                                    
        why = [d["reason"] for d in t4["reversal_detail"] if d["number"] == "P1"]
        assert why and why[0].startswith("Already claimed in Jun-2025")
        assert res["gstr3b"]["review"]["already_claimed"][0]["number"] == "P1"

    def test_an_unclaimed_invoice_stays_at_risk_but_claimed_ones_disappear(self, env):
        env.gstr.generate_gstr3b("u1", gstr2b=june_world(env), commit=True, **JUN)
        sales(env, date(2025, 7, 10), 10_000)
        res = env.gstr.generate_gstr3b("u1", gstr2b=two_b([]), **JUL)
        assert statuses(res) == {"P3": "not_in_2b"}                              
        assert res["summary"]["itc_at_risk_not_in_2b"] == 9_000
        assert res["ledger"]["hidden"] == {"already_claimed": 1, "disallowed": 1}
        # the old behaviour, for comparison: everything in the window looks "not in 2B"
        noisy = env.gstr.generate_gstr3b("u1", gstr2b=two_b([]), options={"use_ledger": False}, **JUL)
        assert set(statuses(noisy)) == {"P1", "P2", "P3"} and noisy["summary"]["itc_at_risk_not_in_2b"] == 18_000 + 3_600 + 9_000

    def test_recommitting_a_period_is_idempotent_and_july_is_unaffected(self, env):
        june_2b = june_world(env)
        a = env.gstr.generate_gstr3b("u1", gstr2b=june_2b, commit=True, **JUN)
        b = env.gstr.generate_gstr3b("u1", gstr2b=june_2b, commit=True, **JUN)
        assert a["ledger"]["snapshot_hash"] == b["ledger"]["snapshot_hash"] and b["ledger"]["event_count"] == a["ledger"]["event_count"]
        assert a["summary"] == b["summary"]                      
        assert len(env.itc.list_events(user_id="u1")["events"]) == 2

    def test_uncommitting_restores_the_period(self, env):
        june_2b = june_world(env)
        env.gstr.generate_gstr3b("u1", gstr2b=june_2b, commit=True, **JUN)
        env.itc.uncommit_period(user_id="u1", period_label="Jun-2025")
        sales(env, date(2025, 7, 10), 10_000)
        res = env.gstr.generate_gstr3b("u1", gstr2b=two_b([]), **JUL)
        assert set(statuses(res)) == {"P1", "P2", "P3"}

    def test_the_first_run_warns_when_the_ledger_is_empty(self, env):
        res = env.gstr.generate_gstr3b("u1", gstr2b=june_world(env), **JUN)
        assert any("ITC ledger is empty" in w for w in res["gstr3b"]["warnings"])
        env.gstr.generate_gstr3b("u1", gstr2b=two_b([inv("P1", 100_000, "05-06-2025"), inv("P2", 20_000, "05-06-2025")]), commit=True, **JUN)
        again = env.gstr.generate_gstr3b("u1", gstr2b=two_b([]), **JUL)
        assert not any("ITC ledger is empty" in w for w in again["gstr3b"]["warnings"])

    def test_linked_payments_reach_the_reconciliation(self, env):
        june_2b = june_world(env)
        from database import BillModel
        b1 = env.db.run(lambda s: s.query(BillModel).filter_by(invoice_number="P1").one().id)
        env.pay.record_manual(user_id="u1", bill_id=b1, amount=118_000, paid_date="2025-06-12")
        res = env.gstr.generate_gstr3b("u1", gstr2b=june_2b, **JUN)
        row = next(r for r in res["reconciliation"]["rows"] if r["number"] == "P1")
        assert row["payment"]["state"] == "paid"


class TestRule37AcrossMonths:

    def setup_aged(self, env, **extra):
        bill_id = env.bill("input", "AGED", 10_000, date(2024, 12, 2), **extra)
        env.gstr.generate_gstr3b("u1", period_label="Jan-2025", period_start="2025-01-01", period_end="2025-01-31",
                               gstr2b=two_b([inv("AGED", 10_000, "02-12-2024")]), commit=True)
        return bill_id

    def june(self, env, **kw):
        return env.gstr.generate_gstr3b("u1", gstr2b=two_b([]), **{**JUN, **kw})

    def test_the_invoice_is_claimed_in_january(self, env):
        self.setup_aged(env)
        assert {i["number"]: i["claim_period"] for i in env.itc.list_invoices(user_id="u1", state="claimed")["invoices"]} == {"AGED": "Jan-2025"}

    def test_without_payment_information_it_is_a_question(self, env):
        self.setup_aged(env)
        res = self.june(env)
        r37 = res["gstr3b"]["review"]["rule_37"]
        assert [d["number"] for d in r37["payment_unknown"]] == ["AGED"] and r37["due_now"] == []
        assert res["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == 0

    def test_part_payment_is_reversed_proportionately_in_june(self, env):
        bill_id = self.setup_aged(env)
        env.pay.record_manual(user_id="u1", bill_id=bill_id, amount=4_720, paid_date="2025-02-10")
        res = self.june(env)
        assert res["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == pytest.approx(1_080)
        detail = next(d for d in res["gstr3b"]["table_4"]["reversal_detail"] if d["number"] == "AGED")
        assert "claimed in Jan-2025" in detail["reason"] and "60%" in detail["reason"]

    def test_a_paid_invoice_is_left_alone(self, env):
        bill_id = self.setup_aged(env)
        env.pay.record_manual(user_id="u1", bill_id=bill_id, amount=11_800, paid_date="2025-02-10")
        res = self.june(env)
        assert res["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == 0 and res["gstr3b"]["review"]["rule_37"]["payment_unknown"] == []

    def test_unpaid_in_full_then_committed_then_paid_late_then_reclaimed(self, env):
        bill_id = self.setup_aged(env)

        from database import BillModel
        def _set_paid_zero(session):
            b = session.query(BillModel).filter_by(id=bill_id).one()
            raw = dict(b.raw_extracted_data)
            raw["paid_amount"] = 0.0
            b.raw_extracted_data = raw
        env.db.run(_set_paid_zero)
        june = self.june(env, commit=True)
        assert june["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == 1_800 and june["ledger"]["committed"]
        st = {i["number"]: i["state"] for i in env.itc.list_invoices(user_id="u1")["invoices"]}
        assert st["AGED"] == "reversed"

        again = self.june(env)
        assert again["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == 1_800

        env.pay.record_manual(user_id="u1", bill_id=bill_id, amount=11_800, paid_date="2025-08-20")
        sep_args = dict(period_label="Sep-2025", period_start="2025-09-01", period_end="2025-09-30", gstr2b=two_b([]))
        sep = env.gstr.generate_gstr3b("u1", **sep_args)
        cands = sep["gstr3b"]["review"]["reclaim_candidates"]
        assert [c["number"] for c in cands] == ["AGED"] and cands[0]["amounts"]["igst"] == 1_800
        assert sep["gstr3b"]["table_4"]["C_net_itc"]["igst"] == 0                     

        sep_auto = env.gstr.generate_gstr3b("u1", options={"auto_reclaim": True}, commit=True, **sep_args)
        t4 = sep_auto["gstr3b"]["table_4"]
        assert t4["C_net_itc"]["igst"] == 1_800 and t4["D"]["1_reclaimed"]["igst"] == 1_800
        assert {i["number"]: i["state"] for i in env.itc.list_invoices(user_id="u1")["invoices"]}["AGED"] == "claimed"

        oct_ = env.gstr.generate_gstr3b("u1", period_label="Oct-2025", period_start="2025-10-01", period_end="2025-10-31", gstr2b=two_b([]))
        assert oct_["gstr3b"]["review"]["reclaim_candidates"] == []
        assert oct_["gstr3b"]["table_4"]["B"]["2_others"]["igst"] == 0
