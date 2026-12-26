from __future__ import annotations

from datetime import date

import pytest

OWN = "27AAPFU0939F1ZV"         
SUP1 = "29AAGCB7383J1Z4"         
OTHER_FILER = "29AAGCB7383J1Z4"

@pytest.fixture()
def env(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("openpyxl")
    for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                        "DATABASE_URL": "postgresql://u:p@localhost:5432/db", "STORAGE_DIR": str(tmp_path / "s")}.items():
        monkeypatch.setenv(name, value)
    try:
        from database import BillModel, DatabaseManager
        from Backend.database.tables.user import User
        from service.ledger_service.store_ledger_data import PushLedgerData
        from service.firm_service.profile_service import ProfileService
        from service.gstr_service.generate_gstr import GenerateGSTR
        from service.pipeline.bill.bill_pipeline import RunBill
    except ImportError as exc:
        pytest.skip(f"service layer not importable here: {exc}")

    db = DatabaseManager(f"sqlite:///{tmp_path / 'g3.db'}")         
    db.init_db()
    for uid in ("u1", "u2"):
        db.run(lambda s, uid=uid: s.add(User(id=uid, password_hash="x", first_name=uid, phone_no=uid)))

    rb = RunBill.__new__(RunBill)
    rb.db_manager = db
    rb.ledger_service = PushLedgerData(db_manager=db)
    gstr = GenerateGSTR(db_manager=db, ledger_service=rb.ledger_service)

    class Env:
        pass
    e = Env()
    e.db, e.rb, e.gstr, e.profiles, e.tmp = db, rb, gstr, ProfileService(db), tmp_path

    def add(direction, number, taxable, when, *, user="u1", rate=18.0, inter=True, vendor_gstin=SUP1, desc="supplies",
            buyer_gstin=None, pos=None, **extra):
        tax = round(taxable * rate / 100, 2)
        raw = {"direction": direction, "_status": "ok", "invoice_number": number,
               "invoice_date": when.strftime("%d-%m-%Y"), "taxable_amount": taxable, "grand_total": taxable + tax,
               "cgst_amount": 0 if inter else tax / 2, "sgst_amount": 0 if inter else tax / 2,
               "igst_amount": tax if inter else 0, "cgst_rate": 0 if inter else rate / 2,
               "sgst_rate": 0 if inter else rate / 2, "igst_rate": rate if inter else 0, "narration": desc,
               "items": [{"hsn_sac": "8471", "amount": taxable, "quantity": 1, "unit": "NOS", "description": desc}]}
        if direction == "output":
            raw.update({"vendor_gstin": OWN, "vendor_name": "Me", "buyer_name": "Customer",
                        "buyer_gstin": buyer_gstin, "place_of_supply": pos})
        else:
            raw.update({"vendor_gstin": vendor_gstin, "vendor_name": "Supplier"})
        raw.update(extra)
        db.run(lambda s: s.add(BillModel(user_id=user, direction=direction, status="processed", bill_date=when,
                                         invoice_number=number, raw_extracted_data=raw)))
    e.add = add
    yield e
    db.dispose()

def two_b(invs, ctin=SUP1, receiver=OWN):
    return {"data": {"gstin": receiver, "rtnprd": "062025", "docdata": {"b2b": [{"ctin": ctin, "trdnm": "S", "inv": invs}]}}}

def inv(number, taxable, dt="05-06-2025", itcavl="Y"):
    return {"inum": number, "dt": dt, "itcavl": itcavl, "rev": "N", "txval": taxable,
            "igst": round(taxable * 0.18, 2), "cgst": 0.0, "sgst": 0.0, "cess": 0.0}

def seed(e):
    e.profiles.create_profile(user_id="u1", data={"legal_name": "Acme", "gstin": OWN})
    e.add("output", "S1", 200_000, date(2025, 6, 10), inter=False, pos="Maharashtra")
    e.add("output", "S2", 100_000, date(2025, 6, 12), buyer_gstin=SUP1, pos="Karnataka")
    e.add("input", "P1", 100_000, date(2025, 6, 5))
    e.add("input", "P2", 20_000, date(2025, 6, 5), desc="Catering for annual day")
    e.add("input", "P3", 50_000, date(2025, 6, 6))
    e.add("input", "P0", 10_000, date(2025, 5, 20))          
    e.add("input", "OLD", 99_000, date(2025, 3, 15))       

def run(e, gstr2b, **kw):
    return e.gstr.generate_gstr3b("u1", "Jun-2025", "2025-06-01", "2025-06-30", gstr2b=gstr2b, **kw)

GOOD_2B = two_b([inv("P1", 100_000), inv("P2", 20_000), inv("P0", 10_000, dt="20-05-2025"), inv("X9", 10_000, dt="09-06-2025")])

