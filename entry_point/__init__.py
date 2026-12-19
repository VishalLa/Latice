from importlib import import_module
from typing import Any, Dict, Optional

from .ledger_handler.bank_loader import load_bank_statement
from .ledger_handler.ledger_loader import load_ledger

_BILL_EXPORT_MODULES = {
    "Block": ".ocr.bills._ocr",
    "OCR": ".ocr.bills._ocr",
    "get_ocr": ".ocr.bills._ocr",
    "get_direction": ".ocr.bills.bill_parser",
    "detect_type": ".ocr.bills.bill_parser",
    "parse_invoice": ".ocr.bills.bill_parser",
    "gstin_checksum_ok": ".ocr.bills.bill_parser",
    "lookup_hsn_by_description": ".ocr.bills.bill_parser",
    "parse_amount": ".ocr.bills.bill_parser",
    "parse_bill_text": ".ocr.bills.bill_parser",
    "parse_date": ".ocr.bills.bill_parser",
    "words_to_number": ".ocr.bills.bill_parser",
}


def __getattr__(name: str):
    module_name = _BILL_EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def run_bill_extractor(
    file_path: str,
    provided_gstin: Optional[str] = None,
) -> Dict[str, Any]:
    ocr = __getattr__("get_ocr")()
    try:
        extracted_text = ocr.extract_text_from_bill(
            file_path=file_path,
            min_confidence=0.3,
            pdf_dpi=250,
            prefer_pdf_text_layer=True,
        )
        return __getattr__("parse_bill_text")(
            raw_text=extracted_text,
            provided_gstin=provided_gstin,
        )
    except Exception as exc:
        raise TypeError("something went while extracting data from ocr") from exc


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
    "run_bill_extractor",
    "load_bank_statement",
    "load_ledger",
]
