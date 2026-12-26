from __future__ import annotations

import random
from datetime import date

import pytest

from ledger.gstr.gstr1 import GSTR1Builder
from ledger.gstr.gstr2b import GSTR2BReconciler
from ledger.gstr.gstr3b import GSTR3BBuilder, set_off
from ledger.utils.helper import HEADS, norm_number

_gstr2b = GSTR2BReconciler()
claim_deadline = _gstr2b.claim_deadline
classify_eligibility = _gstr2b.classify_eligibility
parse_gstr2b = _gstr2b.parse_gstr2b

def reconcile_gstr2b(books, parsed, **kw):
    return GSTR2BReconciler(books=books, gstr2b=parsed).reconcile(**kw)

OWN = "27AAPFU0939F1ZV"         
SUP1 = "29AAGCB7383J1Z4"            
SUP1_OTHER_STATE = "27AAGCB7383J1Z" + "?"   
JUNE = (date(2025, 6, 1), date(2025, 6, 30))

def inv2b(number, taxable, igst=None, *, dt="05-06-2025", itcavl="Y", rsn="", rev="N", cgst=0.0, sgst=0.0, rate=18.0):
    igst = round(taxable * rate / 100, 2) if igst is None and not (cgst or sgst) else (igst or 0.0)
    d = {"inum": number, "dt": dt, "val": round(taxable + igst + cgst + sgst, 2), "itcavl": itcavl, "rev": rev,
         "txval": taxable, "igst": igst, "cgst": cgst, "sgst": sgst, "cess": 0.0}
    if rsn:
        d["rsn"] = rsn
    return d

def payload(invs=None, nts=None, ctin=SUP1, extra=None):
    docdata = {"b2b": [{"ctin": ctin, "trdnm": "Supplier", "inv": invs or []}]}
    if nts:
        docdata["cdnr"] = [{"ctin": ctin, "nt": nts}]
    docdata.update(extra or {})
    return {"data": {"gstin": OWN, "rtnprd": "062025", "docdata": docdata}}

def book(number, taxable, *, gstin=SUP1, rate=18.0, date_="05-06-2025", desc="supplies", inter=True, **extra):
    tax = round(taxable * rate / 100, 2)
    b = {"_status": "ok", "direction": "input", "vendor_gstin": gstin, "vendor_name": "Vendor",
         "invoice_number": number, "invoice_date": date_, "taxable_amount": taxable,
         "grand_total": round(taxable + tax, 2),
         "igst_amount": tax if inter else 0.0, "cgst_amount": 0.0 if inter else tax / 2,
         "sgst_amount": 0.0 if inter else tax / 2, "narration": desc}
    b.update(extra)
    return b

def recon(books, invs=None, nts=None, **kw):
    kw.setdefault("as_on", JUNE[1])
    return reconcile_gstr2b(books, parse_gstr2b(payload(invs, nts)), **kw)

def by_number(result, number):
    return next(r for r in result["rows"] if r["number"] == number)

def outward(inv, taxable, *, inter=False, pos=None, buyer=None):
    tax = round(taxable * 0.18, 2)
    return {"_status": "ok", "direction": "output", "vendor_gstin": OWN, "vendor_name": "Me",
            "invoice_number": inv, "invoice_date": "10-06-2025", "buyer_name": "C", "buyer_gstin": buyer,
            "taxable_amount": taxable, "grand_total": taxable + tax,
            "cgst_amount": 0 if inter else tax / 2, "sgst_amount": 0 if inter else tax / 2,
            "igst_amount": tax if inter else 0, "cgst_rate": 0 if inter else 9, "sgst_rate": 0 if inter else 9,
            "igst_rate": 18 if inter else 0, "place_of_supply": pos,
            "items": [{"hsn_sac": "8471", "amount": taxable, "quantity": 1, "unit": "NOS"}]}

def three_b(books, invs=None, outward_bills=None, *, with_2b=True, nts=None, extra=None, **kw):
    g1 = GSTR1Builder(outward_bills if outward_bills is not None else [outward("S1", 100_000)]).build("Jun-2025")
    rc = recon(books, invs, nts) if with_2b else None
    kw.setdefault("period_start", JUNE[0])
    kw.setdefault("period_end", JUNE[1])
    return GSTR3BBuilder(gstr1=g1, books=books, recon=rc, **kw).build()

