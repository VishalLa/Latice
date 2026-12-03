from __future__ import annotations

from datetime import date
from typing import Optional

import pytest

from ledger import build_complete_ledger
from ledger.utils.identity import (
    deductee_type_from_pan,
    gstin_check_char,
    is_valid_gstin,
    is_valid_pan,
    pan_from_gstin,
)
from ledger.journal import JournalBuilder
from ledger.tds import TDSEngine
from schema import DeducteeType, DrCr, TDS_SECTIONS, TDSEntry, TDSRegister
from schema.tds_schema import (
    act_regime,
    return_form_name,
    section_on,
)

IND = DeducteeType.INDIVIDUAL_HUF
OTHERS = DeducteeType.COMPANY_OTHERS
PAN_INDIVIDUAL = "ABCPD1234E"       
PAN_COMPANY = "AAACH1234C"          
GSTIN_VALID = "27AAPFU0939F1ZV"    
GSTIN_BAD_CHECKSUM = "27AAPFU0939F1ZW"

def make_bill(vendor: str, taxable: float, narration: str, when: str = "10-06-2025",
              gst_rate: float = 0.0, **extra) -> dict:
    gst = round(taxable * gst_rate, 2)
    bill = {
        "_status": "ok", "direction": "input", "vendor_name": vendor,
        "invoice_number": f"INV-{vendor[:3]}-{when}-{int(taxable)}", "invoice_date": when,
        "taxable_amount": taxable, "cgst_amount": gst / 2, "sgst_amount": gst / 2,
        "igst_amount": 0.0, "grand_total": taxable + gst,
        "narration": narration, "account_name": narration,
    }
    bill.update(extra)
    return bill

def run(engine: TDSEngine, bill: dict, **kwargs):
    entries = JournalBuilder.to_journal_entries([bill])
    assert entries, "journal entry could not be built for the test bill"
    return engine.process_bill(bill, journal_entry=entries[0], **kwargs)

class TestIdentity:
    def test_known_valid_gstins_pass_checksum(self):
        assert is_valid_gstin("27AAPFU0939F1ZV")
        assert is_valid_gstin("29AAGCB7383J1Z4")

    def test_single_character_misread_fails_checksum(self):
        assert not is_valid_gstin(GSTIN_BAD_CHECKSUM)
        assert not is_valid_gstin("27AAPFU093OF1ZV")      
        assert pan_from_gstin(GSTIN_BAD_CHECKSUM) is None

    def test_pan_is_embedded_in_gstin(self):
        assert pan_from_gstin(GSTIN_VALID) == "AAPFU0939F"
        assert gstin_check_char(GSTIN_VALID[:14]) == GSTIN_VALID[14]

    def test_unverified_pan_derivation_is_opt_in(self):
        assert pan_from_gstin(GSTIN_BAD_CHECKSUM, require_checksum=False) == "AAPFU0939F"

    @pytest.mark.parametrize("pan,expected", [
        ("ABCPD1234E", DeducteeType.INDIVIDUAL_HUF),  
        ("AAAHX1234A", DeducteeType.INDIVIDUAL_HUF),  
        ("AAACH1234C", DeducteeType.COMPANY_OTHERS),   
        ("AABCT1234F", DeducteeType.COMPANY_OTHERS),  
        ("AAPFU0939F", DeducteeType.COMPANY_OTHERS),    
        ("not-a-pan",  DeducteeType.UNKNOWN),
        (None,         DeducteeType.UNKNOWN),
    ])
    def test_entity_type_from_pan(self, pan, expected):
        assert deductee_type_from_pan(pan) == expected

    def test_pan_format_validation(self):
        assert is_valid_pan("ABCPD1234E")
        assert not is_valid_pan("ABCPD12345")
        assert not is_valid_pan("ABCXD1234E")          
        assert not is_valid_pan("")

