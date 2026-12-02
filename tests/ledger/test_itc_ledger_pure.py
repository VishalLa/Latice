from __future__ import annotations

import random
from datetime import date

import pytest

from ledger.gstr.gstr2b import GSTR2BReconciler
from ledger.gstr.itc_ledger import (
    claimed_map, disallowed_map, events_from_decisions, net_state, reclaim_candidates, rule37_scan, signed_totals,
)
from ledger.payments import name_tokens, suggest_payments

SUP = "29AAGCB7383J1Z4"
itc_key = GSTR2BReconciler().itc_key

def ev(event, number="A1", igst=0.0, *, period="Jun-2025", kind="invoice", gstin=SUP, reason="", bill_id="b1",
       invoice_date=date(2025, 1, 1), value=11_800.0, cgst=0.0, sgst=0.0):
    return {"event": event, "key": itc_key(gstin, number, kind), "kind": kind, "gstin": gstin, "vendor": "Supplier",
            "number": number, "invoice_date": invoice_date, "invoice_value": value, "igst": igst, "cgst": cgst,
            "sgst": sgst, "cess": 0.0, "period_label": period, "reason": reason, "bill_id": bill_id}

class TestKey:
    def test_the_same_invoice_written_differently_has_one_key(self):
        assert itc_key(SUP, "INV/25-26/0012", "invoice") == itc_key(SUP.lower(), "inv-25-26-12", "invoice")

    def test_kind_and_supplier_separate_documents(self):
        assert itc_key(SUP, "1001", "invoice") != itc_key(SUP, "1001", "credit")
        assert itc_key(SUP, "1001", "invoice") != itc_key("27AAPFU0939F1ZV", "1001", "invoice")

    def test_unregistered_suppliers_are_told_apart_by_name(self):
        a = itc_key("", "7", "invoice", "Ravi Transport")
        b = itc_key("", "7", "invoice", "Other Transport")
        assert a != b and a == itc_key("", "7", "invoice", "RAVI  transport")

class TestNetState:
    def test_claim_makes_an_invoice_claimed(self):
        st = next(iter(net_state([ev("claim", igst=1_800)]).values()))
        assert st["state"] == "claimed" and st["net"]["igst"] == 1_800 and st["claim_period"] == "Jun-2025"

    def test_full_reversal_makes_it_reversed(self):
        st = next(iter(net_state([ev("claim", igst=1_800), ev("reversal", igst=1_800, period="Jul-2025", reason="Rule 37: x")]).values()))
        assert st["state"] == "reversed" and st["net"]["igst"] == 0 and st["rule37_reversed"]

    def test_partial_reversal_leaves_the_rest_claimed(self):
        st = next(iter(net_state([ev("claim", igst=1_800), ev("reversal", igst=600, period="Jul-2025")]).values()))
        assert st["state"] == "claimed" and st["net"]["igst"] == 1_200

    def test_reclaim_after_reversal_is_claimed_again(self):
        events = [ev("claim", igst=1_800), ev("reversal", igst=1_800, period="Jul-2025", reason="Rule 37"),
                  ev("reclaim", igst=1_800, period="Sep-2025")]
        assert next(iter(net_state(events).values()))["state"] == "claimed"

    def test_disallow_only_is_disallowed_with_a_reason(self):
        st = next(iter(net_state([ev("disallow", reason="Blocked credit — 17(5)(b)(i)")]).values()))
        assert st["state"] == "disallowed" and st["disallow_reason"].startswith("Blocked")

    def test_unknown_event_type_is_an_error(self):
        with pytest.raises(ValueError):
            net_state([ev("refund")])

    def test_each_invoice_is_independent(self):
        s = net_state([ev("claim", "A1", 100), ev("claim", "B2", 200), ev("disallow", "C3")])
        assert {v["number"]: v["state"] for v in s.values()} == {"A1": "claimed", "B2": "claimed", "C3": "disallowed"}

    def test_maps_can_leave_out_the_period_being_recomputed(self):
        events = [ev("claim", "A1", 100, period="Jun-2025"), ev("claim", "B2", 200, period="Jul-2025"), ev("disallow", "C3", period="Jul-2025")]
        assert set(claimed_map(events, exclude_period="Jul-2025").values()) == {"Jun-2025"}
        assert len(claimed_map(events)) == 2 and len(disallowed_map(events)) == 1
        assert disallowed_map(events, exclude_period="Jul-2025") == {}

    def test_credit_notes_reduce_the_net_itc_held(self):
        events = [ev("claim", "A1", 1_800), ev("claim", "CN1", 180, kind="credit", bill_id="b2")]
        assert signed_totals(events)["igst"] == 1_620

    def test_reversal_never_exceeds_what_was_claimed_in_random_histories(self):
        rng = random.Random(5)
        for _ in range(300):
            events = [ev("claim", "X", 1_000)]
            for _ in range(rng.randint(0, 4)):
                events.append(ev(rng.choice(["reversal", "reclaim"]), "X", rng.choice([100, 250, 500]), period=f"P{rng.randint(1, 9)}"))
            st = next(iter(net_state(events).values()))
            assert st["state"] in ("claimed", "reversed", "none", "disallowed")
            if st["state"] == "claimed":
                assert st["net"]["igst"] > 0