class TestParse:
    def test_flat_invoice_amounts_and_notes(self):
        g = parse_gstr2b(payload([inv2b("A1", 10_000)], nts=[
            {"ntnum": "CN1", "typ": "C", "dt": "20-06-2025", "itcavl": "Y", "txval": 1_000, "igst": 180, "cgst": 0, "sgst": 0, "cess": 0}]))
        assert g.receiver_gstin == OWN and g.period == "062025"
        assert [(d.kind, d.number, d.igst) for d in g.docs] == [("invoice", "A1", 1800.0), ("credit", "CN1", 180.0)]

    def test_item_level_amounts_are_summed(self):
        node = {"inum": "A1", "dt": "05-06-2025", "itcavl": "Y",
                "items": [{"txval": 1000, "igst": 180, "cgst": 0, "sgst": 0, "cess": 0},
                          {"txval": 500, "igst": 90, "cgst": 0, "sgst": 0, "cess": 0}]}
        d = parse_gstr2b(payload([node])).docs[0]
        assert d.taxable == 1500 and d.igst == 270

    def test_itms_itm_det_layout(self):
        node = {"inum": "A1", "dt": "05-06-2025", "itcavl": "N",
                "itms": [{"itm_det": {"txval": 1000, "iamt": 0, "camt": 90, "samt": 90, "csamt": 0, "igst": 0, "cgst": 90, "sgst": 90}}]}
        d = parse_gstr2b(payload([node])).docs[0]
        assert (d.cgst, d.sgst, d.itc_available) == (90, 90, False)

    def test_unreconciled_sections_are_reported(self):
        g = parse_gstr2b(payload([inv2b("A1", 1000)], extra={"impg": [{"boenum": "1"}], "isd": [{"x": 1}, {"x": 2}]}))
        assert g.skipped == {"impg": 1, "isd": 2}
        assert any("Not reconciled" in w for w in g.warnings)

    def test_missing_availability_flag_defaults_to_available_with_a_warning(self):
        node = inv2b("A1", 1000)
        del node["itcavl"]
        g = parse_gstr2b(payload([node]))
        assert g.docs[0].itc_available and any("no ITC-availability flag" in w for w in g.warnings)

    @pytest.mark.parametrize("bad", [{}, {"data": {}}, {"data": {"docdata": {"x": 1}}}, [], "text"])
    def test_non_2b_input_is_rejected(self, bad):
        with pytest.raises(ValueError):
            parse_gstr2b(bad)

    def test_unwrapped_payload_is_accepted(self):
        assert len(parse_gstr2b(payload([inv2b("A1", 1000)])["data"]).docs) == 1

class TestHelpers:
    @pytest.mark.parametrize("a,b", [("INV/25-26/0012", "inv-25-26-12"), ("A 77", "A77"), ("000123", "123")])
    def test_invoice_number_normalisation(self, a, b):
        assert norm_number(a) == norm_number(b)

    def test_different_numbers_stay_different(self):
        assert norm_number("INV-12") != norm_number("INV-120")

    @pytest.mark.parametrize("invoice,deadline", [
        (date(2026, 2, 10), date(2026, 11, 30)),    
        (date(2026, 3, 31), date(2026, 11, 30)),
        (date(2026, 4, 1), date(2027, 11, 30)),    
        (date(2025, 4, 1), date(2026, 11, 30)),
    ])
    def test_claim_deadline_is_30_november_after_the_financial_year(self, invoice, deadline):
        assert claim_deadline(invoice) == deadline

    @pytest.mark.parametrize("text,category", [
        ("Outdoor catering for staff", "blocked"), ("Health club membership", "blocked"), ("Gift hampers", "blocked"),
        ("Life insurance premium", "blocked"), ("Motor car repair", "review"), ("Works contract", "review"),
        ("Parent company reimbursement", "eligible"), ("Office stationery", "eligible"), ("Gifted shares", "eligible"),
    ])
    def test_eligibility_keywords_are_whole_word(self, text, category):
        assert classify_eligibility(text)["category"] == category

