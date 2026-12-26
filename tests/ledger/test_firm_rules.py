from __future__ import annotations

import copy
from datetime import date, datetime

import pytest

from ledger.firm_rules import (
    GENESIS, PERMISSIONS, ROLES, assess_client, can, can_assign, can_manage_member, chain_hash, effective_status,
    four_eyes_error, next_status, snapshot_hash, statutory_due_dates, verify_chain,
)

class TestRoles:
    @pytest.mark.parametrize("role,allowed", [
        ("owner", set(PERMISSIONS)),
        ("admin", {"view", "prepare", "approve", "manage_clients", "manage_members"}),
        ("preparer", {"view", "prepare"}),
        ("reviewer", {"view", "approve"}),
        ("viewer", {"view"}),
    ])
    def test_permission_matrix(self, role, allowed):
        assert {p for p in PERMISSIONS if can(role, p)} == allowed

    def test_unknown_roles_have_no_permissions_and_unknown_permissions_are_errors(self):
        assert not any(can(r, p) for r in (None, "", "intern", "OWNER") for p in PERMISSIONS)
        with pytest.raises(ValueError):
            can("owner", "delete_everything")

    def test_maker_and_checker_are_different_roles(self):
        assert can("preparer", "prepare") and not can("preparer", "approve")
        assert can("reviewer", "approve") and not can("reviewer", "prepare")

    def test_only_the_owner_manages_the_firm(self):
        assert [r for r in ROLES if can(r, "manage_firm")] == ["owner"]

    def test_role_assignment_rules(self):
        assert can_assign("owner", "admin") and not can_assign("owner", "owner")
        assert can_assign("admin", "preparer") and not can_assign("admin", "admin") and not can_assign("admin", "owner")
        assert not any(can_assign(r, "viewer") for r in ("preparer", "reviewer", "viewer", None))

    def test_who_can_change_whom(self):
        assert can_manage_member("owner", "admin") and can_manage_member("admin", "viewer")
        assert not can_manage_member("admin", "admin") and not can_manage_member("admin", "owner")
        assert not can_manage_member("owner", "owner")                    
        assert not can_manage_member("preparer", "viewer")

class TestApprovals:
    def test_four_eyes(self):
        assert four_eyes_error(True, "u1", "u1")
        assert four_eyes_error(True, "u1", "u2") is None
        assert four_eyes_error(False, "u1", "u1") is None              
        assert four_eyes_error(True, None, "u1") is None

    @pytest.mark.parametrize("current,action,expected", [
        ("draft", "submit", "submitted"), ("rejected", "submit", "submitted"),
        ("submitted", "approve", "approved"), ("submitted", "reject", "rejected"),
        ("approved", "reopen", "draft"), ("rejected", "reopen", "draft"), ("submitted", "reopen", "draft"),
        ("draft", "approve", None), ("draft", "reject", None), ("approved", "submit", None),
        ("approved", "approve", None), ("rejected", "approve", None), ("draft", "reopen", None),
    ])
    def test_state_machine(self, current, action, expected):
        assert next_status(current, action) == expected

    def test_a_changed_snapshot_makes_an_approval_stale(self):
        assert effective_status("approved", "h1", "h1") == "approved"
        assert effective_status("approved", "h1", "h2") == "stale"
        assert effective_status("submitted", "h1", "h2") == "stale"
        assert effective_status("draft", "h1", "h2") == "draft" and effective_status("rejected", "h1", "h2") == "rejected"
        assert effective_status("approved", "h1", None) == "approved"  

    def test_snapshot_hash_ignores_key_order_but_not_values(self):
        assert snapshot_hash({"a": 1, "b": [1, 2]}) == snapshot_hash({"b": [1, 2], "a": 1})
        assert snapshot_hash({"a": 1}) != snapshot_hash({"a": 2})

def make_chain(n=6):
    rows, prev = [], GENESIS
    for i in range(1, n + 1):
        row = {"seq": i, "actor_user_id": "u1", "client_user_id": "c1", "action": f"act-{i}", "entity_type": "bill",
               "entity_id": str(i), "details": {"n": i}, "created_at": datetime(2025, 6, i), "prev_hash": prev}
        row["hash"] = chain_hash(prev, row)
        rows.append(row)
        prev = row["hash"]
    return rows

class TestAuditChain:
    def test_an_untouched_chain_verifies(self):
        assert verify_chain(make_chain()) == {"ok": True, "checked": 6, "first_bad_seq": None, "reason": ""}
        assert verify_chain([])["ok"]

    @pytest.mark.parametrize("field,value", [
        ("actor_user_id", "someone-else"), ("action", "deleted nothing"), ("entity_id", "999"),
        ("details", {"n": 0}), ("created_at", datetime(2020, 1, 1)), ("client_user_id", "c2"),
    ])
    def test_editing_any_recorded_field_is_detected(self, field, value):
        rows = make_chain()
        rows[2][field] = value
        res = verify_chain(rows)
        assert not res["ok"] and res["first_bad_seq"] == 3 and "altered" in res["reason"]

    def test_deleting_a_row_is_detected(self):
        rows = make_chain()
        del rows[3]
        res = verify_chain(rows)
        assert not res["ok"] and res["first_bad_seq"] == 4

    def test_reordering_is_detected(self):
        rows = make_chain()
        rows[1], rows[2] = rows[2], rows[1]
        assert not verify_chain(rows)["ok"]

    def test_deleting_the_last_row_cannot_be_detected_by_the_chain_alone(self):
        """Known limit of a hash chain: truncation from the end is only visible against a stored head hash."""
        assert verify_chain(make_chain()[:-1])["ok"]

    def test_rewriting_a_row_and_fixing_its_hash_still_breaks_the_next_link(self):
        rows = make_chain()
        rows[1]["action"] = "forged"
        rows[1]["hash"] = chain_hash(rows[1]["prev_hash"], rows[1])
        res = verify_chain(rows)
        assert not res["ok"] and res["first_bad_seq"] == 3 and "link" in res["reason"]

    def test_hash_depends_on_the_previous_hash(self):
        row = make_chain(1)[0]
        assert chain_hash(GENESIS, row) != chain_hash("1" * 64, row)

    def test_input_rows_are_not_mutated(self):
        rows = make_chain()
        before = copy.deepcopy(rows)
        verify_chain(rows)
        assert rows == before

