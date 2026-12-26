from __future__ import annotations

import re
from typing import Optional
from schema import DeducteeType

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_GSTIN_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

PAN_ENTITY_NAMES = {
    "P": "Individual",
    "H": "HUF",
    "C": "Company",
    "F": "Firm / LLP",
    "A": "Association of Persons",
    "B": "Body of Individuals",
    "T": "Trust",
    "L": "Local Authority",
    "J": "Artificial Juridical Person",
    "G": "Government",
}

_INDIVIDUAL_OR_HUF = {"P", "H"}

_VALID_STATE_CODES = {f"{i:02d}" for i in range(1, 39)} | {"97", "99"}

def _clean(value: Optional[str]) -> str:
    return (value or "").strip().upper().replace(" ", "")


def is_valid_pan(pan: Optional[str]) -> bool:
    p = _clean(pan)
    return bool(_PAN_RE.match(p)) and p[3] in PAN_ENTITY_NAMES


def pan_entity_code(pan: Optional[str]) -> Optional[str]:
    p = _clean(pan)
    return p[3] if is_valid_pan(p) else None


def deductee_type_from_pan(pan: Optional[str]) -> DeducteeType:
    code = pan_entity_code(pan)
    if code is None:
        return DeducteeType.UNKNOWN
    return DeducteeType.INDIVIDUAL_HUF if code in _INDIVIDUAL_OR_HUF else DeducteeType.COMPANY_OTHERS


def gstin_check_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        value = _GSTIN_ALPHABET.index(ch)
        product = value * (1 if i % 2 == 0 else 2)
        total += product // 36 + product % 36
    return _GSTIN_ALPHABET[(36 - total % 36) % 36]


def is_valid_gstin(gstin: Optional[str], *, check_checksum: bool = True) -> bool:
    g = _clean(gstin)
    if not _GSTIN_RE.match(g):
        return False
    if g[:2] not in _VALID_STATE_CODES:
        return False
    if not is_valid_pan(g[2:12]):
        return False
    if check_checksum and gstin_check_char(g[:14]) != g[14]:
        return False
    return True


def pan_from_gstin(gstin: Optional[str], *, require_checksum: bool = True) -> Optional[str]:
    g = _clean(gstin)
    if not is_valid_gstin(g, check_checksum=require_checksum):
        return None
    return g[2:12]


def state_code_from_gstin(gstin: Optional[str]) -> Optional[str]:
    g = _clean(gstin)
    return g[:2] if g[:2] in _VALID_STATE_CODES else None

