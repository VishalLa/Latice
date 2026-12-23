from __future__ import annotations

import random

import pytest

from ledger.utils.gst_states import normalize_pos, pos_display
from ledger.gstr.gstr1 import GSTR1Builder, b2cl_limit_on, plausible_rates_on, to_uqc
from ledger.gstr.gstr1_json import build_gstr1_json, format_fp, validate_gstr1_json

OWN = "27AAPFU0939F1ZV"           
KARNATAKA_BUYER = "29AAGCB7383J1Z4"
BAD_STRUCTURE = "27AAPFU0939F1Z"     
BAD_CHECKSUM = "29AAGCB7383J1Z5"     

def bill(inv, taxable, rate=18.0, *, buyer_gstin=None, inter=False, pos=None, ret=None,
         when="10-06-2025", hsn="8471", unit="NOS", name="Customer", items=None, **extra):
    tax = round(taxable * rate / 100, 2)
    b = {
        "_status": "ok", "direction": "output", "vendor_gstin": OWN, "vendor_name": "My Co",
        "invoice_number": inv, "invoice_date": when, "buyer_name": name, "buyer_gstin": buyer_gstin,
        "taxable_amount": taxable, "grand_total": round(taxable + tax, 2),
        "cgst_amount": 0 if inter else tax / 2, "sgst_amount": 0 if inter else tax / 2,
        "igst_amount": tax if inter else 0,
        "cgst_rate": 0 if inter else rate / 2, "sgst_rate": 0 if inter else rate / 2,
        "igst_rate": rate if inter else 0,
        "place_of_supply": pos, "return_type": ret,
        "items": items if items is not None else
        [{"description": "Goods", "hsn_sac": hsn, "quantity": 1, "unit": unit, "amount": taxable}],
    }
    b.update(extra)
    return b

def build(bills, **kw):
    return GSTR1Builder(bills, **kw).build("Jun-2025")

def numbers(rows, key="invoice_number"):
    return sorted(r[key] for r in rows)

class TestStates:
    @pytest.mark.parametrize("text,code", [
        ("27", "27"), ("27-Maharashtra", "27"), ("Maharashtra", "27"), ("maharashtra (27)", "27"),
        ("MH", "27"), ("Orissa", "21"), ("NCT of Delhi", "07"), ("Jammu and Kashmir", "01"),
        ("Pondicherry", "34"), ("29 - Karnataka", "29"), ("Ladakh", "38"),
        ("25", "26"),     
        ("28", "37"),    
    ])
    def test_place_of_supply_normalisation(self, text, code):
        assert normalize_pos(text) == code

    @pytest.mark.parametrize("text", [None, "", "Atlantis", "99999", "00"])
    def test_unrecognised_place_of_supply(self, text):
        assert normalize_pos(text) is None

    def test_portal_display_format(self):
        assert pos_display("27") == "27-Maharashtra"
        assert pos_display(None) == "Unknown"

class TestRules:
    def test_b2cl_limit_changed_on_1_aug_2024(self):
        from datetime import date
        assert b2cl_limit_on(date(2024, 7, 31)) == 250_000
        assert b2cl_limit_on(date(2024, 8, 1)) == 100_000
        assert b2cl_limit_on(None) == 100_000

    def test_gst_slabs_changed_on_22_sep_2025(self):
        from datetime import date
        assert 12.0 in plausible_rates_on(date(2025, 9, 21))
        assert 12.0 not in plausible_rates_on(date(2025, 9, 22))
        assert 40.0 in plausible_rates_on(date(2025, 9, 22))
        assert 40.0 not in plausible_rates_on(date(2025, 9, 21))

