from importlib import import_module

from .ledger_handler.bank_loader import load_bank_statement
from .ledger_handler.ledger_loader import load_ledger

_BILL_PARSER_EXPORTS = {
    "Block",
    "OCR",
    "get_ocr",
    "get_direction",
    "detect_type",
    "parse_invoice",
    "gstin_checksum_ok",
    "lookup_hsn_by_description",
    "parse_amount",
    "parse_bill_text",
    "parse_date",
    "words_to_number",
}


def __getattr__(name: str):
    if name in _BILL_PARSER_EXPORTS:
        module_name = ".ocr.bills"
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value

__all__ = [
    "Block",
    "OCR",
    "gstin_checksum_ok",
    "lookup_hsn_by_description",
    "parse_amount",
    "parse_bill_text",
    "parse_date",
    "detect_type",
    "get_direction",
    "parse_invoice",
    "words_to_number",
    "get_ocr",
    "load_bank_statement",
    "load_ledger",
]
