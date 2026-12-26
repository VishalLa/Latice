from types import SimpleNamespace
import json

import pytest

from matcher.memory_matcher.memory_backend import InMemoryBackend, JSONFileBackend
from matcher.memory_matcher.memory_matcher import (
    MatchMemory,
    MemoryMatcher,
    _normalize_signature,
)


def test_memory_patterns_normalize_migrate_and_match_across_runs() -> None:
    normalize = _normalize_signature
    first = normalize("UPI/402312345678/ZOMATO/zomato@hdfcbank/Order food")
    second = normalize("UPI/998877665544/ZOMATO/zomato@hdfcbank/Order food")
    assert first == second and first
    assert normalize("Sharma Traders Pvt Ltd") == normalize("TRADERS SHARMA")
    assert normalize("NEFT/N123456789012/ACME CORP/HDFC0001234") == "acme"
    assert normalize("UPI/123456789012") == ""
    assert normalize(None) == normalize("") == ""

    memory = MatchMemory()
    memory.record_match(
        "Zomato Ltd",
        "UPI/402312345678/ZOMATO/zomato@hdfcbank/Order food",
        "fuzzy",
    )
    assert memory.is_recognized(
        "Zomato Ltd",
        "UPI/111122223333/ZOMATO/zomato@hdfcbank/Order food",
    )
    memory.record_match(
        "Zomato Ltd", "UPI/555566667777/ZOMATO/zomato@hdfcbank/Order food", "exact"
    )
    pattern = memory.lookup(
        "Zomato Ltd", "UPI/000000000001/ZOMATO/zomato@hdfcbank/Order food"
    )
    assert pattern.bank_signature == "food order zomato"
    assert pattern.times_seen == 2
    assert len(memory._patterns) == 1
    assert not memory.is_recognized(
        "Zomato Ltd", "UPI/1/SWIGGY/swiggy@icici/Order food"
    )
    assert not memory.is_recognized("Other Vendor", "UPI/1/ZOMATO/zomato@hdfcbank/x")

    backend = InMemoryBackend()
    backend.save(
        {
            "old1": {
                "ledger_signature": "zomato ltd",
                "bank_signature": "upi 402312345678 zomato zomato hdfcbank order food",
                "match_phase": "fuzzy",
                "adjustment_type": None,
                "times_seen": 2,
            },
            "old2": {
                "ledger_signature": "zomato ltd",
                "bank_signature": "upi 999999999999 zomato zomato hdfcbank order food",
                "match_phase": "fuzzy",
                "adjustment_type": None,
                "times_seen": 3,
            },
        }
    )
    migrated = MatchMemory(backend=backend)
    assert len(migrated._patterns) == 1
    assert next(iter(migrated._patterns.values())).times_seen == 5

    memory.save()
    reloaded = MatchMemory(backend=memory.backend)
    assert reloaded.is_recognized(
        "Zomato Ltd", "UPI/42/ZOMATO/z@x/Order food"
    )

    ledger = [
        SimpleNamespace(
            ledger_id="L1", account_name="Zomato Ltd", debit_amount=500.0,
            credit_amount=0.0, transaction_date="2026-01-10",
        )
    ]
    bank = [
        SimpleNamespace(
            row_index=7,
            narration="UPI/777788889999/ZOMATO/zomato@hdfcbank/Order food",
            debit_amount=500.0,
            credit_amount=0.0,
            date="2026-01-11",
        )
    ]
    matches, ledger_left, bank_left = MemoryMatcher(
        ledger, bank, memory, same_side=True, amount_tol=2.0
    ).match()
    assert len(matches) == 1
    assert matches[0]["ledger_id"] == "L1"
    assert matches[0]["bank_id"] == 7
    assert "UPI IDs: zomato@hdfcbank" in matches[0]["details"]
    assert not ledger_left and not bank_left


def test_memory_keeps_single_word_overlap_as_separate_patterns() -> None:
    memory = MatchMemory()
    memory.record_match("Same Account", "UPI ravi kumar", "fuzzy")
    memory.record_match("Same Account", "UPI kumar stores", "exact")

    assert len(memory._patterns) == 2
    assert {pattern.bank_signature for pattern in memory._patterns.values()} == {
        "kumar ravi",
        "kumar stores",
    }


def test_business_profile_names_are_removed_from_bank_signatures() -> None:
    memory = MatchMemory(business_names=["Acme Traders Ltd", "Acme Retail"])
    memory.record_match(
        "Cafe Vendor", "UPI/123456/ACME RETAIL/ABC CAFE", "fuzzy"
    )

    pattern = memory.lookup("Cafe Vendor", "UPI/999999/ABC CAFE")
    assert pattern is not None
    assert pattern.bank_signature == "abc cafe"
    assert not memory.is_recognized("Cafe Vendor", "UPI/123456/ACME RETAIL")


def test_single_sighting_memory_candidate_is_sent_for_review() -> None:
    memory = MatchMemory()
    memory.record_match("Vendor", "UPI vendor foods", "fuzzy")
    ledger = [SimpleNamespace(
        ledger_id="L2", account_name="Vendor", debit_amount=75.0,
        credit_amount=0.0, transaction_date="2026-01-10",
    )]
    bank = [SimpleNamespace(
        row_index=8, narration="UPI vendor foods", debit_amount=75.0,
        credit_amount=0.0, date="2026-01-11",
    )]
    review_queue = []

    matches, ledger_left, bank_left = MemoryMatcher(
        ledger, bank, memory, review_queue=review_queue
    ).match()

    assert not matches
    assert not ledger_left and not bank_left
    assert len(review_queue) == 2
    assert all(
        item["classification"] == "memory_candidate_requires_review"
        for item in review_queue
    )


def test_approval_strengthens_pattern_and_rejection_unlearns_it() -> None:
    memory = MatchMemory()
    memory.record_match("Vendor Foods", "UPI vendor foods", "fuzzy")
    pattern = memory.lookup("Vendor Foods", "UPI vendor foods")
    assert pattern is not None
    assert pattern.times_seen == 1
    assert pattern.confirmed_count == 0

    memory.record_match("Vendor Foods", "UPI vendor foods", "approved")
    assert pattern.times_seen == 2
    assert pattern.confirmed_count == 1
    assert memory.reject_match("Vendor Foods", "UPI vendor foods")
    assert pattern.confirmed_count == 0
    assert pattern.times_seen == 2
    assert pattern.rejected_count == 1
    assert memory.reject_match("Vendor Foods", "UPI vendor foods")
    assert pattern.times_seen == 1
    assert memory.reject_match("Vendor Foods", "UPI vendor foods")
    assert not memory._patterns


def test_ai_suggestions_are_not_learned_before_review() -> None:
    memory = MatchMemory()
    memory.record_match("Vendor Foods", "UPI vendor foods", "ai")
    assert not memory._patterns


def test_memory_keeps_upi_ids_and_explanation_metadata() -> None:
    memory = MatchMemory()
    memory.record_match(
        "Vendor Foods", "UPI/12345/vendor@okaxis/vendor foods", "fuzzy"
    )
    memory.record_match(
        "Vendor Foods", "UPI/67890/vendor@okaxis/vendor foods", "fuzzy"
    )
    pattern = memory.lookup("Vendor Foods", "UPI/vendor@okaxis/vendor foods")
    assert pattern is not None
    assert pattern.upi_ids == ["vendor@okaxis"]
    assert pattern.last_matched_at is not None


def test_json_backend_raises_for_damaged_memory_file(tmp_path) -> None:
    path = tmp_path / "memory.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        JSONFileBackend(str(path)).load()