class TestGenerate:
    def test_gstr1_resolves_direction_from_business_gstin_before_filtering(self, env):
        from database import BillModel

        raw = {
            "document": {
                "document_type": "Invoice",
                "invoice_number": "SALE-1",
                "invoice_date": "2025-06-05",
                "place_of_supply": "Karnataka",
            },
            "seller": {"name": "Acme", "gstin": OWN},
            "buyer": {"name": "Customer"},
            "totals": {
                "taxable_amount": 100.0,
                "igst_amount": 18.0,
                "grand_total": 118.0,
            },
            "tax_rates": {"igst": 18.0},
            "direction": "purchase",
        }
        env.db.run(lambda session: session.add(BillModel(
            user_id="u1",
            business_gstin=OWN,
            direction="input",
            status="processed",
            bill_date=date(2025, 6, 5),
            raw_extracted_data=raw,
        )))

        result = env.gstr.generate_gstr1(
            "u1",
            "Jun-2025",
            "2025-06-01",
            "2025-06-30",
            supplier_gstin=OWN,
        )

        assert result["bills_considered"] == 1
        assert result["totals"]["total_taxable"] == 100.0

    def test_process_bill_persists_parser_invoice_date(self, env):
        from database import BillModel

        raw = {
            "document": {
                "document_type": "Invoice",
                "invoice_number": "INV-DATE-1",
                "invoice_date": "2025-06-05",
            },
            "seller": {"name": "Supplier", "gstin": SUP1},
            "buyer": {"name": "Acme", "gstin": OWN},
            "totals": {
                "taxable_amount": 1_000.0,
                "igst_amount": 180.0,
                "grand_total": 1_180.0,
            },
            "tax_rates": {"igst": 18.0},
            "direction": "purchase",
            "warnings": ["Review parser output."],
        }
        bill_id = env.rb.create_bill(
            user_id="u1",
            direction="input",
            raw_extracted_data=raw,
            business_gstin=OWN,
        )

        result = env.rb.process_bill(bill_id)
        stored_date = env.db.run(
            lambda session: session.query(BillModel.bill_date)
            .filter(BillModel.id == bill_id)
            .scalar()
        )

        assert result["status"] == "success"
        assert "Review parser output." in result["warnings"]
        assert stored_date == date(2025, 6, 5)

    def test_nested_bill_flows_through_storage_and_gstr1_period_selection(self, env):
        from database import BillModel

        raw = {
            "document": {
                "document_type": "Invoice",
                "invoice_number": "SALE-DATE-1",
                "invoice_date": "05/06/2025",
            },
            "seller": {"name": "Acme", "gstin": OWN},
            "buyer": {"name": "Customer", "gstin": SUP1},
            "items": [{
                "description": "Widget",
                "hsn_code": "8471",
                "quantity": 1,
                "unit": "NOS",
                "taxable_amount": 100.0,
                "igst_rate": 18.0,
                "igst_amount": 18.0,
                "total": 118.0,
            }],
            "totals": {
                "taxable_amount": 100.0,
                "igst_amount": 18.0,
                "grand_total": 118.0,
            },
            "tax_rates": {"igst": 18.0},
            "direction": "purchase",
            "warnings": ["Verify customer registration."],
        }
        bill_id = env.rb.create_bill(
            user_id="u1",
            direction="input",
            raw_extracted_data=raw,
            business_gstin=OWN,
        )

        processed = env.rb.process_bill(bill_id)
        stored = env.db.run(
            lambda session: session.query(BillModel)
            .filter(BillModel.id == bill_id)
            .one()
        )
        report = env.gstr.generate_gstr1(
            "u1",
            "Jun-2025",
            "2025-06-01",
            "2025-06-30",
            supplier_gstin=OWN,
        )
        listed = env.rb.list_bills("u1")["bills"][0]

        assert processed["status"] == "success"
        assert processed["direction"] == "output"
        assert "Verify customer registration." in processed["warnings"]
        assert stored.bill_date == date(2025, 6, 5)
        assert report["bills_considered"] == 1
        assert report["totals"]["total_taxable"] == 100.0
        assert listed["invoice_date"] == "2025-06-05"
        assert "Verify customer registration." in listed["warnings"]

    def test_database_initialization_backfills_existing_bill_dates(self, env):
        from database import BillModel

        def add_legacy_bill(session):
            bill = BillModel(
                user_id="u1",
                direction="input",
                status="processed",
                raw_extracted_data={
                    "document": {"invoice_date": "05-06-2025"}
                },
            )
            session.add(bill)
            session.flush()
            return bill.id

        bill_id = env.db.run(add_legacy_bill)

        env.db.init_db()
        stored_date = env.db.run(
            lambda session: session.query(BillModel.bill_date)
            .filter(BillModel.id == bill_id)
            .scalar()
        )

        assert stored_date == date(2025, 6, 5)

    def test_gstr1_persistence_populates_structured_dates_and_note_reference(self, env):
        from database import GSTR1RecordModel

        ok = env.rb.ledger_service.replace_gstr1_period(
            user_id="u1",
            period_label="Jun-2025",
            gstr1={
                "b2b": [{
                    "invoice_number": "INV-1",
                    "invoice_date": "05-06-2025",
                    "invoice_value": 118.0,
                    "receiver_gstin": SUP1,
                    "receiver_name": "Supplier",
                    "place_of_supply": "Karnataka",
                    "gst_rate": 18.0,
                    "taxable_value": 100.0,
                    "igst": 18.0,
                    "cgst": 0.0,
                    "sgst": 0.0,
                    "cess": 0.0,
                }],
                "cdn_registered": [{
                    "note_number": "CN-1",
                    "note_date": "06-06-2025",
                    "original_invoice_number": "INV-1",
                    "note_value": 59.0,
                    "receiver_gstin": SUP1,
                    "receiver_name": "Supplier",
                    "place_of_supply": "Karnataka",
                    "gst_rate": 18.0,
                    "taxable_value": 50.0,
                    "igst": 9.0,
                    "cgst": 0.0,
                    "sgst": 0.0,
                    "cess": 0.0,
                }],
            },
        )
        rows = env.db.run(
            lambda session: session.query(GSTR1RecordModel)
            .filter(GSTR1RecordModel.user_id == "u1")
            .order_by(GSTR1RecordModel.table_type)
            .all()
        )
        stored = {row.table_type: row for row in rows}

        assert ok
        assert stored["b2b"].invoice_date == date(2025, 6, 5)
        assert stored["cdnr"].invoice_date == date(2025, 6, 6)
        assert stored["cdnr"].original_invoice_number == "INV-1"

    def test_full_scenario(self, env):
        seed(env)
        res = run(env, GOOD_2B)
        assert res["status"] == "success" and res["profile_used"] and res["supplier_gstin"] == OWN
        assert res["books_from"] == "2025-04-01"      
        assert res["documents"] == {"sales": 2, "purchases": 4, "gstr2b": 4}    
        s = res["summary"]
        assert s["output_tax"] == 54_000
        assert s["itc_claimed_net"] == 19_800 and s["itc_withheld"] == 5_400 and s["itc_at_risk_not_in_2b"] == 9_000
        assert s["itc_basis"] == "gstr2b"
        assert s["cash_payable"] == 54_000 - 19_800
        statuses = {r["number"]: r["status"] for r in res["reconciliation"]["rows"]}
        assert statuses == {"P1": "matched", "P2": "matched", "P0": "matched", "P3": "not_in_2b", "X9": "not_in_books"}

    def test_outward_side_matches_what_gstr1_reports(self, env):
        seed(env)
        res = run(env, GOOD_2B)
        a = res["gstr3b"]["table_3_1"]["a_taxable"]
        g1 = env.gstr.generate_gstr1("u1", "Jun-2025", "2025-06-01", "2025-06-30")
        assert a["taxable"] == g1["totals"]["total_taxable"]
        assert (a["igst"], a["cgst"], a["sgst"]) == (g1["totals"]["total_igst"], g1["totals"]["total_cgst"], g1["totals"]["total_sgst"])

    def test_without_2b_the_itc_is_marked_unverified(self, env):
        seed(env)
        res = run(env, None)
        assert res["summary"]["itc_basis"] == "books_unverified" and res["reconciliation"] is None
        assert any("UNVERIFIED" in w for w in res["gstr3b"]["warnings"])

    def test_options_change_the_claim(self, env):
        seed(env)
        res = run(env, GOOD_2B, options={"include_unbooked_2b": True, "opening_credit": {"cgst": 1_000, "sgst": 1_000}})
        assert res["summary"]["itc_claimed_net"] == 19_800 + 1_800        
        pay = res["gstr3b"]["payment"]
        assert pay["credit_available"]["cgst"] == 1_000 and pay["credit_available"]["igst"] == 21_600

    def test_reverse_charge_comes_from_the_bill_data(self, env):
        seed(env)
        env.add("input", "G1", 10_000, date(2025, 6, 7), rate=0, vendor_gstin="", reverse_charge="Y", rcm_rate=18,
                place_of_supply="Karnataka")
        res = run(env, GOOD_2B)
        assert res["gstr3b"]["table_3_1"]["d_reverse_charge"]["igst"] == 1_800
        assert res["gstr3b"]["payment"]["rcm_cash"]["igst"] == 1_800

    def test_unpaid_invoice_whose_181st_day_falls_in_the_period_is_reversed(self, env):
        seed(env)
        env.add("input", "AGED", 10_000, date(2024, 12, 2), paid_amount=0)
        res = run(env, two_b([inv("P1", 100_000), inv("AGED", 10_000, dt="02-12-2024")]), options={"books_from": "2024-12-01"})
        due = res["gstr3b"]["review"]["rule_37"]["due_now"]
        assert [d["number"] for d in due] == ["AGED"]
        assert res["gstr3b"]["table_4"]["B"]["2_others"]["igst"] >= 1_800
        reasons = [d["reason"] for d in res["gstr3b"]["table_4"]["reversal_detail"] if d["number"] == "AGED"]
        assert reasons and reasons[0].startswith("Rule 37")

    def test_another_users_data_is_ignored(self, env):
        seed(env)
        env.add("input", "FOREIGN", 500_000, date(2025, 6, 5), user="u2")
        res = run(env, GOOD_2B)
        assert res["documents"]["purchases"] == 4

    def test_without_a_profile_it_still_works_and_says_so(self, env):
        env.add("output", "S1", 100_000, date(2025, 6, 10), inter=False, pos="Maharashtra")
        env.add("input", "P1", 100_000, date(2025, 6, 5))
        res = run(env, two_b([inv("P1", 100_000)]))
        assert res["status"] == "success" and res["profile_used"] is False
        assert any("No business profile" in w for w in res["gstr3b"]["warnings"])

