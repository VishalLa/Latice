from __future__ import annotations

import re
from typing import Optional
from decimal import Decimal, ROUND_HALF_UP
from datetime import date
from dateutil import parser as dateparser

_CENT = Decimal("0.01")
HEADS = ("igst", "cgst", "sgst", "cess")

# journal entry generators
def _safe(val, default=0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _canonical_taxable_amount(bill: dict) -> Optional[float]:
    """Return the post-discount taxable base, or None when no base is available."""
    taxable = bill.get("taxable_amount")
    if taxable is not None and taxable != "":
        return _safe(taxable)

    subtotal = bill.get("subtotal")
    if subtotal is None or subtotal == "":
        return None
    return round(_safe(subtotal) - _safe(bill.get("discount")), 2)


def _effective_rate(cgst_rate, sgst_rate, igst_rate) -> float:
    """Return the total GST rate as a percentage (e.g. 18.0)."""
    c = _safe(cgst_rate)
    s = _safe(sgst_rate)
    ig = _safe(igst_rate)
    if c and s:
        return round(c + s, 2)
    if ig:
        return ig
    return 0.0


def _is_output(bill: dict) -> bool:
    return str(bill.get("direction", "")).lower() == "output"


def _is_nil_exempt(bill: dict) -> bool:
    """Bill has zero GST — nil-rated, exempt, or non-GST supply."""
    return (
        not _safe(bill.get("cgst_amount"))
        and not _safe(bill.get("sgst_amount"))
        and not _safe(bill.get("igst_amount"))
    )


def _supply_type(bill: dict) -> str:
    """
    'inter'  → IGST transaction (buyer in different state)
    'intra'  → CGST + SGST transaction (buyer in same state)
    """
    if _safe(bill.get("igst_amount")):
        return "inter"
    return "intra"

def _fmt_date(d: Optional[date]) -> str:
    return d.strftime("%d-%m-%Y") if d else ""

def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return Decimal(str(value))

def _parse_date(raw: object) -> Optional[date]:
    """Parse an Indian-style date value, returning None when it is absent or invalid."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, date):
        return raw
    raw_text = str(raw).strip()
    try:
        return date.fromisoformat(raw_text)
    except ValueError:
        pass
    try:
        return dateparser.parse(raw_text, dayfirst=True).date()
    except (ValueError, OverflowError, TypeError):
        return None


def _r2(value) -> float:
    return float(_d(value).quantize(_CENT, rounding=ROUND_HALF_UP))


def zero_heads() -> dict[str, float]:
    return {head: 0.0 for head in HEADS}


def head_values(obj: object, sign: int = 1) -> dict[str, float]:
    get = (lambda head: obj[head]) if isinstance(obj, dict) else (lambda head: getattr(obj, head))
    return {head: _r2(float(get(head) or 0) * sign) for head in HEADS}


def total_heads(amounts: dict) -> float:
    return _r2(sum((_d(amounts.get(head, 0)) for head in HEADS), _d(0)))


def add_heads(*parts: dict[str, float]) -> dict[str, float]:
    return {
        head: _r2(sum((_d(part.get(head, 0)) for part in parts), _d(0)))
        for head in HEADS
    }


def subtract_heads(a: dict[str, float], b: dict[str, float]) -> dict[str, float]:
    return {
        head: _r2(_d(a.get(head, 0)) - _d(b.get(head, 0))) 
        for head in HEADS
    }


def norm_number(number: Optional[str]) -> str:
    runs = re.findall(r"[A-Za-z]+|\d+", str(number or ""))
    return "".join(r.upper() if r.isalpha() else (r.lstrip("0") or "0") for r in runs)
