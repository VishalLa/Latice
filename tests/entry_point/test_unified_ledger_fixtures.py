from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path

from entry_point.ocr.ledger.evaluation import evaluate_csv
from entry_point.ocr.ledger.parsers import _correct_numeric, _money
from entry_point.ocr.ledger.pipeline import run_pipeline


FIXTURES = Path(__file__).parent / "fixtures" / "pdf_documents"
GROUND_TRUTH = FIXTURES / "master_ground_truth.csv"
EXPECTED = {
    "unified_ledger_2025-07-01_to_2025-09-15.pdf": (131, "2025-07-01", "2025-09-15"),
    "unified_ledger_2025-09-01_to_2025-10-31.pdf": (99, "2025-09-01", "2025-10-31"),
}


def _read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def test_unified_ledger_fixtures_parse_and_evaluate(tmp_path: Path) -> None:
    with GROUND_TRUTH.open(encoding="utf-8", newline="") as file:
        truth_rows = list(csv.DictReader(file))

    for filename, (row_count, first_date, last_date) in EXPECTED.items():
        source = FIXTURES / filename
        output = tmp_path / source.stem
        result = run_pipeline(str(source), str(output), mode="none", dry_run=True)
        document = result["documents"][0]
        assert document.row_count == row_count
        assert not document.quarantined
        assert document.warnings == []

        rows = _read_rows(document.csv_path)
        assert rows[0]["transaction_date"] == first_date
        assert rows[-1]["transaction_date"] == last_date
        assert rows[0]["ledger_id"] in {"LGR-A-00001", "LGR-B-00001"}
        assert rows[0]["reference_id"].isdigit()
        assert rows[0]["bank_name"] == "AXIS"
        assert rows[0]["account_number"] == "917010012345678"
        assert rows[0]["holder"] == "Priya Sharma"

        metadata = json.loads(document.metadata_path.read_text(encoding="utf-8"))
        assert metadata["balance_failures"] == 0
        assert metadata["balance_checks"] == row_count - 2
        assert all(row["bank_name"] and row["account_number"] and row["holder"] for row in rows)

        source_name = source.name.casefold()
        expected_rows = [
            row for row in truth_rows if source_name in row["appears_in_files"].casefold()
        ]
        assert len(expected_rows) == row_count
        for field, truth_field in (("debit_amount", "debit"), ("credit_amount", "credit")):
            expected_total = sum(Decimal(row[truth_field]) for row in expected_rows)
            parsed_total = sum(Decimal(row[field]) for row in rows)
            assert parsed_total == expected_total

        metrics = evaluate_csv(document.csv_path, GROUND_TRUTH)
        assert metrics["target_accuracy"] == 0.99
        assert metrics["target_met"] is True
        for field in ("amounts", "dates", "txn_ids"):
            assert metrics["splits"]["all"][field]["accuracy"] == 1.0


def test_category_text_cannot_become_numeric_amount() -> None:
    warnings: list[str] = []
    corrected = _correct_numeric(
        "Shopping", row_number=1, field_name="debit", warnings=warnings
    )
    assert corrected == "Shopping"
    assert warnings == []
    assert _money("Shopping", row_number=1, field_name="debit", warnings=warnings) == Decimal("0.00")
    assert not any("corrected OCR characters" in warning for warning in warnings)