class TestSafetyChecks:
    def test_a_2b_for_a_different_gstin_is_refused(self, env):
        seed(env)
        res = run(env, two_b([inv("P1", 100_000)], receiver="33AAACI1681G1ZV"))
        assert res["status"] == "failed" and "belongs to GSTIN 33AAACI1681G1ZV" in res["error"]

    def test_a_file_that_is_not_a_2b_is_refused(self, env):
        seed(env)
        res = run(env, {"hello": "world"})
        assert res["status"] == "failed" and "Not a GSTR-2B" in res["error"]

    @pytest.mark.parametrize("options,message", [
        ({"bogus": 1}, "Unknown option"), ({"accept_probable": "yes"}, "true or false"),
        ({"opening_credit": {"igst": -5}}, "cannot be negative"), ({"opening_credit": {"foo": 1}}, "igst / cgst / sgst / cess"),
        ({"opening_credit": {"igst": "abc"}}, "must be numbers"), ({"books_from": "May"}, "ISO date"),
        ({"rule_86b": "no"}, "true, false or null"),
    ])
    def test_invalid_options_are_rejected_before_any_work(self, env, options, message):
        seed(env)
        res = run(env, GOOD_2B, options=options)
        assert res["status"] == "failed" and message in res["error"]

    def test_invalid_period_is_rejected(self, env):
        assert env.gstr.generate_gstr3b("u1", "x", "2025-06-30", "2025-06-01")["status"] == "failed"
        assert env.gstr.generate_gstr3b("u1", "x", "June", "2025-06-30")["status"] == "failed"