class TestReconciliation:
    def test_exact_match_claims_the_2b_amount(self):
        r = recon([book("INV-25-26-12", 10_000)], [inv2b("INV/25-26/0012", 10_000)])
        row = r["rows"][0]
        assert (row["status"], row["match_basis"]) == ("matched", "exact")
        assert row["claimable"]["igst"] == 1_800 and row["potential"]["igst"] == 0

    def test_differences_within_tolerance_still_match(self):
        r = recon([book("A1", 10_000)], [inv2b("A1", 10_000, igst=1_800.60)])
        assert r["rows"][0]["status"] == "matched"
        assert r["rows"][0]["claimable"]["igst"] == 1_800        

    def test_amount_difference_is_a_mismatch_and_the_lower_figure_is_claimable(self):
        r = recon([book("A1", 10_000)], [inv2b("A1", 10_000, igst=1_500)])
        row = r["rows"][0]
        assert row["status"] == "mismatch" and row["claimable"]["igst"] == 1_500
        assert row["diff"]["igst"] == 300
        r2 = recon([book("A2", 10_000, rate=12)], [inv2b("A2", 10_000)])          
        assert r2["rows"][0]["claimable"]["igst"] == 1_200

    def test_in_books_only_is_not_claimable_and_counted_at_risk(self):
        r = recon([book("A1", 10_000)], [])
        row = r["rows"][0]
        assert row["status"] == "not_in_2b" and row["claimable"]["igst"] == 0 and row["potential"]["igst"] == 1_800
        assert r["totals"]["at_risk_not_in_2b"]["igst"] == 1_800

    def test_in_2b_only_is_reported_with_potential(self):
        r = recon([], [inv2b("X1", 5_000)])
        assert r["rows"][0]["status"] == "not_in_books" and r["rows"][0]["potential"]["igst"] == 900
        assert r["totals"]["unbooked_potential"]["igst"] == 900 and r["totals"]["claimable"]["igst"] == 0

    def test_itc_not_available_in_2b_is_not_claimable(self):
        r = recon([book("A1", 10_000)], [inv2b("A1", 10_000, itcavl="N", rsn="P")])
        row = r["rows"][0]
        assert row["status"] == "matched" and row["claimable"]["igst"] == 0
        assert any("not available" in n for n in row["notes"])
        assert r["totals"]["gstr2b_itc_available"]["igst"] == 0

    def test_reverse_charge_documents_are_not_ordinary_itc(self):
        r = recon([book("A1", 10_000)], [inv2b("A1", 10_000, rev="Y")])
        assert r["rows"][0]["claimable"]["igst"] == 0 and r["totals"]["gstr2b_itc_available"]["igst"] == 0

    def test_credit_notes_reduce_claimable_totals(self):
        r = recon([book("A1", 10_000), book("CN1", 1_000, return_type="credit_note", date_="20-06-2025")],
                  [inv2b("A1", 10_000)],
                  [{"ntnum": "CN1", "typ": "C", "dt": "20-06-2025", "itcavl": "Y", "txval": 1000, "igst": 180, "cgst": 0, "sgst": 0, "cess": 0}])
        assert r["totals"]["claimable"]["igst"] == 1_620 and r["totals"]["gstr2b_itc_available"]["igst"] == 1_620

    def test_invoice_and_credit_note_with_the_same_number_do_not_cross_match(self):
        r = recon([book("X1", 1_000, return_type="credit_note")], [inv2b("X1", 1_000)])
        assert {x["status"] for x in r["rows"]} == {"not_in_2b", "not_in_books"}

    def test_matching_is_one_to_one(self):
        r = recon([book("A1", 10_000), book("A1", 10_000)], [inv2b("A1", 10_000)])
        assert sorted(x["status"] for x in r["rows"]) == ["matched", "not_in_2b"]

    @pytest.mark.parametrize("books_number,basis", [("INV-0123", "similar_number"), ("INV-0128", "similar_number")])
    def test_typo_in_number_is_a_probable_match(self, books_number, basis):
        r = recon([book(books_number, 10_000)], [inv2b("INV-0124", 10_000)])
        row = r["rows"][0]
        assert (row["status"], row["match_basis"]) == ("probable", basis)
        assert row["claimable"]["igst"] == 0 and row["potential"]["igst"] == 1_800        

    def test_same_pan_different_state_gstin_is_probable(self):
        other_state = "27AAGCB7383J1Z" + "?"
        other_state = "27AAGCB7383J1ZX"
        r = reconcile_gstr2b([book("A1", 10_000)], parse_gstr2b(payload([inv2b("A1", 10_000)], ctin=other_state)), as_on=JUNE[1])
        assert (r["rows"][0]["status"], r["rows"][0]["match_basis"]) == ("probable", "gstin_differs")

    def test_different_number_same_amount_and_date_is_probable(self):
        r = recon([book("ABC-1", 10_000)], [inv2b("ZZZ-9", 10_000)])
        assert (r["rows"][0]["status"], r["rows"][0]["match_basis"]) == ("probable", "amount_date")

    def test_amount_date_match_needs_the_date_to_agree(self):
        r = recon([book("ABC-1", 10_000, date_="05-06-2025")], [inv2b("ZZZ-9", 10_000, dt="25-06-2025")])
        assert {x["status"] for x in r["rows"]} == {"not_in_2b", "not_in_books"}

    def test_unrelated_invoices_do_not_match(self):
        r = recon([book("A1", 10_000)], [inv2b("B2", 7_000, dt="20-06-2025")])
        assert {x["status"] for x in r["rows"]} == {"not_in_2b", "not_in_books"}

    def test_purchases_without_gstin_or_tax_are_not_reconciled(self):
        r = recon([book("U1", 1_000, gstin=""), book("N1", 1_000, rate=0)], [])
        assert r["rows"] == [] and len(r["not_matchable"]["no_gstin"]) == 1 and len(r["not_matchable"]["nil_tax"]) == 1
        assert any("no supplier GSTIN" in w for w in r["warnings"])

    def test_blocked_credit_is_identified_from_the_description(self):
        r = recon([book("A1", 10_000, desc="Catering for annual day")], [inv2b("A1", 10_000)])
        assert r["rows"][0]["eligibility"]["category"] == "blocked"
        assert r["totals"]["blocked_in_claimable"]["igst"] == 1_800

    def test_claim_deadline_countdown(self):
        r = recon([book("A1", 10_000, date_="10-02-2026")], [], as_on=date(2026, 11, 1))
        row = r["rows"][0]
        assert row["claim_deadline"] == "30-11-2026" and row["days_to_deadline"] == 29

    @pytest.mark.parametrize("paid,state,overdue", [
        (None, "unknown", True), (11_800, "paid", False), (0, "part_paid", True), (5_900, "part_paid", True)])
    def test_payment_ageing_for_the_180_day_rule(self, paid, state, overdue):
        extra = {} if paid is None else {"paid_amount": paid}
        r = recon([book("A1", 10_000, date_="01-01-2025", **extra)], [inv2b("A1", 10_000, dt="01-01-2025")], as_on=date(2025, 7, 31))
        pay = r["rows"][0]["payment"]
        assert (pay["state"], pay["overdue"]) == (state, overdue) and pay["day_181"] == "01-07-2025"

    def test_181st_day_after_the_reference_date_is_not_yet_overdue(self):
        r = recon([book("A1", 10_000, date_="01-01-2025")], [inv2b("A1", 10_000, dt="01-01-2025")], as_on=date(2025, 6, 30))
        assert r["rows"][0]["payment"]["overdue"] is False

    def test_recent_invoice_is_not_overdue(self):
        r = recon([book("A1", 10_000)], [inv2b("A1", 10_000)])
        assert r["rows"][0]["payment"]["overdue"] is False

    def test_claimable_never_exceeds_what_2b_offers(self):
        rng = random.Random(7)
        books, invs = [], []
        for n in range(150):
            taxable = round(rng.uniform(500, 90_000), 2)
            number = f"INV-{rng.randint(1, 60)}"
            if rng.random() < 0.7:
                invs.append(inv2b(number, round(taxable * rng.choice([1, 1, 0.9, 1.1]), 2), itcavl=rng.choice(["Y", "Y", "N"])))
            if rng.random() < 0.8:
                books.append(book(number, taxable, rate=rng.choice([5.0, 18.0])))
        r = recon(books, invs)
        for h in HEADS:
            assert r["totals"]["claimable"][h] <= r["totals"]["gstr2b_itc_available"][h] + 0.01
            assert r["totals"]["claimable"][h] >= 0
        assert sum(s["count"] for s in r["summary"].values()) == len(r["rows"])