class TestDueDates:
    def test_monthly(self):
        d = statutory_due_dates(date(2025, 6, 30))
        assert (d["gstr1"], d["gstr3b"], d["tds_deposit"]) == (date(2025, 7, 11), date(2025, 7, 20), date(2025, 7, 7))

    def test_december_rolls_into_the_next_year(self):
        d = statutory_due_dates(date(2025, 12, 31))
        assert d["gstr1"] == date(2026, 1, 11) and d["tds_deposit"] == date(2026, 1, 7)

    def test_tds_for_march_is_due_on_30_april(self):
        assert statutory_due_dates(date(2026, 3, 31))["tds_deposit"] == date(2026, 4, 30)

    def test_quarterly_qrmp_uses_the_22nd_or_24th_by_state(self):
        maharashtra = statutory_due_dates(date(2025, 6, 30), "quarterly", "27")
        delhi = statutory_due_dates(date(2025, 6, 30), "quarterly", "07")
        assert (maharashtra["gstr1"], maharashtra["gstr3b"]) == (date(2025, 7, 13), date(2025, 7, 22))
        assert delhi["gstr3b"] == date(2025, 7, 24)
        assert statutory_due_dates(date(2025, 6, 30), "quarterly")["gstr3b"] == date(2025, 7, 24)

TODAY = date(2025, 7, 15)
CLEAN = {"gstr1_generated": True, "gstr1_balanced": True, "gstr1_exceptions": 0, "gstr3b_committed": True,
         "approval_gstr1": "approved", "approval_gstr3b": "approved"}

class TestReadiness:
    def test_a_fully_prepared_and_approved_client_is_ready(self):
        a = assess_client(CLEAN, TODAY)
        assert a["ready"] and a["blockers"] == [] and a["exposure"] == 0

    def test_nothing_done_yet_is_not_ready(self):
        a = assess_client({}, TODAY)
        assert not a["ready"] and {b["code"] for b in a["blockers"]} == {"gstr1_missing", "gstr3b_missing"}

    def test_failed_and_pending_bills_block(self):
        codes = {b["code"] for b in assess_client({**CLEAN, "bills_failed": 2, "bills_pending": 1}, TODAY)["blockers"]}
        assert codes == {"bills_failed", "bills_pending"}

    def test_exceptions_carry_their_rupee_exposure(self):
        a = assess_client({**CLEAN, "gstr1_exceptions": 3, "gstr1_exposure": 45_000.0}, TODAY)
        assert not a["ready"] and a["exposure"] == 45_000 and a["blockers"][0]["amount"] == 45_000

    def test_an_unbalanced_gstr1_blocks(self):
        assert "gstr1_unbalanced" in {b["code"] for b in assess_client({**CLEAN, "gstr1_balanced": False}, TODAY)["blockers"]}

    @pytest.mark.parametrize("status,text", [(None, "not yet submitted"), ("draft", "not yet submitted"), ("submitted", "awaiting review"),
                                             ("rejected", "was rejected"), ("stale", "changed since it was approved")])
    def test_unapproved_returns_block_with_the_reason(self, status, text):
        a = assess_client({**CLEAN, "approval_gstr1": status}, TODAY)
        assert not a["ready"] and any(text in b["text"] for b in a["blockers"])

    def test_itc_at_risk_is_a_warning_that_still_counts_as_exposure(self):
        a = assess_client({**CLEAN, "itc_at_risk": 9_000.0}, TODAY)
        assert a["ready"] and a["exposure"] == 9_000 and a["warnings"][0]["code"] == "itc_at_risk"

    def test_tds_pending_is_a_warning_until_the_deposit_date_passes(self):
        m = {**CLEAN, "tds_pending_count": 2, "tds_pending_amount": 8_000.0}
        before = assess_client({**m, "due": {"tds_deposit": date(2025, 7, 20)}}, TODAY)
        after = assess_client({**m, "due": {"tds_deposit": date(2025, 7, 7)}}, TODAY)
        assert before["ready"] and before["warnings"][0]["code"] == "tds_deposit"
        assert not after["ready"] and "deposit date passed" in after["blockers"][0]["text"] and after["exposure"] == 8_000

    def test_overdue_returns_are_flagged_unless_approved(self):
        due = {"gstr1": date(2025, 7, 11), "gstr3b": date(2025, 7, 20)}
        late = assess_client({**CLEAN, "approval_gstr1": "submitted", "due": due}, TODAY)
        assert "gstr1_overdue" in {b["code"] for b in late["blockers"]} and "gstr3b_overdue" not in {b["code"] for b in late["blockers"]}
        assert late["days_to_due"] == {"gstr1": -4, "gstr3b": 5}
        assert assess_client({**CLEAN, "due": due}, TODAY)["ready"]

    def test_output_is_json_friendly(self):
        import json
        json.dumps(assess_client({**CLEAN, "due": {"gstr1": date(2025, 7, 11)}, "itc_at_risk": 5.0}, TODAY))