class TestWorkbook:
    def test_workbook_has_the_three_sheets_and_the_numbers(self, env):
        import openpyxl
        seed(env)
        path = str(env.tmp / "gstr3b.xlsx")
        res = run(env, GOOD_2B, workbook_path=path)
        assert res["workbook_path"] == path
        wb = openpyxl.load_workbook(path)
        assert wb.sheetnames == ["3B Workings", "ITC Recon", "Action Items"]

        cells = {str(r[0]).strip(): r[1] for r in wb["3B Workings"].iter_rows(values_only=True) if isinstance(r[0], str)}
        assert cells["Output tax (3.1(a))"] == 54_000
        assert cells["Net ITC to claim (4(C))"] == 19_800
        assert cells["CASH PAYABLE"] == 34_200

        recon_rows = list(wb["ITC Recon"].iter_rows(min_row=5, values_only=True))
        by_invoice = {r[6]: r[0] for r in recon_rows if r[6]}
        assert by_invoice["P3"] == "In books, NOT in 2B" and by_invoice["X9"] == "In 2B, NOT in books"

        actions = "\n".join(str(c) for row in wb["Action Items"].iter_rows(values_only=True) for c in row if c)
        assert "Blocked credit" in actions and "ITC at risk" in actions and "In GSTR-2B but not in books" in actions

    def test_workbook_without_2b_has_no_recon_sheet(self, env):
        import openpyxl
        seed(env)
        path = str(env.tmp / "no2b.xlsx")
        run(env, None, workbook_path=path)
        assert openpyxl.load_workbook(path).sheetnames == ["3B Workings", "Action Items"]
