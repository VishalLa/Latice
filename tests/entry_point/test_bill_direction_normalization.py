from __future__ import annotations

from entry_point import (
    get_direction,
    parse_bill_text,
)
from entry_point.ocr.bills import bill_parser
from service import run_pipelines
from service.run_pipelines import RunBill


def test_get_direction_uses_provided_gstin_party_match() -> None:
    bill = {
        "seller": {"gstin": "SELLERGSTIN"},
        "buyer": {"gstin": "BUYERGSTIN"},
    }

    assert get_direction(bill, provided_gstin="SELLERGSTIN") == "sale"
    assert get_direction(bill, provided_gstin="BUYERGSTIN") == "purchase"
    assert get_direction(bill, provided_gstin="OTHERGSTIN") is None


def test_get_direction_uses_explicit_direction_and_purchase_order() -> None:
    assert get_direction({"direction": "output"}) == "sale"
    assert get_direction({"direction": "purchase"}) == "purchase"
    assert get_direction({"document": {"document_type": "Purchase Order"}}) == "purchase"


def test_parser_passes_provided_gstin_to_direction_detection(monkeypatch) -> None:
    seen = {}

    def fake_get_direction(_bill, provided_gstin=None):
        seen["gstin"] = provided_gstin
        return "sale"

    monkeypatch.setattr(bill_parser, "get_direction", fake_get_direction)

    result = parse_bill_text(
        "Invoice No: INV-1\nTotal: INR 100",
        provided_gstin="SELLERGSTIN",
    )

    assert seen["gstin"] == "SELLERGSTIN"
    assert result["direction"] == "sale"


def test_normalize_bill_dict_flattens_parser_result_for_ledger() -> None:
    parsed = {
        "document": {
            "document_type": "Invoice",
            "invoice_type": "B2B",
            "invoice_number": "INV-1",
            "invoice_date": "2026-01-02",
            "return_type": "sales_return",
        },
        "seller": {"name": "Seller Ltd", "gstin": "SELLERGSTIN", "pan": "SELLERPAN"},
        "buyer": {"name": "Buyer Ltd", "gstin": "BUYERGSTIN"},
        "items": [
            {
                "description": "Widget",
                "hsn_code": "1234",
                "quantity": 2,
                "unit": "pcs",
                "taxable_amount": 100.0,
                "total": 118.0,
            }
        ],
        "totals": {
            "subtotal": 100.0,
            "taxable_amount": 100.0,
            "cgst_amount": 9.0,
            "sgst_amount": 9.0,
            "grand_total": 118.0,
        },
        "tax_rates": {"cgst": 9.0, "sgst": 9.0},
        "direction": "sale",
        "warnings": [],
    }

    bill = RunBill._normalize_bill_dict(
        parsed,
        fallback_direction="output",
        source_file="invoice.pdf",
    )

    assert bill["invoice_number"] == "INV-1"
    assert bill["invoice_date"] == "2026-01-02"
    assert bill["return_type"] == "credit_note"
    assert bill["vendor_name"] == "Seller Ltd"
    assert bill["vendor_gstin"] == "SELLERGSTIN"
    assert bill["vendor_pan"] == "SELLERPAN"
    assert bill["buyer_name"] == "Buyer Ltd"
    assert bill["taxable_amount"] == 100.0
    assert bill["grand_total"] == 118.0
    assert bill["cgst_rate"] == 9.0
    assert bill["direction"] == "output"
    assert bill["_status"] == "ok"
    assert bill["_source_file"] == "invoice.pdf"
    assert bill["items"][0]["hsn_sac"] == "1234"
    assert bill["items"][0]["amount"] == 100.0


def test_normalize_bill_dict_uses_detected_direction_over_fallback() -> None:
    bill = RunBill._normalize_bill_dict(
        {"direction": "sale", "grand_total": 10.0},
        fallback_direction="input",
    )

    assert bill["direction"] == "output"
    assert bill["_direction"] == "output"


def test_run_ocr_and_extract_passes_gstin_to_parser(monkeypatch) -> None:
    seen = {}

    def fake_run_bill_extractor(file_path, provided_gstin):
        seen["file_path"] = file_path
        seen["gstin"] = provided_gstin
        return {
            "direction": "sale",
            "document": {},
            "totals": {"grand_total": 10.0},
        }

    monkeypatch.setattr(run_pipelines, "run_bill_extractor", fake_run_bill_extractor)
    bill = RunBill._run_ocr_and_extract(
        "invoice.pdf",
        direction="input",
        gstin="SELLERGSTIN",
    )

    assert seen == {"file_path": "invoice.pdf", "gstin": "SELLERGSTIN"}
    assert bill["direction"] == "output"
    assert bill["_direction"] == "output"
