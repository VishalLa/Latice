from __future__ import annotations

import pytest

from entry_point import (
    get_direction,
    parse_bill_text,
)
from entry_point.ocr.bills import bill_parser
from ledger.journal import JournalBuilder
from service.pipeline.bill import bill_pipeline as run_pipelines
from service.pipeline.bill.bill_pipeline import RunBill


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


def test_parser_keeps_explicit_return_context_separate_from_note_type() -> None:
    credit_note = parse_bill_text("Credit Note\nInvoice No: CN-1\nTotal: INR 118")
    purchase_return = parse_bill_text(
        "Debit Note\nPurchase Return\nInvoice No: DN-1\nTotal: INR 118"
    )

    assert credit_note["document"]["document_type"] == "Credit Note"
    assert credit_note["document"]["return_context"] is None
    assert purchase_return["document"]["return_context"] == "purchase_return"


def test_parser_extracts_original_invoice_number_without_replacing_note_number() -> None:
    parsed = parse_bill_text(
        "Credit Note No: CN-12\n"
        "Original Invoice No: INV-45\n"
        "Date: 05-06-2025\n"
        "Total: INR 118"
    )

    assert parsed["document"]["invoice_number"] == "CN-12"
    assert parsed["document"]["original_invoice_number"] == "INV-45"


def test_parser_derives_net_taxable_and_grand_total_after_discount() -> None:
    result = bill_parser._empty_result()
    result["totals"].update(
        {
            "subtotal": 100.0,
            "discount": 10.0,
            "igst_amount": 16.2,
            "total_tax": 16.2,
        }
    )

    bill_parser._finalise_and_validate(
        result,
        stated={"rates": {}},
        interstate=None,
        text="",
    )

    assert result["totals"]["taxable_amount"] == 90.0
    assert result["totals"]["grand_total"] == 106.2


def test_parser_flags_grand_total_that_does_not_apply_the_stated_discount() -> None:
    result = bill_parser._empty_result()
    result["totals"].update(
        {
            "subtotal": 100.0,
            "discount": 10.0,
            "igst_amount": 16.2,
            "total_tax": 16.2,
            "grand_total": 116.2,
        }
    )

    bill_parser._finalise_and_validate(
        result,
        stated={"rates": {}},
        interstate=None,
        text="",
    )

    assert result["totals"]["taxable_amount"] == 90.0
    assert any("Grand total mismatch" in warning for warning in result["warnings"])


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
    assert bill["_accounting_return_type"] == "sales_return"


def test_normalizer_canonicalizes_nested_bill_fields_and_preserves_audit_data() -> None:
    parsed = {
        "document": {
            "document_type": "Credit Note",
            "invoice_number": "CN-12",
            "invoice_date": "05/06/2025",
            "original_invoice_number": "INV-45",
            "return_type": "sales_return",
            "return_context": "sales_return",
        },
        "seller": {"name": "  Our Business  ", "gstin": " own-gstin "},
        "buyer": {"name": " Customer ", "gstin": " customer-gstin "},
        "items": [{
            "description": "Widget",
            "hsn_code": "1234",
            "quantity": "2",
            "unit": " pcs ",
            "taxable_amount": "100.00",
            "cgst_rate": "2.5",
            "cgst_amount": "2.50",
            "sgst_rate": "2.5",
            "sgst_amount": "2.50",
            "total": "105.00",
        }],
        "totals": {
            "subtotal": "105.00",
            "taxable_amount": "100.00",
            "discount": "5.00",
            "cgst_amount": "2.50",
            "sgst_amount": "2.50",
            "grand_total": "105.00",
        },
        "tax_rates": {"cgst": "2.5", "sgst": "2.5"},
        "direction": "purchase",
        "warnings": ["Review extracted party details."],
    }

    bill = RunBill._normalize_bill_dict(
        parsed,
        fallback_direction="input",
        business_gstin="OWN-GSTIN",
    )

    assert bill["invoice_date"] == "2025-06-05"
    assert bill["original_invoice_number"] == "INV-45"
    assert bill["vendor_name"] == "Our Business"
    assert bill["vendor_gstin"] == "OWN-GSTIN"
    assert bill["buyer_gstin"] == "CUSTOMER-GSTIN"
    assert bill["direction"] == "output"
    assert bill["return_type"] == "credit_note"
    assert bill["_accounting_return_type"] == "sales_return"
    assert bill["taxable_amount"] == 100.0
    assert bill["cgst_rate"] == 2.5
    assert bill["items"][0]["hsn_sac"] == "1234"
    assert bill["items"][0]["amount"] == 100.0
    assert "Review extracted party details." in bill["parser_warnings"]
    assert parsed["document"]["invoice_date"] == "05/06/2025"
    assert parsed["items"][0].get("amount") is None