class TestSetOff:
    @staticmethod
    def heads(i=0, c=0, s=0, cess=0):
        return {"igst": i, "cgst": c, "sgst": s, "cess": cess}

    def test_igst_credit_pays_igst_first_then_cgst_and_sgst(self):
        r = set_off(self.heads(100, 50, 50), self.heads(120, 0, 0))
        assert (r["cash_payable"]["igst"], r["cash_payable"]["cgst"], r["cash_payable"]["sgst"]) == (0, 30, 50)

    def test_cgst_credit_cannot_pay_sgst_liability(self):
        r = set_off(self.heads(0, 0, 100), self.heads(0, 500, 0))
        assert r["cash_payable"]["sgst"] == 100 and r["closing_credit"]["cgst"] == 500

    def test_cgst_and_sgst_credit_pay_igst_only_after_igst_credit_is_used(self):
        r = set_off(self.heads(100, 0, 0), self.heads(30, 50, 40))
        assert r["cash_payable"]["igst"] == 0 and r["closing_credit"] == self.heads(0, 0, 20)
        used = [(f["credit"], f["amount"]) for f in r["flows"] if f["against"] == "igst"]
        assert used[0] == ("igst", 30)                      # IGST credit first

    def test_cess_credit_only_pays_cess(self):
        r = set_off(self.heads(100, 0, 0, 10), self.heads(0, 0, 0, 25))
        assert r["cash_payable"]["igst"] == 100 and r["cash_payable"]["cess"] == 0 and r["closing_credit"]["cess"] == 15

    def test_surplus_credit_is_carried_forward(self):
        r = set_off(self.heads(10, 10, 10), self.heads(100, 100, 100))
        assert r["cash_payable"] == self.heads() and r["closing_credit"] == self.heads(90, 90, 90)

    def test_set_off_invariants_on_random_cases(self):
        rng = random.Random(3)
        for _ in range(2000):
            liab = {h: round(rng.uniform(0, 1000), 2) if rng.random() < 0.8 else 0.0 for h in HEADS}
            cred = {h: round(rng.uniform(0, 1000), 2) if rng.random() < 0.8 else 0.0 for h in HEADS}
            r = set_off(liab, cred)
            used_total = sum(f["amount"] for f in r["flows"])
            assert all(v >= -0.005 for v in r["cash_payable"].values()) and all(v >= -0.005 for v in r["closing_credit"].values())
            assert abs((sum(liab.values()) - sum(r["cash_payable"].values())) - used_total) < 0.02   
            assert abs((sum(cred.values()) - sum(r["closing_credit"].values())) - used_total) < 0.02
            assert not any(f["credit"] == "cgst" and f["against"] == "sgst" for f in r["flows"])
            assert not any(f["credit"] == "sgst" and f["against"] == "cgst" for f in r["flows"])
            assert not any(f["credit"] == "cess" and f["against"] != "cess" for f in r["flows"])
            if r["cash_payable"]["igst"] > 0.01:
                assert all(r["closing_credit"][h] < 0.01 for h in ("igst", "cgst", "sgst"))

