from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from .utils.gst_states import STATE_NAMES
from .utils.identity import PAN_ENTITY_NAMES, is_valid_gstin, is_valid_pan, pan_from_gstin, state_code_from_gstin


_TAN_RE = re.compile(r"^[A-Z]{4}[0-9]{5}[A-Z]$")

REGISTRATION_TYPES = ("regular", "composition", "unregistered")
FILING_FREQUENCIES = ("monthly", "quarterly")          # quarterly = QRMP scheme

_BOOL_FIELDS = ("aato_over_5cr", "buyer_turnover_over_10cr", "tax_audit_liable", "is_default")
_TEXT_FIELDS = {"legal_name": 255, "trade_name": 255}
_ALLOWED = set(_TEXT_FIELDS) | set(_BOOL_FIELDS) | {"gstin", "pan", "tan", "state_code", "registration_type", "filing_frequency"}


@dataclass
class ProfileValidation:
    clean: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors
    
    
def _s(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def clean_profile(data: dict, *, partial: bool = False) -> ProfileValidation:
    out = ProfileValidation()
    data = data or {}

    unknown = sorted(set(data) - _ALLOWED)
    if unknown:
        out.errors.append(f"Unknown field(s): {', '.join(unknown)}.")

    clean = out.clean

    for name, limit in _TEXT_FIELDS.items():
        if name in data:
            value = _s(data[name])
            if len(value) > limit:
                out.errors.append(f"{name} must be at most {limit} characters.")
            clean[name] = value or None
            
    if not partial and not clean.get("legal_name"):
        out.errors.append("legal_name is required.")
    if partial and "legal_name" in data and not clean.get("legal_name"):
        out.errors.append("legal_name cannot be blank.")

    for name in _BOOL_FIELDS:
        if name in data:
            if not isinstance(data[name], bool):
                out.errors.append(f"{name} must be true or false.")
            else:
                clean[name] = data[name]

    gstin = _s(data.get("gstin")).upper().replace(" ", "") if "gstin" in data else None
    if gstin is not None:
        if gstin == "":
            clean["gstin"] = None
        elif not is_valid_gstin(gstin, check_checksum=False):
            out.errors.append("gstin is not a valid GSTIN (15 characters: state, PAN, entity, Z, check).")
        else:
            clean["gstin"] = gstin
            if not is_valid_gstin(gstin):
                out.warnings.append(
                    "GSTIN fails its checksum character. It was accepted because the checksum check "
                    "has been validated on few real GSTINs — please re-check it against your certificate."
                )

    pan = _s(data.get("pan")).upper() if "pan" in data else None
    if pan is not None:
        if pan == "":
            clean["pan"] = None
        elif not is_valid_pan(pan):
            out.errors.append("pan is not a valid PAN (format AAAAA9999A).")
        else:
            clean["pan"] = pan

    derived_pan = pan_from_gstin(clean["gstin"], require_checksum=False) if clean.get("gstin") else None
    if derived_pan:
        if clean.get("pan") and clean["pan"] != derived_pan:
            out.errors.append(f"pan {clean['pan']} does not match the PAN inside the GSTIN ({derived_pan}).")
        elif not clean.get("pan") and ("gstin" in data):
            clean["pan"] = derived_pan

    if "tan" in data:
        tan = _s(data["tan"]).upper()
        if tan == "":
            clean["tan"] = None
        elif not _TAN_RE.match(tan):
            out.errors.append("tan is not a valid TAN (format AAAA99999A).")
        else:
            clean["tan"] = tan

    if "state_code" in data:
        code = _s(data["state_code"])
        if code == "":
            clean["state_code"] = None
        elif code not in STATE_NAMES:
            out.errors.append(f"state_code {code!r} is not a GST state code.")
        else:
            clean["state_code"] = code
            
    gstin_state = state_code_from_gstin(clean.get("gstin")) if clean.get("gstin") else None
    if gstin_state:
        if clean.get("state_code") and clean["state_code"] != gstin_state:
            out.errors.append(f"state_code {clean['state_code']} does not match the GSTIN's state ({gstin_state}).")
        elif not clean.get("state_code") and ("gstin" in data):
            clean["state_code"] = gstin_state

    if "registration_type" in data:
        reg = _s(data["registration_type"]).lower()
        if reg not in REGISTRATION_TYPES:
            out.errors.append(f"registration_type must be one of: {', '.join(REGISTRATION_TYPES)}.")
        else:
            clean["registration_type"] = reg
            
    if "filing_frequency" in data:
        freq = _s(data["filing_frequency"]).lower()
        if freq not in FILING_FREQUENCIES:
            out.errors.append(f"filing_frequency must be one of: {', '.join(FILING_FREQUENCIES)}.")
        else:
            clean["filing_frequency"] = freq

    if not partial:
        clean.setdefault("filing_frequency", "monthly")
        if not clean.get("registration_type"):
            clean["registration_type"] = "regular" if clean.get("gstin") else "unregistered"
        if clean["registration_type"] in ("regular", "composition") and not clean.get("gstin"):
            out.errors.append(f"A {clean['registration_type']} registration needs a gstin.")
        if clean["registration_type"] == "unregistered" and clean.get("gstin"):
            out.errors.append("registration_type 'unregistered' cannot have a gstin.")
        for name in _BOOL_FIELDS:
            clean.setdefault(name, False)

    return out


def describe_entity(pan: Optional[str]) -> Optional[str]:
    if pan and is_valid_pan(pan):
        return PAN_ENTITY_NAMES.get(pan[3])
    return None