class TestClassification:
    def test_original_probe_scenario_no_sale_is_lost(self):
        g = build([
            bill("B2B-1", 100_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="Karnataka"),
            bill("CN-1", 10_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="Karnataka", ret="credit_note"),
            bill("RET-1", 5_000),
            bill("BIG-1", 127_118.64, inter=True, pos="Delhi"),
            bill("SML-1", 50_847.46, inter=True, pos="Gujarat"),
            bill("BAD-1", 20_000, buyer_gstin=BAD_STRUCTURE),
        ])
        r = g["reconciliation"]
        assert r["balanced"]
        assert r["source_taxable"] == pytest.approx(292_966.10)
        assert r["reported_taxable"] + r["exception_taxable"] == pytest.approx(292_966.10)
        assert g["totals"]["total_taxable"] == pytest.approx(272_966.10)
        assert numbers(g["b2b"]) == ["B2B-1"]
        assert numbers(g["b2c_large"]) == ["BIG-1"]
        assert numbers(g["cdn_registered"], "note_number") == ["CN-1"]
        assert numbers(g["exceptions"]) == ["BAD-1"]
        assert g["b2c_small"], "retail / small B2C sales must be reported in Table 7"

    def test_credit_note_reduces_totals_instead_of_adding(self):
        g = build([bill("INV-1", 100_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29"),
                   bill("CN-1", 10_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29", ret="credit_note")])
        assert g["totals"]["b2b_taxable"] == 100_000       
        assert g["totals"]["cdnr_taxable"] == -10_000
        assert g["totals"]["total_taxable"] == 90_000
        assert g["totals"]["total_igst"] == pytest.approx(16_200)

    def test_debit_note_increases_totals(self):
        g = build([bill("INV-1", 100_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29"),
                   bill("DN-1", 5_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29", ret="debit_note")])
        assert g["totals"]["total_taxable"] == 105_000
        assert g["cdn_registered"][0]["note_type"] == "D"

    def test_b2c_large_limit_is_one_lakh_for_current_invoices(self):
        over = build([bill("I-1", 100_000, inter=True, pos="Delhi")])       
        assert numbers(over["b2c_large"]) == ["I-1"]
        under = build([bill("I-2", 80_000, inter=True, pos="Delhi")])    
        assert under["b2c_large"] == [] and under["b2c_small"]

    def test_b2c_large_limit_is_exactly_greater_than_one_lakh(self):
        g = build([bill("I-1", 84_745.76, inter=True, pos="Delhi")])      
        assert g["b2c_large"] == []

    def test_old_invoices_keep_the_old_limit(self):
        g = build([bill("I-1", 150_000, inter=True, pos="Delhi", when="15-07-2024")])   
        assert g["b2c_large"] == [] and g["b2c_small"]

    def test_intra_state_sale_above_one_lakh_is_not_b2c_large(self):
        g = build([bill("I-1", 200_000)])
        assert g["b2c_large"] == []
        assert g["b2c_small"][0]["supply_type"] == "INTRA"

    def test_b2c_large_is_invoice_wise(self):
        g = build([bill("I-1", 100_000, inter=True, pos="Delhi"), bill("I-2", 120_000, inter=True, pos="Delhi")])
        assert numbers(g["b2c_large"]) == ["I-1", "I-2"]      
        assert all(r["invoice_date"] == "10-06-2025" and r["pos_code"] == "07" for r in g["b2c_large"])

    def test_retail_sales_group_by_supply_type_state_and_rate(self):
        g = build([bill("R-1", 1_000), bill("R-2", 2_000), bill("R-3", 500, rate=5.0)])
        rows = {(r["supply_type"], r["pos_code"], r["gst_rate"]): r for r in g["b2c_small"]}
        assert rows[("INTRA", "27", 18.0)]["taxable_value"] == 3_000
        assert rows[("INTRA", "27", 18.0)]["invoice_count"] == 2
        assert rows[("INTRA", "27", 5.0)]["cgst"] == pytest.approx(12.5)

    def test_b2c_credit_note_is_netted_in_table_7(self):
        g = build([bill("R-1", 10_000), bill("R-CN", 2_000, ret="credit_note")])
        assert g["b2c_small"][0]["taxable_value"] == 8_000
        assert g["cdn_unregistered"] == []

    def test_large_inter_state_b2c_credit_note_goes_to_cdnur(self):
        g = build([bill("I-1", 150_000, inter=True, pos="Delhi"),
                   bill("CN-1", 120_000, inter=True, pos="Delhi", ret="credit_note")])
        assert numbers(g["cdn_unregistered"], "note_number") == ["CN-1"]
        assert g["cdn_unregistered"][0]["doc_type"] == "B2CL"
        assert g["totals"]["total_taxable"] == 30_000
        assert any("without a linked original invoice" in w for w in g["warnings"])

    def test_nil_rated_split_into_four_portal_categories(self):
        g = build([
            bill("N-1", 8_000, rate=0, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29"),
            bill("N-2", 3_000, rate=0),                                                     
            bill("N-3", 1_000, rate=0, inter=True, pos="Delhi", nil_category="exempt"),      
        ])
        by = g["nil_rated"]["by_supply"]
        assert by["INTRB2B"]["nil_amt"] == 8_000
        assert by["INTRAB2C"]["nil_amt"] == 3_000
        assert by["INTRB2C"]["expt_amt"] == 1_000
        assert g["nil_rated"]["total_nil"] == 11_000 and g["nil_rated"]["total_exempt"] == 1_000
        assert g["totals"]["total_taxable"] == 0         

    def test_nil_credit_note_reduces_nil_supplies(self):
        g = build([bill("N-1", 5_000, rate=0), bill("N-CN", 1_000, rate=0, ret="credit_note")])
        assert g["nil_rated"]["total_nil"] == 4_000

    def test_legacy_top_level_keys_are_preserved(self):
        g = build([bill("I-1", 1_000)])
        for key in ("b2b", "b2c_large", "nil_rated", "hsn_summary", "totals", "warnings", "period_label"):
            assert key in g
        for key in ("b2b_invoice_count", "b2b_taxable", "b2b_cgst", "b2b_sgst", "b2b_igst", "b2b_cess",
                    "b2c_large_taxable", "b2c_large_igst", "total_taxable", "total_tax"):
            assert key in g["totals"]

class TestExceptions:
    def test_structurally_invalid_buyer_gstin_is_flagged_not_dropped(self):
        g = build([bill("BAD-1", 20_000, buyer_gstin=BAD_STRUCTURE)])
        assert numbers(g["exceptions"]) == ["BAD-1"]
        assert g["reconciliation"]["balanced"]
        assert g["reconciliation"]["exception_taxable"] == 20_000
        assert any("exceptions" in w for w in g["warnings"])

    def test_checksum_failure_keeps_the_invoice_in_b2b_with_a_warning(self):
        g = build([bill("I-1", 10_000, buyer_gstin=BAD_CHECKSUM, inter=True, pos="29")])
        assert numbers(g["b2b"]) == ["I-1"] and g["exceptions"] == []
        assert any("fails its checksum" in w for w in g["warnings"])

    def test_exact_duplicate_is_counted_once(self):
        g = build([bill("I-1", 10_000), bill("I-1", 10_000)])
        assert g["totals"]["total_taxable"] == 10_000
        assert len(g["exceptions"]) == 1 and "duplicate" in g["exceptions"][0]["reason"].lower()
        assert g["reconciliation"]["balanced"]
        assert g["reconciliation"]["duplicate_taxable"] == 10_000 and g["reconciliation"]["exception_taxable"] == 0

    def test_same_number_with_different_amount_is_not_a_duplicate(self):
        g = build([bill("I-1", 10_000), bill("I-1", 12_000)])
        assert g["totals"]["total_taxable"] == 22_000 and g["exceptions"] == []

    def test_inter_state_b2c_without_place_of_supply_is_an_exception(self):
        g = build([bill("I-1", 10_000, inter=True, pos=None)])
        assert numbers(g["exceptions"]) == ["I-1"]
        assert "Place of supply" in g["exceptions"][0]["reason"]

    def test_zero_value_document_is_an_exception(self):
        g = build([bill("I-1", 0, rate=0, grand_total=0)])
        assert len(g["exceptions"]) == 1

    def test_reconciliation_balances_on_random_data(self):
        rng = random.Random(42)
        buyers = [None, KARNATAKA_BUYER, BAD_STRUCTURE, BAD_CHECKSUM]
        bills = []
        for n in range(300):
            kind = rng.choice([None, None, None, "credit_note", "debit_note"])
            inter = rng.random() < 0.5
            nil = rng.random() < 0.1
            b = bill(f"X-{rng.randint(1, 120)}", round(rng.uniform(100, 400_000), 2), rate=0 if nil else rng.choice([5.0, 18.0]),
                     buyer_gstin=rng.choice(buyers), inter=inter, pos=rng.choice([None, "Delhi", "29", "Gujarat"]),
                     ret=kind)
            bills.append(b)
        g = build(bills)
        r = g["reconciliation"]
        assert r["balanced"], r
        assert r["documents_reported"] + r["documents_in_exceptions"] == r["documents_considered"] == 300

class TestWarnings:
    def test_tax_not_matching_rate_is_flagged(self):
        g = build([bill("I-1", 10_000, cgst_amount=900, sgst_amount=900, igst_amount=0, grand_total=11_800),
                   bill("I-2", 10_000, cgst_amount=500, sgst_amount=500, igst_amount=0, grand_total=11_000)])
        flagged = [w for w in g["warnings"] if "does not match" in w]
        assert len(flagged) == 1 and "I-2" in flagged[0]

    def test_implausible_rate_after_gst_reform_is_flagged(self):
        after = build([bill("I-1", 10_000, rate=12.0, when="10-10-2025")])
        assert any("not a standard slab" in w for w in after["warnings"])
        before = build([bill("I-2", 10_000, rate=12.0, when="10-06-2025")])
        assert not any("not a standard slab" in w for w in before["warnings"])

    def test_tax_type_conflicting_with_place_of_supply_is_flagged(self):
        g = build([bill("I-1", 10_000, inter=True, pos="Maharashtra")])   
        assert any("IGST charged" in w for w in g["warnings"])
        g2 = build([bill("I-2", 10_000, pos="Gujarat")])                 
        assert any("CGST+SGST charged" in w for w in g2["warnings"])

    def test_unknown_supplier_is_reported(self):
        b = bill("I-1", 1_000)
        b["vendor_gstin"] = None
        assert any("Supplier GSTIN is not known" in w for w in build([b])["warnings"])

    def test_explicit_supplier_gstin_overrides_inference(self):
        b = bill("I-1", 1_000, pos="Gujarat")
        g = build([b], supplier_gstin="24AAACH7409R1ZZ")        
        assert not any("CGST+SGST charged" in w for w in g["warnings"])
        assert g["supplier_state"] == "24"

class TestHSN:
    def test_multi_rate_hsn_uses_item_level_tax_rates_and_amounts(self):
        items = [
            {
                "description": "First item",
                "hsn_sac": "8471",
                "quantity": 1,
                "unit": "NOS",
                "taxable_amount": 100,
                "amount": 100,
                "cgst_rate": 2.5,
                "sgst_rate": 2.5,
                "cgst_amount": 2.5,
                "sgst_amount": 2.5,
                "total": 105,
            },
            {
                "description": "Second item",
                "hsn_sac": "8517",
                "quantity": 1,
                "unit": "NOS",
                "taxable_amount": 100,
                "amount": 100,
                "cgst_rate": 9,
                "sgst_rate": 9,
                "cgst_amount": 9,
                "sgst_amount": 9,
                "total": 118,
            },
        ]
        invoice = bill(
            "MULTI-1",
            200,
            rate=11.5,
            buyer_gstin=KARNATAKA_BUYER,
            items=items,
        )

        rows = {
            row["hsn_sac"]: row
            for row in build([invoice])["hsn_summary"]
        }

        assert rows["8471"]["gst_rate"] == 5.0
        assert rows["8471"]["cgst"] == 2.5
        assert rows["8471"]["sgst"] == 2.5
        assert rows["8517"]["gst_rate"] == 18.0
        assert rows["8517"]["cgst"] == 9.0
        assert rows["8517"]["sgst"] == 9.0

    def test_hsn_totals_tie_back_to_the_invoices(self):
        items = [{"description": "A", "hsn_sac": "8471", "quantity": 2, "unit": "pcs", "amount": 30_000},
                 {"description": "B", "hsn_sac": "9983", "quantity": 1, "unit": "", "amount": 70_000}]
        g = build([bill("I-1", 100_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29", items=items)])
        assert sum(r["taxable_value"] for r in g["hsn_summary"]) == 100_000
        assert sum(r["igst"] for r in g["hsn_summary"]) == pytest.approx(18_000)
        assert sum(r["total_value"] for r in g["hsn_summary"]) == pytest.approx(118_000)
        by = {r["hsn_sac"]: r for r in g["hsn_summary"]}
        assert by["8471"]["uqc"] == "PCS" and by["8471"]["total_quantity"] == 2
        assert by["9983"]["uqc"] == "NA" and by["9983"]["total_quantity"] == 0     # services

    def test_item_amounts_that_include_gst_still_reconcile(self):
        items = [{"description": "A", "hsn_sac": "8471", "quantity": 1, "unit": "NOS", "amount": 59_000},
                 {"description": "B", "hsn_sac": "8517", "quantity": 1, "unit": "NOS", "amount": 59_000}]
        g = build([bill("I-1", 100_000, items=items)])
        assert sum(r["taxable_value"] for r in g["hsn_summary"]) == pytest.approx(100_000)

    def test_hsn_is_split_into_b2b_and_b2c(self):
        g = build([bill("I-1", 10_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29"), bill("R-1", 4_000)])
        assert sum(r["taxable_value"] for r in g["hsn_b2b"]) == 10_000
        assert sum(r["taxable_value"] for r in g["hsn_b2c"]) == 4_000
        assert sum(r["taxable_value"] for r in g["hsn_summary"]) == 14_000

    def test_credit_note_reduces_hsn_quantities_and_values(self):
        g = build([bill("I-1", 10_000), bill("CN-1", 4_000, ret="credit_note")])
        row = g["hsn_summary"][0]
        assert row["taxable_value"] == 6_000 and row["total_quantity"] == 0

    def test_nil_supplies_appear_in_the_hsn_summary(self):
        g = build([bill("N-1", 5_000, rate=0, hsn="0713")])
        assert g["hsn_summary"][0]["hsn_sac"] == "0713" and g["hsn_summary"][0]["taxable_value"] == 5_000

    def test_hsn_digit_requirement_depends_on_turnover(self):
        short = [bill("I-1", 1_000, hsn="8471")]
        assert not any("fewer than" in w for w in build(short)["warnings"])
        assert any("fewer than 6 digits" in w for w in build(short, turnover_over_5cr=True)["warnings"])
        assert any("fewer than 4 digits" in w for w in build([bill("I-2", 1_000, hsn="84")])["warnings"])

    def test_missing_hsn_is_reported(self):
        g = build([bill("I-1", 1_000, hsn="")])
        assert g["hsn_summary"][0]["hsn_sac"] == "UNKNOWN"
        assert any("no HSN/SAC" in w for w in g["warnings"])

    @pytest.mark.parametrize("unit,hsn,expected", [
        ("pcs", "8471", "PCS"), ("Kgs.", "1001", "KGS"), ("litre", "2201", "LTR"), ("", "8471", "NOS"),
        ("furlong", "8471", "OTH"), ("nos", "998314", "NA"), ("MTR", "5208", "MTR"),
    ])
    def test_unit_to_uqc(self, unit, hsn, expected):
        assert to_uqc(unit, hsn) == expected

class TestDocumentsIssued:
    def test_series_ranges_and_gaps(self):
        g = build([bill(f"INV/25-26/{n:04d}", 1_000) for n in (1, 2, 3, 5, 6)] + [bill("CN/0001", 100, ret="credit_note")])
        rows = {(r["doc_type"], r["series"]): r for r in g["documents_issued"]}
        inv = rows[("Invoices for outward supply", "INV/25-26/")]
        assert (inv["from"], inv["to"], inv["total_number"], inv["documents_found"]) == ("INV/25-26/0001", "INV/25-26/0006", 6, 5)
        assert inv["missing_numbers"] == [4]
        assert rows[("Credit Note", "CN/")]["documents_found"] == 1
        assert any("1 number(s) with no document" in w for w in g["warnings"])

class TestComputeTotals:
    def test_signed_notes_and_missing_tables(self):
        t = GSTR1Builder.compute_totals({
            "b2b": [{"taxable_value": 100, "cgst": 9, "sgst": 9, "igst": 0, "cess": 0}],
            "cdn_registered": [{"note_type": "C", "taxable_value": 10, "cgst": 0.9, "sgst": 0.9, "igst": 0, "cess": 0},
                               {"note_type": "D", "taxable_value": 4, "cgst": 0.36, "sgst": 0.36, "igst": 0, "cess": 0}],
        })
        assert t["total_taxable"] == 94 and t["total_cgst"] == pytest.approx(8.46)
        assert t["b2c_small_taxable"] == 0 and t["nil_total"] == 0

    def test_empty_input(self):
        assert GSTR1Builder.compute_totals({})["total_tax"] == 0

class TestJsonExport:
    @staticmethod
    def sample():
        return build([
            bill("I-1", 100_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="Karnataka"),
            bill("I-2", 50_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29"),
            bill("CN-1", 10_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29", ret="credit_note"),
            bill("R-1", 5_000), bill("R-2", 3_000, rate=5.0),
            bill("BIG-1", 150_000, inter=True, pos="Delhi"),
            bill("N-1", 7_000, rate=0, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29", hsn="0713"),
            bill("BAD-1", 9_000, buyer_gstin=BAD_STRUCTURE),
        ])

    def test_structure_and_field_names(self):
        payload, notes = build_gstr1_json(self.sample(), OWN, "Jun-2025")
        assert payload["gstin"] == OWN and payload["fp"] == "062025"
        assert set(payload) == {"gstin", "fp", "b2b", "b2cl", "b2cs", "nil", "cdnr", "hsn"}
        inv = payload["b2b"][0]["inv"][0]
        assert payload["b2b"][0]["ctin"] == KARNATAKA_BUYER
        assert set(inv) == {"inum", "idt", "val", "pos", "rchrg", "inv_typ", "itms"}
        assert inv["pos"] == "29" and inv["idt"] == "10-06-2025" and inv["rchrg"] == "N"
        assert inv["itms"][0]["itm_det"] == {"rt": 18, "txval": 100_000, "iamt": 18_000, "camt": 0, "samt": 0, "csamt": 0}
        assert payload["b2cl"][0]["pos"] == "07" and "camt" not in payload["b2cl"][0]["inv"][0]["itms"][0]["itm_det"]
        assert {r["sply_ty"] for r in payload["b2cs"]} == {"INTRA"} and all(r["typ"] == "OE" for r in payload["b2cs"])
        assert payload["nil"]["inv"] == [{"sply_ty": "INTRB2B", "expt_amt": 0, "nil_amt": 7_000, "ngsup_amt": 0}]
        assert payload["cdnr"][0]["nt"][0]["ntty"] == "C"
        assert set(payload["hsn"]) == {"hsn_b2b", "hsn_b2c"}
        assert validate_gstr1_json(payload) == []

    def test_json_taxable_value_matches_the_builder_totals(self):
        g = self.sample()
        payload, _ = build_gstr1_json(g, OWN, "062025")
        b2b = sum(i["itms"][0]["itm_det"]["txval"] for blk in payload["b2b"] for i in blk["inv"])
        b2cl = sum(i["itms"][0]["itm_det"]["txval"] for blk in payload["b2cl"] for i in blk["inv"])
        b2cs = sum(r["txval"] for r in payload["b2cs"])
        cdn = sum(n["itms"][0]["itm_det"]["txval"] * (-1 if n["ntty"] == "C" else 1) for blk in payload["cdnr"] for n in blk["nt"])
        assert b2b + b2cl + b2cs + cdn == pytest.approx(g["totals"]["total_taxable"])

    def test_exceptions_and_unfileable_rows_are_reported_in_notes(self):
        g = self.sample()
        g["b2b"][0]["invoice_number"] = ""
        g["hsn_summary"], g["hsn_b2c"] = g["hsn_summary"], g["hsn_b2c"] + [
            {"hsn_sac": "UNKNOWN", "description": "", "uqc": "NOS", "gst_rate": 18.0, "total_quantity": 1,
             "total_value": 1, "taxable_value": 1, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0}]
        payload, notes = build_gstr1_json(g, OWN, "062025")
        text = " ".join(notes)
        assert "1 document(s) in 'exceptions'" in text
        assert "no document number" in text and "unknown HSN/SAC" in text
        assert "Table 13" in text and "Prepared draft" in text

    def test_invalid_inputs(self):
        with pytest.raises(ValueError):
            build_gstr1_json(self.sample(), "NOTAGSTIN", "062025")
        with pytest.raises(ValueError):
            build_gstr1_json(self.sample(), OWN, "not a period")

    @pytest.mark.parametrize("raw,expected", [("062025", "062025"), ("Jun-2025", "062025"), ("06-2025", "062025"),
                                              ("June 2025", "062025"), ("12/2024", "122024")])
    def test_filing_period_formats(self, raw, expected):
        assert format_fp(raw) == expected

    def test_self_check_catches_bad_values(self):
        payload, _ = build_gstr1_json(self.sample(), OWN, "062025")
        payload["b2b"][0]["inv"][0]["pos"] = "Karnataka"
        payload["b2b"][0]["inv"][0]["idt"] = "2025-06-10"
        problems = validate_gstr1_json(payload)
        assert any("2-digit" in p for p in problems) and any("DD-MM-YYYY" in p for p in problems)

class TestPersistenceChain:
    @pytest.fixture()
    def stack(self, tmp_path, monkeypatch):
        pytest.importorskip("sqlalchemy")
        pytest.importorskip("openpyxl")
        for name, value in {"REDIS_URL": "redis://localhost:6379/0", "JWT_SECRET_KEY": "x" * 40,
                            "DATABASE_URL": "postgresql://u:p@localhost:5432/db",
                            "STORAGE_DIR": str(tmp_path / "storage"), "DEBUG": "true"}.items():
            monkeypatch.setenv(name, value)
        try:
            from database import DatabaseManager
            from Backend.database.tables.user import User
            from service.generate_reports import GenerateReports
            from service.ledger_service.store_ledger_data import PushLedgerData
        except ImportError as exc:                       # optional service dependencies not installed
            pytest.skip(f"service layer not importable here: {exc}")

        db = DatabaseManager(f"sqlite:///{tmp_path / 'g1.db'}")
        db.init_db()
        db.run(lambda s: s.add(User(id="u1", password_hash="x", first_name="T", phone_no="1")))
        yield db, PushLedgerData(db), GenerateReports(db)
        db.dispose()

    def test_round_trip_preserves_totals_and_exports_every_table(self, stack):
        import openpyxl
        db, push, reports = stack
        g = TestJsonExport.sample()
        assert push.replace_gstr1_period("u1", "Jun-2025", g)

        rebuilt = db.run(lambda s: reports._rebuild_gstr1_dict(s, "Jun-2025", "u1"))
        assert rebuilt["totals"] == g["totals"]                   
        assert rebuilt["reconciliation"]["balanced"]
        assert len(rebuilt["warnings"]) == len(g["warnings"])
        assert len(rebuilt["exceptions"]) == len(g["exceptions"]) == 1

        path, ok = reports.export_gstr1_report("Jun-2025", owner_id="u1")
        assert ok
        wb = openpyxl.load_workbook(path)
        assert wb.sheetnames == ["Cover", "B2B (Table 4)", "B2C Large (Table 5)", "B2C Small (Table 7)",
                                 "Nil & Exempt (Table 8)", "CDN (Table 9B)", "HSN Summary (Table 12)",
                                 "Docs Issued (Table 13)", "Exceptions"]
        cover = {str(row[0]).strip(): row[1] for row in wb["Cover"].iter_rows(values_only=True) if isinstance(row[0], str)}
        assert cover["B2B Taxable Value (₹)"] == 150_000
        assert cover["TOTAL TAXABLE VALUE, NET (₹)"] == g["totals"]["total_taxable"]
        assert cover["Reconciliation to invoices"] == "BALANCED"
        cdn_values = [r[10] for r in wb["CDN (Table 9B)"].iter_rows(min_row=1, values_only=True) if r[4] == "Credit"]
        assert cdn_values == [-10_000]                              

    def test_regenerating_a_period_replaces_the_old_rows(self, stack):
        db, push, reports = stack
        push.replace_gstr1_period("u1", "Jun-2025", TestJsonExport.sample())
        small = build([bill("I-1", 1_000, buyer_gstin=KARNATAKA_BUYER, inter=True, pos="29")])
        push.replace_gstr1_period("u1", "Jun-2025", small)
        rebuilt = db.run(lambda s: reports._rebuild_gstr1_dict(s, "Jun-2025", "u1"))
        assert rebuilt["totals"]["total_taxable"] == 1_000 and rebuilt["exceptions"] == []