class TestGstr3bOutward:
    def test_table_3_1_is_taken_from_gstr1(self):
        outs = [outward("S1", 200_000), outward("S2", 100_000, inter=True, pos="Karnataka", buyer=SUP1)]
        g1 = GSTR1Builder(outs).build("Jun-2025")
        r = GSTR3BBuilder(gstr1=g1, books=[], recon=None).build()
        a = r["table_3_1"]["a_taxable"]
        assert (a["taxable"], a["igst"], a["cgst"], a["sgst"]) == (g1["totals"]["total_taxable"], g1["totals"]["total_igst"],
                                                                      g1["totals"]["total_cgst"], g1["totals"]["total_sgst"])
        assert a["taxable"] == 300_000 and a["igst"] == 18_000 and a["cgst"] == 18_000

    def test_nil_and_non_gst_come_from_table_8(self):
        nil = outward("N1", 5_000)
        for k in ("cgst_amount", "sgst_amount", "igst_amount"):
            nil[k] = 0
        r = three_b([], outward_bills=[outward("S1", 10_000), nil])
        assert r["table_3_1"]["c_nil_exempt"]["taxable"] == 5_000 and r["table_3_1"]["e_non_gst"]["taxable"] == 0

    def test_table_3_2_groups_inter_state_b2c_by_place_of_supply(self):
        outs = [outward("B1", 200_000, inter=True, pos="Delhi"), outward("B2", 10_000, inter=True, pos="Delhi"),
                outward("B3", 10_000, inter=True, pos="Gujarat"), outward("R1", 5_000)]
        r = three_b([], outward_bills=outs, with_2b=False)
        rows = {x["pos_code"]: x for x in r["table_3_2"]["unregistered"]}
        assert rows["07"]["taxable"] == 210_000 and rows["07"]["igst"] == 37_800 and rows["24"]["taxable"] == 10_000
        assert "27" not in rows                                

    def test_gstr1_problems_are_surfaced(self):
        bad = outward("X", 1_000, buyer="27AAPFU0939F1Z")          
        r = three_b([], outward_bills=[outward("S1", 10_000), bad], with_2b=False)
        assert any("exceptions" in w for w in r["warnings"])

    def test_net_negative_liability_is_not_paid(self):
        cn = outward("CN", 50_000)
        cn["return_type"] = "credit_note"
        r = three_b([], outward_bills=[outward("S1", 10_000), cn], with_2b=False)
        assert any("negative" in w for w in r["warnings"])
        assert all(v >= 0 for v in r["payment"]["liability"].values())

