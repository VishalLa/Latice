from __future__ import annotations

from database import DatabaseManager, MatchPatternModel, MatchResultModel
from service.bank_rec_service.store_bank_rec_data import PushBankRecData


def test_legacy_result_writer_persists_matches_per_run_not_as_patterns(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'reconciliation-results.db'}")
    db.init_db()
    pusher = PushBankRecData(db)
    run = pusher.create_run(user_id=None, bank_name="Test Bank")
    pusher.push_all_data(
        statements_data=[{
            "row_index": 1,
            "bank_name": "Test Bank",
            "template_version": "1",
            "narration": "UPI Vendor Foods",
            "debit_amount": 25.0,
            "credit_amount": 0.0,
        }],
        ledgers_data=[{
            "ledger_id": "L1",
            "account_name": "Vendor Foods",
            "debit_amount": 25.0,
            "credit_amount": 0.0,
        }],
        run_id=run.id,
    )

    assert pusher.push_reconciliation_results(
        matches_data=[{
            "ledger_id": "L1",
            "bank_id": 1,
            "match_phase": "fuzzy",
            "adjustment_type": "Vendor payment",
            "confidence_score": "Medium",
            "details": "Legacy task result",
        }],
        ignored_data=[],
        audit_data=[],
        run_id=run.id,
    )
    assert not pusher.push_reconciliation_results(
        matches_data=[{"ledger_signature": "Vendor", "bank_signature": "UPI"}],
        ignored_data=[],
        audit_data=[],
    )

    results = db.run(lambda session: (
        session.query(MatchResultModel).filter_by(run_id=run.id).count(),
        session.query(MatchPatternModel).count(),
    ))
    assert results == (1, 0)
    db.dispose()