class TestEventsFromDecisions:
    @staticmethod
    def dec(action, amounts=None, **kw):
        base = {"action": action, "key": itc_key(SUP, "A1", "invoice"), "kind": "invoice", "gstin": SUP, "vendor": "S",
                "number": "A1", "invoice_date": "2025-06-05", "invoice_value": 11_800.0,
                "amounts": amounts if amounts is not None else {"igst": 1_800}, "reason": "", "bill_id": "b1", "source": "2b"}
        base.update(kw)
        return base

    def test_actions_map_to_event_types_for_the_period(self):
        out = events_from_decisions([self.dec("claim"), self.dec("disallow", {}), self.dec("reverse"), self.dec("reclaim")], "Jun-2025")
        assert [e["event"] for e in out] == ["claim", "disallow", "reversal", "reclaim"]
        assert all(e["period_label"] == "Jun-2025" for e in out)

    def test_withheld_and_empty_decisions_leave_the_invoice_open(self):
        assert events_from_decisions([self.dec("withhold"), self.dec("claim", {"igst": 0})], "Jun-2025") == []

    def test_a_disallow_needs_no_amount(self):
        assert len(events_from_decisions([self.dec("disallow", {})], "Jun-2025")) == 1

    def test_unknown_action_is_an_error(self):
        with pytest.raises(ValueError):
            events_from_decisions([self.dec("hold")], "Jun-2025")

JULY = (date(2025, 7, 1), date(2025, 7, 31))    

def claimed_states(*events):
    return {k: v for k, v in net_state(list(events)).items() if v["state"] in ("claimed", "reversed")}