class TestGstr3bItc:
    def test_table_4_identity_and_components(self):
        books = [book("P1", 100_000), book("P2", 20_000, desc="Catering for annual day"), book("P3", 50_000)]
        invs = [inv2b("P1", 100_000), inv2b("P2", 20_000), inv2b("X9", 10_000)]
        r = three_b(books, invs)
        t4 = r["table_4"]
        assert t4["A"]["5_all_other"]["igst"] == 23_400               
        assert t4["B"]["1_rules_38_42_43_and_17_5"]["igst"] == 3_600  
        assert t4["B"]["2_others"]["igst"] == 1_800                     
        assert t4["C_net_itc"]["igst"] == 18_000
        assert r["summary"]["itc_at_risk_not_in_2b"] == 9_000          
        reasons = {d["number"]: d["table"] for d in t4["reversal_detail"]}
        assert reasons == {"P2": "4(B)(1)", "X9": "4(B)(2)"}

    def test_net_itc_equals_the_safe_claim_from_the_reconciliation(self):
        rng = random.Random(11)
        books, invs = [], []
        for n in range(120):
            taxable = round(rng.uniform(500, 90_000), 2)
            number = f"INV-{n}"
            desc = rng.choice(["supplies", "supplies", "catering", "motor car"])
            if rng.random() < 0.75:
                invs.append(inv2b(number, round(taxable * rng.choice([1, 1, 0.9]), 2), itcavl=rng.choice(["Y", "Y", "N"])))
            if rng.random() < 0.85:
                books.append(book(f"INV-{n + rng.choice([0, 0, 0, 1])}", taxable, desc=desc))
        g1 = GSTR1Builder([outward("S1", 1_000_000)]).build("Jun-2025")
        rc = recon(books, invs)
        r = GSTR3BBuilder(gstr1=g1, books=books, recon=rc, period_start=JUNE[0], period_end=JUNE[1]).build()
        c = r["table_4"]["C_net_itc"]
        safe = rc["totals"]["claimable"]["igst"] - rc["totals"]["blocked_in_claimable"]["igst"]
        assert c["igst"] == pytest.approx(safe, abs=0.05)
        a, b = r["table_4"]["A"]["total"], r["table_4"]["B"]["total"]
        for h in HEADS:
            assert c[h] == pytest.approx(a[h] - b[h], abs=0.01)

    def test_probable_matches_are_withheld_unless_accepted(self):
        books = [book("INV-0123", 10_000)]
        invs = [inv2b("INV-0124", 10_000)]
        withheld = three_b(books, invs)
        assert withheld["table_4"]["C_net_itc"]["igst"] == 0
        assert withheld["review"]["probable_matches"] and withheld["table_4"]["B"]["2_others"]["igst"] == 1_800
        accepted = three_b(books, invs, accept_probable=True)
        assert accepted["table_4"]["C_net_itc"]["igst"] == 1_800
        assert any("Probable matches were claimed" in w for w in accepted["warnings"])

    def test_unbooked_2b_invoices_are_withheld_unless_included(self):
        assert three_b([], [inv2b("X1", 10_000)])["table_4"]["C_net_itc"]["igst"] == 0
        assert three_b([], [inv2b("X1", 10_000)], include_unbooked_2b=True)["table_4"]["C_net_itc"]["igst"] == 1_800

    def test_mismatch_excess_is_reversed(self):
        r = three_b([book("A1", 10_000, rate=12)], [inv2b("A1", 10_000)])
        assert r["table_4"]["C_net_itc"]["igst"] == 1_200 and r["table_4"]["B"]["2_others"]["igst"] == 600

    def test_ineligible_2b_itc_is_reported_in_4d2_and_not_claimed(self):
        r = three_b([book("A1", 10_000)], [inv2b("A1", 10_000, itcavl="N", rsn="P")])
        assert r["table_4"]["D"]["2_ineligible_itc"]["igst"] == 1_800 and r["table_4"]["C_net_itc"]["igst"] == 0

    def test_possibly_blocked_credit_is_listed_but_not_reversed(self):
        r = three_b([book("A1", 10_000, desc="Motor car repair")], [inv2b("A1", 10_000)])
        assert r["table_4"]["C_net_itc"]["igst"] == 1_800 and len(r["review"]["possibly_blocked"]) == 1

    def test_without_2b_itc_is_shown_as_unverified(self):
        r = three_b([book("A1", 10_000), book("A2", 5_000, desc="Gift items")], with_2b=False)
        assert r["summary"]["itc_basis"] == "books_unverified" and any("UNVERIFIED" in w for w in r["warnings"])
        assert r["table_4"]["A"]["5_all_other"]["igst"] == 2_700 and r["table_4"]["B"]["1_rules_38_42_43_and_17_5"]["igst"] == 900

    def test_reclaimed_itc_is_claimed_and_reported(self):
        r = three_b([], [], reclaim={"igst": 500})
        assert r["table_4"]["A"]["5_all_other"]["igst"] == 500 and r["table_4"]["D"]["1_reclaimed"]["igst"] == 500
        assert r["table_4"]["C_net_itc"]["igst"] == 500

    def test_deadline_watch_lists_unclaimed_invoices_near_the_cutoff(self):
        r = three_b([book("A1", 10_000, date_="10-02-2026")], [], period_end=date(2026, 11, 1), period_start=date(2026, 11, 1))
        # recon was run as_on JUNE[1]; use an explicit one for the countdown
        g1 = GSTR1Builder([outward("S1", 10_000)]).build("Nov")
        rc = reconcile_gstr2b([book("A1", 10_000, date_="10-02-2026")], parse_gstr2b(payload([])), as_on=date(2026, 11, 1))
        r = GSTR3BBuilder(gstr1=g1, books=[book("A1", 10_000, date_="10-02-2026")], recon=rc).build()
        assert r["review"]["claim_deadlines"][0]["days_left"] == 29