class TestSchema:
    def test_nsdl_section_code_strips_subclause_underscore(self):
        entry = TDSEntry(section_code="194J_b", deductee_name="X", gross_amount=100,
                         tds_base=100, tds_rate=10, tds_amount=10, net_payment=90)
        assert entry.nsdl_section_code == "194Jb"

    def test_194c_aggregate_limit_is_one_lakh(self):
        assert TDS_SECTIONS["194C"].threshold_aggregate == 100_000
        assert TDS_SECTIONS["194C"].threshold_single == 30_000

    def test_thresholds_are_effective_dated(self):
        assert section_on("194J_b", date(2025, 3, 31)).threshold_aggregate == 30_000
        assert section_on("194J_b", date(2025, 4, 1)).threshold_aggregate == 50_000
        assert section_on("194I_b", date(2025, 3, 31)).threshold_aggregate == 240_000
        assert section_on("194I_b", date(2025, 4, 1)).threshold_aggregate == 600_000
        assert section_on("194H", date(2024, 9, 30)).rate_others == 5.0
        assert section_on("194H", date(2024, 10, 1)).rate_others == 2.0

    def test_register_serializes_form_and_act_regime_from_period_start(self):
        old = TDSRegister(entries=[], period_start=date(2026, 3, 1), period_end=date(2026, 3, 31)).to_dict()
        new = TDSRegister(entries=[], period_start=date(2026, 4, 1), period_end=date(2026, 4, 30)).to_dict()

        assert (old["act_regime"], old["form_name"]) == ("1961", "Form 26Q")
        assert (new["act_regime"], new["form_name"]) == ("2025", "Form 140")

    def test_194t_does_not_exist_before_april_2025(self):
        assert section_on("194T", date(2025, 3, 31)) is None
        assert section_on("194T", date(2025, 4, 1)).rate_others == 10.0

    def test_act_regime_and_form_name_switch_on_1_april_2026(self):
        assert (act_regime(date(2026, 3, 31)), return_form_name(date(2026, 3, 31))) == ("1961", "Form 26Q")
        assert (act_regime(date(2026, 4, 1)), return_form_name(date(2026, 4, 1))) == ("2025", "Form 140")

class TestDetection:
    engine = TDSEngine("2025-26")

    @pytest.mark.parametrize("text", [
        "Parent company reimbursement",      
        "Current account charges",           
        "Brent crude purchase",
        "Differential payment",
    ])
    def test_no_substring_false_positives(self, text):
        assert self.engine.detect_section(text) is None

    @pytest.mark.parametrize("text,expected", [
        ("Office Rent for May", "194I_b"),
        ("plant rent Jan", "194I_a"),
        ("insurance commission", "194D"),      
        ("brokerage", "194H"),
        ("advocate fees", "194J_b"),
        ("civil work contractor", "194C"),
        ("Contractors payment", "194C"),     
        ("bank interest on FD", "194A_bank"),
        ("partner remuneration", "194T"),      
        ("interest to partner", "194T"),       
    ])
    def test_longest_whole_word_match_wins(self, text, expected):
        assert self.engine.detect_section(text) == expected