class TestRule37Scan:
    def run(self, states, payments, period=JULY):
        return rule37_scan(states, payments, *period)

    def test_unpaid_invoice_is_due_when_the_181st_day_falls_in_the_period(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {"b1": {"paid": 0.0, "last_paid": None}})
        assert [d["number"] for d in res["due"]] == ["A1"]
        due = res["due"][0]
        assert due["amounts"]["igst"] == 1_800 and due["unpaid_fraction"] == 1.0 and due["late"] is False

    def test_part_payment_is_reversed_proportionately(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {"b1": {"paid": 4_720.0, "last_paid": date(2025, 3, 1)}})
        assert res["due"][0]["amounts"]["igst"] == pytest.approx(1_080)             # 60 % unpaid

    def test_paid_in_full_is_clear(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {"b1": {"paid": 11_800.0, "last_paid": date(2025, 2, 1)}})
        assert res == {"due": [], "payment_unknown": []}

    def test_missing_payment_record_is_a_question_not_a_reversal(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {})
        assert res["due"] == [] and [d["number"] for d in res["payment_unknown"]] == ["A1"]

    def test_invoice_whose_181st_day_was_earlier_is_a_late_reversal(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {"b1": {"paid": 0.0, "last_paid": None}},
                       period=(date(2025, 9, 1), date(2025, 9, 30)))
        assert res["due"][0]["late"] is True and "interest" in res["due"][0]["note"]

    def test_not_yet_181_days_is_ignored(self):
        res = self.run(claimed_states(ev("claim", igst=1_800)), {"b1": {"paid": 0.0, "last_paid": None}},
                       period=(date(2025, 6, 1), date(2025, 6, 30)))
        assert res == {"due": [], "payment_unknown": []}

    def test_already_reversed_credit_notes_and_reverse_charge_are_skipped(self):
        reversed_ = claimed_states(ev("claim", igst=1_800), ev("reversal", igst=1_800, reason="Rule 37: unpaid", period="Jul-2025"))
        credit = claimed_states(ev("claim", "CN1", 180, kind="credit", bill_id="b2"))
        rcm = claimed_states(ev("claim", "R1", 900, reason="Reverse charge — ITC after cash payment", bill_id="b3"))
        zero_pay = {"b1": {"paid": 0.0, "last_paid": None}, "b2": {"paid": 0.0, "last_paid": None}, "b3": {"paid": 0.0, "last_paid": None}}
        for states in (reversed_, credit, rcm):
            assert self.run(states, zero_pay) == {"due": [], "payment_unknown": []}

    def test_invoices_without_a_date_or_value_cannot_be_aged(self):
        assert self.run(claimed_states(ev("claim", igst=1_800, invoice_date=None)), {"b1": {"paid": 0.0}}) == {"due": [], "payment_unknown": []}
        assert self.run(claimed_states(ev("claim", igst=1_800, value=0.0)), {"b1": {"paid": 0.0}}) == {"due": [], "payment_unknown": []}

class TestReclaim:
    def test_reversed_then_paid_in_full_is_reclaimable(self):
        states = claimed_states(ev("claim", igst=1_800), ev("reversal", igst=1_800, reason="Rule 37: unpaid", period="Jul-2025"))
        out = reclaim_candidates(states, {"b1": {"paid": 11_800.0, "last_paid": date(2025, 8, 20)}})
        assert [c["number"] for c in out] == ["A1"] and out[0]["amounts"]["igst"] == 1_800 and out[0]["paid_on"] == "20-08-2025"

    @pytest.mark.parametrize("paid", [0.0, 5_000.0, 11_000.0])
    def test_not_fully_paid_is_not_reclaimable(self, paid):
        states = claimed_states(ev("claim", igst=1_800), ev("reversal", igst=1_800, reason="Rule 37", period="Jul-2025"))
        assert reclaim_candidates(states, {"b1": {"paid": paid, "last_paid": date(2025, 8, 1)}}) == []

    def test_other_reversals_are_not_reclaimed_automatically(self):
        states = claimed_states(ev("claim", igst=1_800), ev("reversal", igst=1_800, reason="Blocked credit", period="Jul-2025"))
        assert reclaim_candidates(states, {"b1": {"paid": 11_800.0, "last_paid": date(2025, 8, 1)}}) == []

    def test_no_payment_record_means_no_candidate(self):
        states = claimed_states(ev("claim", igst=1_800), ev("reversal", igst=1_800, reason="Rule 37", period="Jul-2025"))
        assert reclaim_candidates(states, {}) == []

def bill(i, vendor, number, when, total, tds=None):
    b = {"bill_id": i, "vendor": vendor, "number": number, "date": when, "total": total}
    if tds:
        b["tds"] = tds
    return b