class TestRule37:
    @staticmethod
    def run_with(paid, invoice_date="01-01-2025", period=(date(2025, 7, 1), date(2025, 7, 31)), **kw):
        extra = {} if paid is None else {"paid_amount": paid}
        books = [book("A1", 10_000, date_=invoice_date, **extra)]
        g1 = GSTR1Builder([outward("S1", 10_000)]).build("Jul")
        rc = reconcile_gstr2b(books, parse_gstr2b(payload([inv2b("A1", 10_000, dt=invoice_date)])), as_on=period[1])
        return GSTR3BBuilder(gstr1=g1, books=books, recon=rc, period_start=period[0], period_end=period[1], **kw).build()

    def test_unpaid_invoice_reversed_in_the_month_the_181st_day_falls(self):
        r = self.run_with(0)                                       
        assert r["table_4"]["B"]["2_others"]["igst"] == 1_800 and r["table_4"]["C_net_itc"]["igst"] == 0
        assert r["review"]["rule_37"]["due_now"]

    def test_part_payment_is_reversed_proportionately(self):
        r = self.run_with(5_900)                                    
        assert r["table_4"]["B"]["2_others"]["igst"] == 900

    def test_paid_invoice_is_not_reversed(self):
        r = self.run_with(11_800)
        assert r["table_4"]["B"]["2_others"]["igst"] == 0 and r["table_4"]["C_net_itc"]["igst"] == 1_800

    def test_earlier_overdue_is_flagged_not_double_reversed(self):
        r = self.run_with(0, period=(date(2025, 9, 1), date(2025, 9, 30)))
        assert r["table_4"]["B"]["2_others"]["igst"] == 0 and r["review"]["rule_37"]["overdue_earlier"]

    def test_unknown_payment_status_is_a_question_not_a_reversal(self):
        r = self.run_with(None)
        assert r["table_4"]["B"]["2_others"]["igst"] == 0 and r["review"]["rule_37"]["payment_unknown"]

