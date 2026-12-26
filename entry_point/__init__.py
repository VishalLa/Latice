from typing import Any, Dict, Optional

from .ledger_handler.bank_loader import load_bank_statement
from .ledger_handler.ledger_loader import load_ledger
from .ocr.bills._ocr import Block, get_ocr, OCR
from .ocr.bills.bill_parser import (
    parse_date,
    parse_amount,
    get_direction, 
    gstin_checksum_ok,
    words_to_number,
    parse_bill_text,
    lookup_hsn_by_description
)



def run_bill_extractor(
    file_path: str,
    provided_gstin: Optional[str] = None,
) -> Dict[str, Any]:
    ocr = get_ocr()
    try:
        extracted_text = ocr.extract_text_from_bill(
            file_path=file_path,
            min_confidence=0.3,
            pdf_dpi=250,
            prefer_pdf_text_layer=True,
        )
        return parse_bill_text(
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
    "get_direction",
    "words_to_number",
    "get_ocr",
    "run_bill_extractor",
    "load_bank_statement",
    "load_ledger",
]
