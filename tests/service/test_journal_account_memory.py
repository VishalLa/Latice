from __future__ import annotations

from types import SimpleNamespace

from database import BusinessProfileModel, DatabaseManager, User
from matcher.memory_matcher.journal_account_memory import JournalAccountMemory
from matcher.residual_reconciler import ResidualReconciler
from schema import BankStatement
from service.ledger_service.rec_journal_posting import RecJournalPosting


def test_reviewed_account_choice_is_user_scoped_and_profile_name_independent(
    tmp_path,
) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'journal-account-memory.db'}")
    db.init_db()
    db.run(lambda session: session.add_all([
        User(
            id="memory-user-a", password_hash="x", first_name="A", phone_no="1"
        ),
        User(
            id="memory-user-b", password_hash="x", first_name="B", phone_no="2"
        ),
        BusinessProfileModel(
            id="memory-profile-a", user_id="memory-user-a",
            legal_name="Acme Traders Ltd", trade_name="Acme Retail",
        ),
        BusinessProfileModel(
            id="memory-profile-a2", user_id="memory-user-a",
            legal_name="Acme Services Ltd", trade_name=None,
        ),
    ]))

    posting = RecJournalPosting(db)
    narration = "UPI/123456789/ACME TRADERS LTD/CAFE LUNCH"
    rejected = posting.approve_journal_entries(
        [
            {
                "status": "REJECTED", "amount": 25, "narration": narration,
                "direction": "out", "debit_account": "Meals",
                "credit_account": "Bank A/c",
            },
            {
                "status": "pending_review", "amount": 25, "narration": narration,
                "direction": "out", "debit_account": "Meals",
                "credit_account": "Bank A/c",
            },
        ],
        user_id="memory-user-a",
    )
    assert rejected["posted"] == 0
    assert rejected["skipped"] == 2
    assert JournalAccountMemory(db.new_session, "memory-user-a").lookup(
        narration, "out"
    ) is None

    modified = posting.approve_journal_entries(
        [{
            "status": "MODIFIED", "amount": 25,
            "narration": narration, "direction": "out",
            "debit_account": "Meals and Refreshments",
            "credit_account": "Bank A/c",
        }],
        user_id="memory-user-a",
    )
    assert modified["posted"] == 1
    assert JournalAccountMemory(db.new_session, "memory-user-a").lookup(
        "UPI/999999999/Acme Retail/CAFE LUNCH", "debit"
    ) == "Meals and Refreshments"
    assert JournalAccountMemory(db.new_session, "memory-user-a").lookup(
        narration, "in"
    ) is None
    assert JournalAccountMemory(db.new_session, "memory-user-b").lookup(
        narration, "out"
    ) is None
    db.dispose()


def test_account_memory_draft_is_still_pending_review_and_skips_ai(monkeypatch) -> None:
    class AccountMemory:
        @staticmethod
        def lookup(narration: str, direction: str) -> str | None:
            assert narration == "UPI CAFE LUNCH"
            assert direction == "out"
            return "Meals and Refreshments"

    def fail_ai_initialization(**_kwargs):
        raise AssertionError("AI must not be initialized when memory has a match")

    monkeypatch.setattr(
        "matcher.residual_reconciler.get_shared_llm", fail_ai_initialization
    )

    bank = BankStatement(
        row_index=12, bank_name="Test Bank", template_version="1",
        date="2026-01-15", narration="UPI CAFE LUNCH", debit_amount=25.0,
    )
    reconciler = ResidualReconciler(
        pending_ledger=[],
        pending_bank=[bank],
        config=SimpleNamespace(OLLAMA_NAME="test", OLLAMA_URL="http://localhost"),
        journal_account_memory=AccountMemory(),
    )

    drafts, unresolved, skipped, reason = reconciler._generate_journal_drafts(
        [{"item": bank}]
    )

    assert unresolved == []
    assert not skipped and reason is None
    assert drafts[0]["source"] == "memory"
    assert drafts[0]["status"] == "pending_review"
    assert drafts[0]["direction"] == "out"
    assert drafts[0]["debit_account"] == "Meals and Refreshments"
    assert drafts[0]["credit_account"] == "Bank A/c"