def _parsed_note(
    document_type: str,
    direction: str,
    return_context: str | None,
) -> dict:
    is_purchase = direction == "input"
    return {
        "document": {
            "document_type": document_type,
            "invoice_number": "NOTE-1",
            "invoice_date": "2026-01-02",
            "return_type": (
                "sales_return" if document_type == "Credit Note" else "purchase_return"
            ),
            "return_context": return_context,
        },
        "seller": {
            "name": "Supplier Ltd" if is_purchase else "Our Business",
            "gstin": "SUPPLIER-GSTIN" if is_purchase else "OUR-GSTIN",
        },
        "buyer": {
            "name": "Our Business" if is_purchase else "Customer",
            "gstin": "OUR-GSTIN" if is_purchase else "CUSTOMER-GSTIN",
        },
        "totals": {
            "taxable_amount": 100.0,
            "igst_amount": 18.0,
            "grand_total": 118.0,
        },
        "direction": "sale" if is_purchase else "purchase",
    }


@pytest.mark.parametrize(
    (
        "document_type",
        "direction",
        "return_context",
        "expected_return_type",
        "expected_accounting_return_type",
        "expected_lines",
        "expected_voucher_type",
    ),
    [
        (
            "Credit Note", "input", None, "credit_note", "purchase_return",
            {("Purchase A/c", "Cr"), ("Input IGST A/c", "Cr"), ("Supplier Ltd A/c", "Dr")},
            "Purchase Return Voucher",
        ),
        (
            "Credit Note", "output", None, "credit_note", "sales_return",
            {("Sales A/c", "Dr"), ("Output IGST A/c", "Dr"), ("Customer A/c", "Cr")},
            "Sales Return Voucher",
        ),
        (
            "Debit Note", "input", None, "debit_note", None,
            {("Purchase A/c", "Dr"), ("Input IGST A/c", "Dr"), ("Supplier Ltd A/c", "Cr")},
            "Purchase Debit Note Voucher",
        ),
        (
            "Debit Note", "output", None, "debit_note", None,
            {("Sales A/c", "Cr"), ("Output IGST A/c", "Cr"), ("Customer A/c", "Dr")},
            "Sales Debit Note Voucher",
        ),
        (
            "Debit Note", "input", "purchase_return", "debit_note", "purchase_return",
            {("Purchase A/c", "Cr"), ("Input IGST A/c", "Cr")},
            "Purchase Return Voucher",
        ),
    ],
)
def test_note_posting_respects_business_role_and_return_context(
    document_type: str,
    direction: str,
    return_context: str | None,
    expected_return_type: str,
    expected_accounting_return_type: str | None,
    expected_lines: set[tuple[str, str]],
    expected_voucher_type: str,
) -> None:
    parsed = _parsed_note(document_type, direction, return_context)
    bill = RunBill._normalize_bill_dict(
        parsed,
        fallback_direction="output" if direction == "input" else "input",
        business_gstin="OUR-GSTIN",
    )
    entry = JournalBuilder(bill=bill).to_journal_entry()

    assert bill["direction"] == direction
    assert bill["return_type"] == expected_return_type
    assert bill["_accounting_return_type"] == expected_accounting_return_type
    assert entry is not None
    assert entry.direction == direction
    assert entry.voucher_type == expected_voucher_type
    assert {(line.account.name, line.dr_cr.value) for line in entry.lines} >= expected_lines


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