class TestReverseCharge:
    def test_explicit_rcm_bill_with_rate_intra_state(self):
        b = book("G1", 10_000, gstin="", rate=0, reverse_charge="Y", rcm_rate=5, place_of_supply="Maharashtra")
        r = three_b([b], with_2b=False, own_state="27")
        rcm = r["table_3_1"]["d_reverse_charge"]
        assert (rcm["cgst"], rcm["sgst"], rcm["igst"], rcm["taxable"]) == (250, 250, 0, 10_000)
        assert r["table_4"]["A"]["3_reverse_charge"]["cgst"] == 250
        assert r["payment"]["rcm_cash"]["cgst"] == 250 and r["payment"]["total_cash"] >= 500

    def test_inter_state_rcm_goes_to_igst(self):
        b = book("G1", 10_000, gstin="", rate=0, reverse_charge="Y", rcm_rate=18, place_of_supply="Karnataka")
        assert three_b([b], with_2b=False, own_state="27")["table_3_1"]["d_reverse_charge"]["igst"] == 1_800

    def test_rcm_without_a_rate_is_flagged_not_guessed(self):
        b = book("G1", 10_000, gstin="", rate=0, reverse_charge="Y")
        r = three_b([b], with_2b=False)
        assert r["table_3_1"]["d_reverse_charge"]["igst"] == 0 and r["review"]["rcm_unrated"]

    def test_rcm_credit_is_not_usable_in_the_same_return(self):
        b = book("G1", 10_000, gstin="", rate=0, reverse_charge="Y", rcm_rate=18, place_of_supply="Karnataka")
        r = three_b([b], with_2b=False, own_state="27", outward_bills=[outward("S1", 100_000, inter=True, pos="Delhi")])
        assert r["payment"]["credit_available"]["igst"] == 0
        assert r["payment"]["cash_payable"]["igst"] == 18_000           
        assert r["payment"]["rcm_cash"]["igst"] == 1_800

    def test_2b_reverse_charge_documents_are_counted_once(self):
        b = book("G1", 10_000, reverse_charge="Y")
        r = three_b([b], [inv2b("G1", 10_000, rev="Y")])
        assert r["table_3_1"]["d_reverse_charge"]["igst"] == 1_800
        assert r["table_4"]["A"]["5_all_other"]["igst"] == 0 and r["table_4"]["A"]["3_reverse_charge"]["igst"] == 1_800

    def test_suspected_rcm_is_listed_but_never_added_to_liability(self):
        b = book("L1", 20_000, gstin="", rate=0, desc="Advocate fees for contract review")
        r = three_b([b], with_2b=False)
        assert r["review"]["rcm_suspected"][0]["category"].startswith("Legal")
        assert r["table_3_1"]["d_reverse_charge"]["igst"] == 0 and r["table_3_1"]["d_reverse_charge"]["cgst"] == 0

    def test_registered_supplier_is_not_flagged_as_suspected_rcm(self):
        assert three_b([book("L1", 20_000, desc="Advocate fees")], [inv2b("L1", 20_000)])["review"]["rcm_suspected"] == []

class TestPaymentAndRule86B:
    def test_payment_uses_itc_then_cash(self):
        books = [book("P1", 100_000)]
        r = three_b(books, [inv2b("P1", 100_000)], outward_bills=[outward("S1", 200_000)])
        pay = r["payment"]
        assert pay["credit_available"]["igst"] == 18_000
        assert pay["cash_payable"]["cgst"] + pay["cash_payable"]["sgst"] == 36_000 - 18_000
        assert pay["closing_credit"]["igst"] == 0

    def test_opening_credit_is_used(self):
        r = three_b([], [], outward_bills=[outward("S1", 100_000)], opening_credit={"cgst": 5_000, "sgst": 5_000})
        assert r["payment"]["cash_payable"]["cgst"] == 4_000 and r["payment"]["cash_payable"]["sgst"] == 4_000

    def test_rule_86b_applies_above_50_lakh(self):
        r = three_b([book("P1", 6_000_000)], [inv2b("P1", 6_000_000)], outward_bills=[outward("S1", 6_000_000, inter=True, pos="Delhi")])
        info = r["payment"]["rule_86b"]
        assert info["applies"] and info["min_cash"] == pytest.approx(10_800)           # 1 % of 10,80,000
        assert r["payment"]["cash_payable"]["igst"] == 0 and info["extra_cash_needed"] == pytest.approx(10_800)
        assert r["payment"]["total_cash"] == pytest.approx(10_800)
        assert any("Rule 86B" in w for w in r["warnings"])

    def test_rule_86b_adds_nothing_when_set_off_already_leaves_enough_cash(self):
        r = three_b([book("P1", 5_000_000)], [inv2b("P1", 5_000_000)], outward_bills=[outward("S1", 6_000_000, inter=True, pos="Delhi")])
        assert r["payment"]["rule_86b"]["applies"] and r["payment"]["rule_86b"]["extra_cash_needed"] == 0

    def test_rule_86b_can_be_switched_off_for_exempt_filers(self):
        r = three_b([book("P1", 5_000_000)], [inv2b("P1", 5_000_000)], outward_bills=[outward("S1", 6_000_000, inter=True, pos="Delhi")],
                    rule_86b=False)
        assert not r["payment"]["rule_86b"]["applies"]

    def test_rule_86b_does_not_apply_below_the_limit(self):
        assert not three_b([], [], outward_bills=[outward("S1", 4_000_000)])["payment"]["rule_86b"]["applies"]

    def test_everything_is_json_serialisable(self):
        import json
        r = three_b([book("P1", 10_000)], [inv2b("P1", 10_000), inv2b("X", 1_000)])
        json.dumps(r, default=str)      
