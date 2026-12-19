from __future__ import annotations

import entry_point
from entry_point import (
    Block,
    OCR,
    detect_type,
    get_direction,
    get_ocr,
    gstin_checksum_ok,
    lookup_hsn_by_description,
    parse_amount,
    parse_bill_text,
    parse_date,
    parse_invoice,
    run_bill_extractor,
    words_to_number,
)
from entry_point.ocr.bills._ocr import Block as OCRBlock
from entry_point.ocr.bills.bill_parser import parse_bill_text as bill_parser_parse_bill_text


def test_bill_parser_helpers_are_exported_from_entry_point() -> None:
    assert Block is OCRBlock
    assert parse_bill_text is bill_parser_parse_bill_text
    assert entry_point.Block is Block
    assert entry_point.OCR is OCR
    assert entry_point.detect_type is detect_type
    assert entry_point.get_direction is get_direction
    assert entry_point.parse_invoice is parse_invoice
    assert entry_point.get_ocr is get_ocr
    assert entry_point.parse_bill_text is parse_bill_text
    assert entry_point.parse_amount is parse_amount
    assert entry_point.parse_date is parse_date
    assert entry_point.gstin_checksum_ok is gstin_checksum_ok
    assert entry_point.lookup_hsn_by_description is lookup_hsn_by_description
    assert entry_point.words_to_number is words_to_number
    assert entry_point.run_bill_extractor is run_bill_extractor


def test_legacy_data_extractor_functions_are_not_exported() -> None:
    assert "all_gstins" not in entry_point.__all__
    assert not hasattr(entry_point, "all_gstins")