def txn(i, when, amount, narration):
    return {"id": i, "date": when, "amount": amount, "narration": narration}

def by_txn(proposals):
    return {p["txn_id"]: p for p in proposals}

class TestMatcher:
    def test_exact_amount_with_invoice_number_and_name_is_high(self):
        out = suggest_payments([bill("b1", "Alpha Steel Pvt Ltd", "INV/25-26/0012", date(2025, 6, 5), 11_800)],
                               [txn("t1", date(2025, 6, 20), 11_800, "NEFT-ALPHA STEEL PVT LTD-INV 25 26 12")])
        p = out[0]
        assert p["confidence"] == "high" and p["kind"] == "full" and p["bills"][0]["bill_id"] == "b1" and p["score"] >= 0.9
        assert any("invoice number" in r for r in p["reasons"])

    def test_payment_net_of_tds_matches(self):
        out = suggest_payments([bill("b1", "Sharma & Associates", "S-77", date(2025, 6, 6), 50_000, tds=5_000)],
                               [txn("t1", date(2025, 6, 25), 45_000, "IMPS/SHARMA ASSOC/payment")])
        assert out[0]["confidence"] == "high" and any("net of TDS" in r for r in out[0]["reasons"])

    def test_one_payment_for_two_invoices_of_the_same_supplier(self):
        bills = [bill("b3", "Delta Logistics", "D-9", date(2025, 6, 7), 20_000), bill("b4", "Delta Logistics", "D-10", date(2025, 6, 8), 30_000)]
        out = suggest_payments(bills, [txn("t3", date(2025, 6, 28), 50_000, "RTGS DELTA LOGISTICS")])
        assert out[0]["kind"] == "multi" and {b["bill_id"] for b in out[0]["bills"]} == {"b3", "b4"}
        assert out[0]["confidence"] == "medium"

    def test_part_payment_needs_the_invoice_number_as_evidence(self):
        b = [bill("b1", "Omega Works", "OW-2025-05", date(2025, 6, 9), 9_000)]
        out = suggest_payments(b, [txn("t1", date(2025, 6, 30), 4_000, "NEFT OMEGA WORKS OW 2025 05 part")])
        assert out[0]["kind"] == "partial" and out[0]["bills"][0]["amount"] == 4_000
        assert suggest_payments(b, [txn("t1", date(2025, 6, 30), 4_000, "NEFT OMEGA WORKS part")]) == []

    def test_unrelated_debits_are_not_proposed(self):
        b = [bill("b1", "Alpha Steel", "A-1001", date(2025, 6, 5), 11_800)]
        assert suggest_payments(b, [txn("t1", date(2025, 6, 20), 9_999, "UPI to random person")]) == []
        assert suggest_payments(b, [txn("t2", date(2025, 6, 20), 11_800, "UPI to random person")]) == []     # amount alone is not enough

    def test_a_payment_long_before_the_invoice_is_ruled_out(self):
        b = [bill("b1", "Omega Works", "OW-5", date(2025, 6, 9), 9_000)]
        assert suggest_payments(b, [txn("t1", date(2025, 5, 1), 9_000, "NEFT OMEGA WORKS")]) == []
        assert suggest_payments(b, [txn("t2", date(2025, 6, 5), 9_000, "NEFT OMEGA WORKS")])      # a few days early is tolerated

    def test_a_bank_row_is_used_once_and_a_bill_only_up_to_its_balance(self):
        bills = [bill("b1", "Alpha Steel", "A-1001", date(2025, 6, 5), 10_000), bill("b2", "Alpha Steel", "A-1002", date(2025, 6, 5), 10_000)]
        txns = [txn("t1", date(2025, 6, 20), 10_000, "NEFT ALPHA STEEL A-1001"), txn("t2", date(2025, 6, 21), 10_000, "NEFT ALPHA STEEL")]
        out = suggest_payments(bills, txns)
        assert len({p["txn_id"] for p in out}) == len(out)
        used = {b["bill_id"] for p in out for b in p["bills"]}
        assert used == {"b1", "b2"} and by_txn(out)["t1"]["bills"][0]["bill_id"] == "b1"

    def test_already_paid_bills_are_not_offered_again(self):
        b = [bill("b1", "Alpha Steel", "A-1001", date(2025, 6, 5), 10_000)]
        t = [txn("t1", date(2025, 6, 20), 10_000, "NEFT ALPHA STEEL A-1001")]
        assert suggest_payments(b, t, already_paid={"b1": 10_000}) == []
        out = suggest_payments(b, [txn("t2", date(2025, 6, 22), 4_000, "NEFT ALPHA STEEL A-1001")], already_paid={"b1": 6_000})
        assert out and out[0]["kind"] == "full" and "balance" in " ".join(out[0]["reasons"])

    def test_zero_and_negative_amounts_are_ignored(self):
        b = [bill("b1", "Alpha Steel", "A-1001", date(2025, 6, 5), 10_000)]
        assert suggest_payments(b, [txn("t1", date(2025, 6, 20), 0, "ALPHA STEEL A-1001"), txn("t2", date(2025, 6, 20), -10_000, "ALPHA STEEL A-1001")]) == []

    def test_truncated_narrations_still_match_the_supplier(self):
        out = suggest_payments([bill("b1", "Hindustan Fabricators Private Limited", "HF-221", date(2025, 6, 5), 23_600)],
                               [txn("t1", date(2025, 6, 15), 23_600, "NEFT HINDUSTAN FABRI")])
        assert out and out[0]["confidence"] == "high"

    def test_proposals_are_sorted_best_first_and_json_friendly(self):
        import json
        bills = [bill("b1", "Alpha Steel", "A-1001", date(2025, 6, 5), 10_000), bill("b2", "Delta Logistics", "D-9", date(2025, 6, 7), 20_000)]
        out = suggest_payments(bills, [txn("t1", date(2025, 6, 20), 20_000, "RTGS DELTA LOGISTICS"), txn("t2", date(2025, 6, 21), 10_000, "NEFT ALPHA STEEL A-1001")])
        assert [p["score"] for p in out] == sorted((p["score"] for p in out), reverse=True)
        json.dumps(out)

    @pytest.mark.parametrize("name,tokens", [("M/s Alpha Steel Pvt. Ltd.", ["ALPHA", "STEEL"]), ("A & B Co", []), ("Sri Lakshmi Traders", ["SRI", "LAKSHMI", "TRADERS"])])
    def test_name_tokens_drop_company_form_words(self, name, tokens):
        assert name_tokens(name) == tokens

    def test_no_bank_row_is_ever_used_twice_on_random_data(self):
        rng = random.Random(9)
        vendors = ["Alpha Steel", "Delta Logistics", "Omega Works", "Sigma Traders"]
        bills = [bill(f"b{i}", rng.choice(vendors), f"INV-{1000 + i}", date(2025, 6, rng.randint(1, 20)), float(rng.choice([5_000, 10_000, 12_500, 20_000])))
                 for i in range(25)]
        txns = [txn(f"t{i}", date(2025, 6, rng.randint(5, 30)), float(rng.choice([5_000, 10_000, 12_500, 20_000, 30_000])),
                    f"NEFT {rng.choice(vendors).upper()} {rng.choice(['', 'INV-' + str(1000 + rng.randint(0, 24))])}") for i in range(30)]
        out = suggest_payments(bills, txns)
        assert len({p["txn_id"] for p in out}) == len(out)
        spent: dict = {}
        for p in out:
            for b in p["bills"]:
                spent[b["bill_id"]] = spent.get(b["bill_id"], 0) + b["amount"]
        totals = {b["bill_id"]: b["total"] for b in bills}
        assert all(spent[k] <= totals[k] + 1.0 for k in spent)