class TestThresholds:
    def test_194c_single_payment_over_30k_is_taxed_even_if_aggregate_is_low(self):
        eng = TDSEngine("2025-26")
        res = run(eng, make_bill("ABC Contractors", 40_000, "contractor civil work"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res.tds_applied
        assert res.tds_entry.tds_amount == 400       

    def test_194c_below_both_limits_is_not_taxed(self):
        eng = TDSEngine("2025-26")
        res = run(eng, make_bill("ABC Contractors", 25_000, "contractor civil work"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert not res.tds_applied

    def test_194c_aggregate_crossing_taxes_from_that_payment_onward(self):
        eng = TDSEngine("2025-26")
        kw = dict(deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        for month, amount in [("10-05-2025", 28_000), ("10-08-2025", 29_000), ("10-11-2025", 28_000)]:
            assert not run(eng, make_bill("Raju Builders", amount, "contractor work", month), **kw).tds_applied
        res = run(eng, make_bill("Raju Builders", 20_000, "contractor work", "10-12-2025"), **kw)
        assert res.tds_applied                    
        assert res.tds_entry.tds_base == 20_000       
        assert res.tds_entry.tds_amount == 200
        assert any("earlier payments" in w for w in res.warnings)

    def test_194j_aggregate_crossing_taxes_the_whole_cumulative_amount(self):
        eng = TDSEngine("2025-26")
        kw = dict(deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        first = run(eng, make_bill("Adv Sharma", 30_000, "professional fees"), **kw)
        assert not first.tds_applied
        second = run(eng, make_bill("Adv Sharma", 30_000, "professional fees", "10-07-2025"), **kw)
        assert second.tds_applied
        assert second.tds_entry.tds_base == 60_000
        assert second.tds_entry.tds_amount == 6_000
        # The catch-up is not repeated on the next bill.
        third = run(eng, make_bill("Adv Sharma", 10_000, "professional fees", "10-08-2025"), **kw)
        assert third.tds_entry.tds_base == 10_000
        assert third.tds_entry.tds_amount == 1_000

    def test_threshold_is_compared_on_gst_exclusive_base(self):
        eng = TDSEngine("2025-26")
        res = run(eng, make_bill("Adv Rao", 49_000, "professional fees", gst_rate=0.18),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert not res.tds_applied

    def test_old_financial_year_uses_old_threshold(self):
        eng = TDSEngine("2024-25")
        res = run(eng, make_bill("Adv Rao", 40_000, "professional fees", "10-11-2024"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res.tds_applied
        eng2 = TDSEngine("2025-26")
        res2 = run(eng2, make_bill("Adv Rao", 40_000, "professional fees", "10-11-2025"),
                   deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert not res2.tds_applied

    def test_194q_taxes_only_the_amount_above_50_lakh(self):
        eng = TDSEngine("2025-26")
        kw = dict(tds_section="194Q", deductee_pan=PAN_COMPANY, deductee_type=OTHERS)
        under = run(eng, make_bill("Steel Traders", 4_000_000, "goods"), **kw)
        assert not under.tds_applied
        over = run(eng, make_bill("Steel Traders", 2_000_000, "goods", "10-07-2025"), **kw)
        assert over.tds_applied
        assert over.tds_entry.tds_base == 1_000_000     # only the part above 50 lakh
        assert over.tds_entry.tds_amount == 1_000       # 0.1 %
        again = run(eng, make_bill("Steel Traders", 500_000, "goods", "10-08-2025"), **kw)
        assert again.tds_entry.tds_base == 500_000

class TestAggregationKey:
    def test_pan_unifies_spelling_variants_of_one_vendor(self):
        eng = TDSEngine("2025-26")
        run(eng, make_bill("Adv Sharma", 30_000, "professional fees"), deductee_pan=PAN_INDIVIDUAL)
        res = run(eng, make_bill("Adv. Sharma", 30_000, "professional fees", "10-07-2025"),
                  deductee_pan=PAN_INDIVIDUAL)
        assert res.tds_applied

    def test_different_pans_are_tracked_separately(self):
        eng = TDSEngine("2025-26")
        run(eng, make_bill("Adv Sharma", 30_000, "professional fees"), deductee_pan=PAN_INDIVIDUAL)
        res = run(eng, make_bill("Adv Sharma", 30_000, "professional fees", "10-07-2025"),
                  deductee_pan="AAAPA1111A")
        assert not res.tds_applied

    def test_name_fallback_normalises_punctuation_and_case(self):
        k = TDSEngine.deductee_key
        assert k("M/s Sharma & Co.") == k("SHARMA CO")
        assert k("Delhi Works Pvt. Ltd.") == k("delhi works private limited")

    def test_state_survives_a_new_engine_instance(self):
        """The service layer builds a fresh engine per bill and primes it from the DB."""
        first = TDSEngine("2025-26")
        run(first, make_bill("Adv Sharma", 30_000, "professional fees"), deductee_pan=PAN_INDIVIDUAL,
            deductee_type=IND)
        persisted = dict(first._aggregates)              
        assert persisted, "engine recorded no aggregates"

        second = TDSEngine("2025-26")
        second._aggregates.update(persisted)           
        res = run(second, make_bill("Adv Sharma", 30_000, "professional fees", "10-07-2025"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res.tds_applied
        assert res.tds_entry.tds_base == 60_000         

        third = TDSEngine("2025-26")
        third._aggregates.update(second._aggregates)
        res3 = run(third, make_bill("Adv Sharma", 10_000, "professional fees", "10-08-2025"),
                   deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res3.tds_entry.tds_base == 10_000          

class TestRates:
    def test_missing_pan_raises_rate_to_20_percent(self):
        res = run(TDSEngine("2025-26"), make_bill("Unknown Pro", 80_000, "professional fees"))
        assert res.tds_entry.tds_rate == 20.0
        assert res.tds_entry.rate_enhanced_206aa
        assert any("206AA" in w for w in res.warnings)

    def test_194q_without_pan_is_5_percent_not_20(self):
        res = run(TDSEngine("2025-26"), make_bill("Steel Traders", 6_000_000, "goods"),
                  tds_section="194Q")
        assert res.tds_entry.tds_rate == 5.0

    def test_pan_derived_from_vendor_gstin_avoids_206aa(self):
        """The OCR pipeline only knows the vendor GSTIN; it never supplied a PAN."""
        res = run(TDSEngine("2025-26"),
                  make_bill("Sharma Associates", 80_000, "professional fees", vendor_gstin=GSTIN_VALID))
        assert res.tds_entry.tds_rate == 10.0
        assert not res.tds_entry.rate_enhanced_206aa
        assert res.tds_entry.deductee_pan == "AAPFU0939F"
        assert res.tds_entry.deductee_gstin == GSTIN_VALID

    def test_corrupted_gstin_is_not_trusted_and_is_reported(self):
        res = run(TDSEngine("2025-26"),
                  make_bill("Sharma Associates", 80_000, "professional fees", vendor_gstin=GSTIN_BAD_CHECKSUM))
        assert res.tds_entry.rate_enhanced_206aa
        assert res.tds_entry.deductee_pan is None
        assert any("checksum" in w for w in res.warnings)

    def test_unverified_gstin_can_be_trusted_explicitly(self):
        res = run(TDSEngine("2025-26", trust_unverified_gstin=True),
                  make_bill("Sharma Associates", 80_000, "professional fees", vendor_gstin=GSTIN_BAD_CHECKSUM))
        assert res.tds_entry.deductee_pan == "AAPFU0939F"

    def test_194c_rate_follows_pan_status_letter(self):
        indiv = run(TDSEngine("2025-26"), make_bill("A", 50_000, "contractor work", deductee_pan=PAN_INDIVIDUAL))
        comp = run(TDSEngine("2025-26"), make_bill("B", 50_000, "contractor work", deductee_pan=PAN_COMPANY))
        assert indiv.tds_entry.tds_rate == 1.0
        assert comp.tds_entry.tds_rate == 2.0

    def test_pan_overrides_conflicting_declared_type(self):
        res = run(TDSEngine("2025-26"), make_bill("A", 50_000, "contractor work"),
                  deductee_pan=PAN_COMPANY, deductee_type=IND)
        assert res.tds_entry.tds_rate == 2.0
        assert any("conflicts with PAN" in w for w in res.warnings)

class TestAmounts:
    def test_tds_rounds_half_up_not_half_even(self):
        res = run(TDSEngine("2025-26"), make_bill("Big Advocate", 60_025, "advocate fee"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res.tds_entry.tds_amount == 6_003

    def test_tds_never_exceeds_the_payment(self):
        eng = TDSEngine("2025-26")
        kw = dict(deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        run(eng, make_bill("Adv Rao", 49_000, "professional fees"), **kw)
        res = run(eng, make_bill("Adv Rao", 1_500, "professional fees", "10-07-2025"), **kw)
        assert res.tds_applied
        assert res.tds_entry.tds_amount <= 1_500
        assert res.tds_entry.net_payment >= 0
        assert any("capped" in w for w in res.warnings)

    def test_journal_entry_stays_balanced_after_tds_split(self):
        eng = TDSEngine("2025-26")
        res = run(eng, make_bill("Adv Rao", 80_000, "professional fees", gst_rate=0.18),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        lines = res.journal_entry.lines
        debits = sum(l.amount for l in lines if l.dr_cr == DrCr.DEBIT)
        credits = sum(l.amount for l in lines if l.dr_cr == DrCr.CREDIT)
        assert abs(debits - credits) < 0.01
        assert any("TDS" in l.account.name for l in lines)

    def test_tds_base_excludes_gst(self):
        res = run(TDSEngine("2025-26"), make_bill("Adv Rao", 80_000, "professional fees", gst_rate=0.18),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        assert res.tds_entry.tds_base == 80_000
        assert res.tds_entry.tds_amount == 8_000
        assert res.tds_entry.gross_amount == pytest.approx(94_400)

class TestRobustness:
    def test_process_bill_without_journal_entry_no_longer_crashes(self):
        res = TDSEngine("2025-26").process_bill(
            make_bill("Adv Rao", 90_000, "professional fees"),
            journal_entry=None, deductee_pan=PAN_INDIVIDUAL)
        assert res.tds_applied and res.journal_entry is None

    def test_bill_outside_engine_fy_is_flagged(self):
        eng = TDSEngine("2024-25")
        res = run(eng, make_bill("Adv Rao", 90_000, "professional fees", "10-06-2025"),
                  deductee_pan=PAN_INDIVIDUAL)
        assert any("belongs to FY 2025-26" in w for w in res.warnings)

    def test_section_not_yet_in_force_is_skipped_with_a_warning(self):
        res = run(TDSEngine("2024-25"),
                  make_bill("Firm Partner", 60_000, "partner remuneration", "10-01-2025"),
                  deductee_pan=PAN_INDIVIDUAL)
        assert not res.tds_applied
        assert any("not in force" in w for w in res.warnings)

    def test_mark_deposited_updates_the_entry(self):
        eng = TDSEngine("2025-26")
        res = run(eng, make_bill("Adv Rao", 90_000, "professional fees"),
                  deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        ok = eng.mark_deposited(res.tds_entry.entry_id, date(2025, 7, 7), "0510308", "00123")
        assert ok
        assert eng.get_register().entries[0].deposit_date == date(2025, 7, 7)

    def test_default_financial_year_follows_today(self):
        fy = TDSEngine().financial_year
        assert len(fy) == 7 and fy[4] == "-"

class TestReturnsAndPipeline:
    def test_form_26q_builds_and_labels_the_form(self):
        eng = TDSEngine("2025-26", "DELX12345Y", "Test Co")
        kw = dict(deductee_pan=PAN_INDIVIDUAL, deductee_type=IND)
        run(eng, make_bill("Adv Sharma", 90_000, "professional fees", "10-07-2025"), **kw)
        q2 = eng.build_form_26q("Q2", date(2025, 7, 1), date(2025, 9, 30))
        assert len(q2.lines) == 1
        assert q2.lines[0].section_code == "194Jb"
        assert q2.form_name == "Form 26Q" and q2.act_regime == "1961"

        q1_new_act = eng.build_form_26q("Q1", date(2026, 4, 1), date(2026, 6, 30))
        assert q1_new_act.form_name == "Form 140" and q1_new_act.act_regime == "2025"

    def test_full_pipeline_builds_with_tds_entries_present(self):
        bills = [
            make_bill("Sharma Associates", 80_000, "Professional fees", "12-06-2025",
                      gst_rate=0.18, vendor_gstin=GSTIN_VALID),
            make_bill("Delhi Civil Works", 40_000, "civil work contractor", "15-06-2025",
                      gst_rate=0.18, deductee_pan=PAN_INDIVIDUAL, deductee_type="individual"),
            make_bill("Parent Holdings", 20_000, "Parent company reimbursement", "01-08-2025", gst_rate=0.18),
        ]
        result = build_complete_ledger(
            bills=bills, as_on_date=date(2026, 3, 31), period_label="FY 2025-26",
            deductor_tan="DELX12345Y", deductor_name="Test Co")
        assert result["trial_balance"].is_balanced
        register = result["tds_register"]
        by_vendor = {e.deductee_name: e for e in register.entries}
        assert set(by_vendor) == {"Sharma Associates", "Delhi Civil Works"}   
        assert by_vendor["Sharma Associates"].tds_amount == 8_000
        assert by_vendor["Delhi Civil Works"].tds_amount == 400
        assert register.missing_pan() == []
