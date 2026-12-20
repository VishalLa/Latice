"""Build GSTR-1 outward-supply tables from normalized invoice dictionaries.

The builder classifies sales documents into the relevant return tables,
normalizes tax and place-of-supply data, aggregates HSN summaries, and returns
reconciliation details and warnings alongside the table data.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Dict, Tuple, List

from ..utils.helper import (
    _d,
    _r2,
    _safe,
    _canonical_taxable_amount,
    _effective_rate, 
    _is_output,
    _fmt_date,
    _parse_date,
    _CENT
)
from ..utils.gst_states import normalize_pos, pos_display, state_code_from_gstin
from ..utils.identity import is_valid_gstin


_B2CL_LIMIT_OLD = 250_000.0
_B2CL_LIMIT_NEW = 100_000.0
_B2CL_CHANGE_DATE = date(2024, 8, 1)

_GST_2_0_DATE = date(2025, 9, 22)
_SPECIAL_RATES = {0.1, 0.25, 1.0, 1.5, 3.0, 7.5}       
_RATES_BEFORE = {0.0, 5.0, 12.0, 18.0, 28.0}
_RATES_AFTER = {0.0, 5.0, 18.0, 40.0}

_UQC_SYNONYMS: Dict[str, str] = {
    "nos": "NOS", "no": "NOS", "number": "NOS", "numbers": "NOS", "each": "NOS", "ea": "NOS",
    "pcs": "PCS", "pc": "PCS", "piece": "PCS", "pieces": "PCS",
    "kg": "KGS", "kgs": "KGS", "kilogram": "KGS", "kilograms": "KGS",
    "g": "GMS", "gm": "GMS", "gms": "GMS", "gram": "GMS", "grams": "GMS",
    "l": "LTR", "ltr": "LTR", "ltrs": "LTR", "litre": "LTR", "liter": "LTR", "litres": "LTR",
    "ml": "MLT", "mlt": "MLT",
    "m": "MTR", "mtr": "MTR", "mtrs": "MTR", "meter": "MTR", "metre": "MTR", "meters": "MTR",
    "box": "BOX", "boxes": "BOX", "set": "SET", "sets": "SET", "pair": "PRS", "pairs": "PRS",
    "dozen": "DOZ", "doz": "DOZ", "pack": "PAC", "packs": "PAC", "bag": "BAG", "bags": "BAG",
    "btl": "BTL", "bottle": "BTL", "bottles": "BTL", "ctn": "CTN", "carton": "CTN",
    "ton": "TON", "tons": "TON", "tonne": "TON", "tonnes": "TON", "qtl": "QTL", "quintal": "QTL",
    "sqm": "SQM", "sqft": "SQF", "sqf": "SQF", "roll": "ROL", "rolls": "ROL",
    "unit": "UNT", "units": "UNT", "unt": "UNT", "bundle": "BDL", "bdl": "BDL",
    "can": "CAN", "cans": "CAN", "tube": "TUB", "tubes": "TUB", "tab": "TBS", "tablets": "TBS",
    "yds": "YDS", "yard": "YDS", "yards": "YDS", "thousand": "THD",
}

_UQC_VALID = set(_UQC_SYNONYMS.values()) | {"OTH", "NA", "BAL", "BKL", "BOU", "BUN", "CBM", "CCM", "CMS", "DRM", "GGK", "GRS", "GYD", "KLR", "KME", "MTS", "SQY", "TGM", "UGS"}

    
def b2cl_limit_on(d: Optional[date]) -> float:
    """Return the B2C-large invoice threshold applicable on a supply date."""
    if d is not None and d < _B2CL_CHANGE_DATE:
        return _B2CL_LIMIT_OLD
    return _B2CL_LIMIT_NEW

def plausible_rates_on(d: Optional[date]) -> set[float]:
    """Return GST rate slabs considered plausible for a date."""
    slabs = _RATES_BEFORE if (d is not None and d < _GST_2_0_DATE) else _RATES_AFTER
    return slabs | _SPECIAL_RATES

def _snap_rate(rate: float, d: Optional[date]) -> float:
    best = min(plausible_rates_on(d), key=lambda s: abs(s - rate))
    return best if abs(best - rate) <= 0.35 else round(rate, 2)

def to_uqc(unit: Optional[str], hsn: str) -> str:
    """Normalize an invoice unit to a GST quantity code."""
    if hsn.startswith("99"):
        return "NA"
    u = (unit or "").strip().lower().rstrip(".")
    if not u: 
        return "NOS"
    if u.upper() is _UQC_VALID:
        return u.upper()
    return _UQC_SYNONYMS.get(u, "OTH")

def _clean_hsn(raw) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits if digits else "UNKNOWN"

def _series_split(number: str) -> Tuple[str, Optional[int]]:
    m = re.match(r"^(.*?)(\d+)$", number)
    if not m:
        return number, None
    return m.group(1), int(m.group(2))

class GSTR1Builder:
    """Aggregate normalized sales bills into GSTR-1 tables.

    ``bills`` should contain normalized invoice dictionaries, including a
    direction, invoice date, party GSTIN/place of supply, taxable value, tax
    amounts, and optional item/HSN details. The result includes B2B, B2C,
    credit/debit-note, nil-rated, HSN, and reconciliation data where available.

    ``supplier_gstin`` overrides supplier identification inferred from bills.
    ``turnover_over_5cr`` selects the applicable HSN-summary detail level.
    """

    def __init__(
        self,
        bills: List[dict],
        supplier_gstin: Optional[str] = None,
        turnover_over_5cr: bool = False
    ) -> None:
        """Prepare bills and supplier settings for one GSTR-1 build."""
        self.bills = bills
        self.supplier_gstin = (supplier_gstin or "").strip().upper() or None
        self.turnover_over_5cr = turnover_over_5cr
        self.min_hsn_digits = 6 if turnover_over_5cr else 4


    def _supplier_state(self, warnings: List[str]) -> Optional[str]:
        if self.supplier_gstin:
            return state_code_from_gstin(self.supplier_gstin)
        
        counts: Dict[str, int] = defaultdict(int)
        for b in self.bills:
            if _is_output(b):
                g = (b.get("vendor_gstin") or "").strip().upper()
                if is_valid_gstin(g, check_checksum=False):
                    counts[g[:2]] += 1
                    
        if counts:
            return max(counts, key=lambda k: counts[k])
        
        warnings.append(
            "Supplier GSTIN is not known (pass supplier_gstin=...): intra- vs inter-state "
            "supplies and the place of supply of retail sales cannot be verified."
        )
        return None
    
    @staticmethod
    def _state_from_gstin(gstin: Optional[str]) -> str:
        return pos_display(state_code_from_gstin(gstin))
    
    
    def _prepare(
        self,
        idx: int,
        bill: dict,
        own_state: Optional[str],
        warnings: List[str]
    ) -> dict:
        inv_no  = str(bill.get("invoice_number") or "").strip()
        when    = _parse_date(bill.get("invoice_date"))
        ref     = inv_no or f"bill #{idx + 1}"
        ret     = str(bill.get("return_type") or "").lower()
        kind    = "credit" if ret == "credit_note" else "debit" if ret == "debit_note" else "invoice"
        cgst    = _r2(abs(_safe(bill.get("cgst_amount"))))
        sgst    = _r2(abs(_safe(bill.get("sgst_amount"))))
        igst    = _r2(abs(_safe(bill.get("igst_amount"))))
        cess    = _r2(abs(_safe(bill.get("cess_amount"))))
        grand   = _r2(abs(_safe(bill.get("grand_total"))))
        taxable_value = _canonical_taxable_amount(bill)
        taxable = _r2(abs(_safe(taxable_value)))
        
        tax = cgst + sgst + igst
        if taxable_value is None and grand > 0:
            taxable = _r2(max(grand - tax - cess, 0.0))
        if grand <= 0:
            grand = _r2(taxable + tax + cess)
            
        rate = _effective_rate(
            cgst_rate=bill.get("cgst_rate"),
            sgst_rate=bill.get("sgst_rate"),
            igst_rate=bill.get("igst_rate")
        )
        if rate == 0 and tax > 0 and taxable > 0:
            rate = _snap_rate(tax / taxable * 100, when)
            
        raw_gstin = (bill.get("buyer_gstin") or "").strip().upper().replace(" ", "")
        registered = bool(raw_gstin)
        gstin_structure_ok = is_valid_gstin(gstin=raw_gstin, check_checksum=False) if registered else True
        if registered and gstin_structure_ok and not is_valid_gstin(raw_gstin):
            warnings.append(
                f"{ref}: buyer GSTIN {raw_gstin} fails its checksum (possible OCR misread) — "
                f"verify before uploading."
            )
            
        is_nil = tax == 0 and cess == 0
        supply = "inter" if igst > 0 else "intra"
        pos = normalize_pos(bill.get("place_of_supply"))
        if pos is None and registered and gstin_structure_ok:
            pos = state_code_from_gstin(raw_gstin)
        if pos is None and not registered and own_state and supply == "intra":
            pos = own_state
        
        if is_nil and pos and own_state:
            supply = "inter" if pos != own_state else "intra"
            
        if own_state and pos:
            if supply == "inter" and igst > 0 and pos == own_state:
                warnings.append(
                    f"{ref}: IGST charged but place of supply ({pos_display(pos)}) is the supplier's "
                    f"own state — check the tax type."
                )
            elif supply == "intra" and (cgst > 0 or sgst > 0) and pos != own_state:
                warnings.append(
                    f"{ref}: CGST+SGST charged but place of supply is {pos_display(pos)}, outside "
                    f"the supplier's state — check the tax type."
                )
                
        if not is_nil and rate:
            if rate not in plausible_rates_on(when):
                warnings.append(
                    f"{ref}: GST rate {rate:g}% is not a standard slab for an invoice dated "
                    f"{_fmt_date(when) or 'unknown date'} — possible OCR error or multi-rate invoice."
                )
            expected = taxable * rate / 100
            if abs(expected - tax) > max(1.0, 0.01 * expected):
                warnings.append(
                    f"{ref}: tax ₹{tax:,.2f} does not match taxable ₹{taxable:,.2f} x {rate:g}% "
                    f"(₹{expected:,.2f}) — multi-rate invoice or extraction error."
                )
                
        return {
            "idx"         : idx, 
            "ref"         : ref, 
            "inv_no"      : inv_no, 
            "date"        : when, 
            "date_str"    : _fmt_date(when),
            "kind"        : kind, 
            "sign"        : -1 if kind == "credit" else 1,
            "buyer_gstin" : raw_gstin, 
            "gstin_ok"    : gstin_structure_ok, 
            "registered"  : registered,
            "buyer_name"  : bill.get("buyer_name") or "",
            "taxable"     : taxable, 
            "cgst"        : cgst, 
            "sgst"        : sgst, 
            "igst"        : igst, 
            "cess"        : cess,
            "grand"       : grand, 
            "rate"        : rate, 
            "supply"      : supply, 
            "pos"         : pos, 
            "nil"         : is_nil,
            "nil_category": str(bill.get("nil_category", "nil")).lower(),
            "items"       : bill.get("items") or [], 
            "hsn"         : bill.get("hsn_sac"),
            "orig_inv"    : str(bill.get("original_invoice_number") or "").strip(),
        }
        
        
    @staticmethod
    def _tax_cols(doc: dict) -> dict:
        return {
            "taxable_value": _r2(doc["taxable"]), 
            "cgst": _r2(doc["cgst"]),
            "sgst": _r2(doc["sgst"]), 
            "igst": _r2(doc["igst"]), 
            "cess": _r2(doc["cess"]),
        }
        

    def _b2b_row(self, doc: dict) -> dict:
        return {
            "receiver_gstin" : doc["buyer_gstin"], 
            "receiver_name"  : doc["buyer_name"],
            "invoice_number" : doc["inv_no"], 
            "invoice_date"   : doc["date_str"],
            "invoice_value"  : _r2(doc["grand"]),
            "place_of_supply": pos_display(doc["pos"]), 
            "pos_code"       : doc["pos"],
            "supply_type"    : doc["supply"],
            "gst_rate"       : doc["rate"],
            "row_type"       : "Regular", 
            "inv_type"       : "R", 
            "rchrg"          : "N",
            **self._tax_cols(doc),
        }
        
    def _b2cl_row(self, doc: dict) -> dict:
        return {
            "invoice_number" : doc["inv_no"], 
            "invoice_date"   : doc["date_str"],
            "invoice_value"  : _r2(doc["grand"]),
            "place_of_supply": pos_display(doc["pos"]), 
            "pos_code"       : doc["pos"],
            "gst_rate"       : doc["rate"], 
            "invoice_count"  : 1,
            **self._tax_cols(doc),
        }
        
    def _note_row(self, doc: dict) -> dict:
        return {
            "receiver_gstin" : doc["buyer_gstin"], 
            "receiver_name"  : doc["buyer_name"],
            "note_type"      : "C" if doc["kind"] == "credit" else "D",
            "note_number"    : doc["inv_no"], 
            "note_date"      : doc["date_str"],
            "note_value"     : _r2(doc["grand"]),
            "original_invoice_number": doc["orig_inv"],
            "place_of_supply" : pos_display(doc["pos"]), 
            "pos_code"        : doc["pos"],
            "gst_rate"        : doc["rate"], 
            "supply_type"     : doc["supply"],
            "rchrg"           : "N", 
            "inv_type"        : "R",
            **self._tax_cols(doc),
        }
        
    
    @staticmethod
    def _nil_table(nil_docs: List[dict]) -> dict:
        cats = ("nil", "exempt", "non_gst")
        by_supply: Dict[str, Dict[str, Decimal]] = {
            s: {c: Decimal("0") for c in cats} for s in ("INTRB2B", "INTRB2C", "INTRAB2B", "INTRAB2C")
        }
        b2b: Dict[str, Decimal] = {c: Decimal("0") for c in cats}
        b2c: Dict[str, Decimal] = {c: Decimal("0") for c in cats}
        
        for d in nil_docs:
            cat = d["nil_category"] if d ["nil_category"] in cats else "nil"
            amount = _d(d["taxable"] ) * d["sign"]
            cls = "B2B" if d["registered"] else "B2C"
            key = ("INTR" if d["supply"] == "inter" else "INTRA") + cls
            by_supply[key][cat] += amount
            (b2b if d["registered"] else b2c)[cat] += amount
            
        def _tot(c: str) -> float:
            return _r2(b2b[c] + b2c[c])
        
        return {
            "nil_rated_b2b" : _r2(b2b["nil"]), 
            "nil_rated_b2c" : _r2(b2c["nil"]),
            "exempt_b2b"    : _r2(b2b["exempt"]), 
            "exempt_b2c"    : _r2(b2c["exempt"]),
            "non_gst_b2b"   : _r2(b2b["non_gst"]), 
            "non_gst_b2c"   : _r2(b2c["non_gst"]),
            "total_nil"     : _tot("nil"), 
            "total_exempt"  : _tot("exempt"), 
            "total_non_gst" : _tot("non_gst"),
            "by_supply": {
                k: {
                    "nil_amt"  : _r2(v["nil"]), 
                    "expt_amt" : _r2(v["exempt"]), 
                    "ngsup_amt": _r2(v["non_gst"]),
                } for k, v in by_supply.items()
            },
        }
        
        
    def _hsn_tables(
        self,
        docs: List[dict],
        warnings: List[str]
    ) -> Tuple[List[dict], List[dict], List[dict]]:
        def zero() -> dict:
            return {
                "description": "", 
                "qty"    : Decimal("0"), 
                "value"  : Decimal("0"), 
                "taxable": Decimal("0"),
                "cgst": Decimal("0"), 
                "sgst": Decimal("0"), 
                "igst": Decimal("0"), 
                "cess": Decimal("0"),
            }
            
        split: Dict[tuple, dict] = defaultdict(zero)
        merged: Dict[tuple, dict] = defaultdict(zero)
        problems: set[str] = set()

        def _optional_decimal(value) -> Optional[Decimal]:
            if value is None or value == "":
                return None
            return _d(_safe(value))

        def _allocate(
            total: Decimal,
            fixed: List[Optional[Decimal]],
            weights: List[Decimal],
            ref: str,
            label: str,
        ) -> List[Decimal]:
            result = [value for value in fixed]
            remaining = [index for index, value in enumerate(result) if value is None]
            fixed_total = sum(
                (value for value in result if value is not None), Decimal("0")
            )
            if not remaining:
                if abs(fixed_total - total) > _CENT:
                    warnings.append(
                        f"{ref}: item-level {label} totals differ from the invoice total."
                    )
                return [value or Decimal("0") for value in result]

            residual = total - fixed_total
            if residual < 0:
                warnings.append(
                    f"{ref}: item-level {label} exceed the invoice total; "
                    "unreported item amounts were left at zero."
                )
                residual = Decimal("0")

            weight_total = sum((weights[index] for index in remaining), Decimal("0"))
            left = residual
            for position, index in enumerate(remaining):
                if position == len(remaining) - 1:
                    allocated = left
                elif weight_total > 0:
                    allocated = (residual * weights[index] / weight_total).quantize(
                        _CENT, rounding=ROUND_HALF_UP
                    )
                else:
                    allocated = (residual / len(remaining)).quantize(
                        _CENT, rounding=ROUND_HALF_UP
                    )
                result[index] = allocated
                left -= allocated
            return [value or Decimal("0") for value in result]

        def _item_rate(item: dict) -> Optional[Decimal]:
            rates = {
                head: _optional_decimal(item.get(f"{head}_rate"))
                for head in ("cgst", "sgst", "igst", "cess")
            }
            if any(value is not None for value in rates.values()):
                cgst = rates["cgst"] or Decimal("0")
                sgst = rates["sgst"] or Decimal("0")
                igst = rates["igst"] or Decimal("0")
                return igst if igst else cgst + sgst

            generic = _optional_decimal(
                item.get("gst_rate", item.get("tax_rate"))
            )
            return generic
        
        for d in docs:
            sign = Decimal(d["sign"])
            cls = "b2b" if d["registered"] else "b2c"
            items = d["items"]
            if not items:
                items = [{
                    "hsn_sac": d["hsn"],
                    "unit": None,
                    "quantity": 0,
                    "description": "",
                }]

            bases = [
                _optional_decimal(item.get("taxable_amount"))
                for item in items
            ]
            weights = [
                _optional_decimal(item.get("amount"))
                or _optional_decimal(item.get("taxable_amount"))
                or _optional_decimal(item.get("total"))
                or Decimal("0")
                for item in items
            ]
            allocated_taxable = _allocate(
                _d(d["taxable"]),
                bases,
                weights,
                d["ref"],
                "taxable values",
            )

            component_totals = {
                head: _d(d[head]) for head in ("cgst", "sgst", "igst", "cess")
            }
            allocated_taxes = {}
            for head, total in component_totals.items():
                fixed = []
                for item, taxable_value in zip(items, allocated_taxable):
                    amount = _optional_decimal(item.get(f"{head}_amount"))
                    if amount is None:
                        rate = _optional_decimal(item.get(f"{head}_rate"))
                        if rate is None:
                            generic_rate = _optional_decimal(
                                item.get("gst_rate", item.get("tax_rate"))
                            )
                            if generic_rate is not None:
                                if head == "igst":
                                    rate = generic_rate if d["supply"] == "inter" else Decimal("0")
                                elif head in {"cgst", "sgst"}:
                                    rate = generic_rate / 2 if d["supply"] == "intra" else Decimal("0")
                        if rate is not None:
                            amount = (
                                taxable_value * rate / Decimal("100")
                            ).quantize(_CENT, rounding=ROUND_HALF_UP)
                    fixed.append(amount)
                allocated_taxes[head] = _allocate(
                    total,
                    fixed,
                    allocated_taxable,
                    d["ref"],
                    f"{head.upper()} amounts",
                )

            allocated_values = _allocate(
                _d(d["grand"]),
                [_optional_decimal(item.get("total")) for item in items],
                weights,
                d["ref"],
                "line values",
            )

            for index, item in enumerate(items):
                rate = _item_rate(item)
                item_tax = sum(
                    (allocated_taxes[head][index] for head in allocated_taxes),
                    Decimal("0"),
                )
                taxable_value = allocated_taxable[index]
                if rate is None and taxable_value > 0 and item_tax > 0:
                    rate = _d(_snap_rate(
                        float(item_tax / taxable_value * Decimal("100")),
                        d["date"],
                    ))
                if rate is None:
                    rate = _d(d["rate"])

                alloc = {
                    "taxable": taxable_value,
                    "cgst": allocated_taxes["cgst"][index],
                    "sgst": allocated_taxes["sgst"][index],
                    "igst": allocated_taxes["igst"][index],
                    "cess": allocated_taxes["cess"][index],
                    "value": allocated_values[index],
                }
                hsn = _clean_hsn(item.get("hsn_sac") or d["hsn"])
                if hsn == "UNKNOWN":
                    problems.add("missing")
                elif len(hsn) < self.min_hsn_digits:
                    problems.add(f"short:{hsn}")
                uqc = to_uqc(item.get("unit"), hsn)
                qty = Decimal("0") if uqc == "NA" else _d(
                    _safe(item.get("quantity"), default=1.0 if d["items"] else 0.0)
                )
                
                for bucket in (
                    split[(cls, hsn, uqc, float(rate))],
                    merged[(hsn, uqc, float(rate))],
                ):
                    bucket["description"] = bucket["description"] or str(item.get("description") or "")
                    bucket["qty"] += qty * sign
                    for k, v in alloc.items():
                        bucket[k] += v * sign
                        
        if "missing" in problems:
            warnings.append(
                "Some outward supply items have no HSN/SAC code. They are grouped under 'UNKNOWN' in the "
                "HSN summary (Table 12) and cannot be uploaded; add the codes to the invoices."
            )
        for p in sorted(x for x in problems if x.startswith("short:")):
            warnings.append(
                f"HSN {p[6:]} has fewer than {self.min_hsn_digits} digits, the minimum for "
                f"{'turnover above' if self.turnover_over_5cr else 'turnover up to'} ₹5 crore."
            )
            
        def _rows(src: dict, with_class: bool) -> List[dict]:
            out = []
            for key in sorted(src, key=lambda k: tuple(str(x) for x in k)):
                g = src[key]
                cls, hsn, uqc, rate = key if with_class else (None, *key)
                row = {
                    "hsn_sac"       : hsn, 
                    "description"   : g["description"], 
                    "uom"           : uqc, 
                    "uqc"           : uqc,
                    "gst_rate"      : rate, 
                    "total_quantity": round(float(g["qty"]), 3),
                    "total_value"   : _r2(g["value"]), 
                    "taxable_value" : _r2(g["taxable"]),
                    "cgst": _r2(g["cgst"]), 
                    "sgst": _r2(g["sgst"]),
                    "igst": _r2(g["igst"]),
                    "cess": _r2(g["cess"]),
                }
                if with_class:
                    row["supply_class"] = cls
                out.append(row)
            return out
        
        rows_split = _rows(split, True)
        return (
            _rows(merged, False),
            [r for r in rows_split if r["supply_class"] == "b2b"],
            [r for r in rows_split if r["supply_class"] == "b2c"],
        )
        
    
    @staticmethod
    def _documents_issued(
        docs: List[dict], 
        warnings: List[str]
    ) -> List[dict]:
        labels = {
            "invoice": "Invoices for outward supply", 
            "credit": "Credit Note", 
            "debit": "Debit Note"
        }
        series: Dict[tuple, List[Tuple[int, str]]] = defaultdict(list)
        loose: Dict[str, list[str]] = defaultdict(list)
        
        for d in docs:
            if not d["inv_no"]:
                continue
            prefix, num = _series_split(d["inv_no"])
            if num is None:
                loose[d["kind"]].append(d["inv_no"])
            else:
                series[(d["kind"], prefix)].append((num, d["inv_no"]))
                
        rows: List[dict] = []
        for (kind, prefix), entries in sorted(series.items()):
            entries = sorted(set(entries))
            nums = [n for n, _ in entries]
            lo, hi = nums[0], nums[-1]
            missing = sorted(set(range(lo, hi + 1)) - set(nums))
            rows.append({
                "doc_type"       : labels[kind], 
                "series"         : prefix, 
                "from"           : entries[0][1], 
                "to"             : entries[-1][1],
                "total_number"   : hi - lo + 1, 
                "documents_found": len(nums),
                "cancelled"      : 0, 
                "net_issued"     : len(nums),
                "missing_numbers": missing[:50],
            })
            if missing:
                warnings.append(
                    f"{labels[kind]} series '{prefix}' ({entries[0][1]} to {entries[-1][1]}) has "
                    f"{len(missing)} number(s) with no document — report them as cancelled in Table 13 "
                    f"or locate the missing invoices."
                )
        
        for kind, numbers in loose.items():
            for number in sorted(set(numbers)):
                rows.append({
                    "doc_type"       : labels[kind], 
                    "series"         : number, 
                    "from"           : number, 
                    "to"             : number,
                    "total_number"   : 1, 
                    "documents_found": 1, 
                    "cancelled"      : 0, 
                    "net_issued"     : 1,
                    "missing_numbers": [],
                })
        return rows
    
    
    @staticmethod
    def compute_totals(tables: dict) -> dict:
        """Calculate return totals from already grouped GSTR-1 tables."""
        def _sum(rows, key, signed=False) -> Decimal:
            total = Decimal("0")
            for r in rows or []:
                v = _d(r.get(key) or 0)
                if signed and str(r.get("note_type", "")).upper() == "C":
                    v = -v
                total += v
            return total
        
        b2b  = tables.get("b2b") or []
        b2cl = tables.get("b2c_large") or []
        b2cs = tables.get("b2c_small") or []
        cdnr = tables.get("cdn_registered") or []
        cdnur = tables.get("cdn_unregistered") or []
        nil  = tables.get("nil_rated") or {}
        
        keys = ("taxable_value", "cgst", "sgst", "igst", "cess")
        totals: dict = {"b2b_invoice_count": len(b2b)}
        grand = {k: Decimal("0") for k in keys}
        
        for name, rows in (("b2b", b2b), ("b2c_large", b2cl), ("b2c_small", b2cs)):
            for k in keys:
                grand[k] += _sum(rows, k)
            totals[f"{name}_taxable"] = _r2(_sum(rows, "taxable_value"))
            totals[f"{name}_tax"] = _r2(sum((_sum(rows, k) for k in keys[1:]), Decimal("0")))
            
        for k in keys[1:]:
            totals[f"b2b_{k}"] = _r2(_sum(b2b, k))
        totals["b2c_large_igst"] = _r2(_sum(b2cl, "igst"))
        totals["b2c_small_cgst"] = _r2(_sum(b2cs, "cgst"))
        totals["b2c_small_sgst"] = _r2(_sum(b2cs, "sgst"))
        totals["b2c_small_igst"] = _r2(_sum(b2cs, "igst"))
        
        for name, rows in (("cdnr", cdnr), ("cdnur", cdnur)):
            for k in keys:
                grand[k] += _sum(rows, k, signed=True)
            totals[f"{name}_taxable"] = _r2(_sum(rows, "taxable_value", signed=True))
            totals[f"{name}_tax"] = _r2(sum((_sum(rows, k, signed=True) for k in keys[1:]), Decimal("0")))

        totals["nil_total"] = _r2(
            _d(nil.get("total_nil")) + _d(nil.get("total_exempt")) + _d(nil.get("total_non_gst"))
        )
        totals["total_taxable"] = _r2(grand["taxable_value"])
        totals["total_cgst"] = _r2(grand["cgst"])
        totals["total_sgst"] = _r2(grand["sgst"])
        totals["total_igst"] = _r2(grand["igst"])
        totals["total_cess"] = _r2(grand["cess"])
        totals["total_tax"] = _r2(grand["cgst"] + grand["sgst"] + grand["igst"] + grand["cess"])
        return totals
    
    
    def build(self, period_label: str = "") -> dict:
        """Build and return all GSTR-1 tables for the supplied period label."""
        warnings: List[str] = []
        own_state = self._supplier_state(warnings)
        
        docs: List[dict] = []
        exceptions: List[dict] = []
        seen: Dict[tuple, str] = {}
        
        def _except(doc: dict, reason: str) -> None:
            exceptions.append({
                "document_type": {
                    "invoice": "Invoice", 
                    "credit": "Credit Note", 
                    "debit": "Debit Note"
                }[doc["kind"]],
                "invoice_number": doc["inv_no"], 
                "invoice_date"  : doc["date_str"],
                "buyer_gstin"   : doc["buyer_gstin"], 
                "buyer_name"    : doc["buyer_name"],
                "taxable_value" : _r2(_d(doc["taxable"]) * doc["sign"]),
                "tax": _r2(
                    (_d(doc["cgst"]) + _d(doc["sgst"]) + _d(doc["igst"]) + _d(doc["cess"])) * doc["sign"]
                ),
                "reason": reason,
            })
            
        source_taxable = Decimal("0")
        source_tax = Decimal("0")
        considered: List[dict] = []
        
        
        for idx, bill in enumerate(b for b in self.bills if _is_output(b)):
            doc = self._prepare(idx, bill, own_state, warnings)
            considered.append(doc)
            sign = Decimal(doc["sign"])
            source_taxable += _d(doc["taxable"]) * sign
            source_tax += (_d(doc["cgst"]) + _d(doc["sgst"]) + _d(doc["igst"]) + _d(doc["cess"])) * sign

            if doc["grand"] <= 0 and doc["taxable"] <= 0:
                _except(doc, "Document has no value (extraction failed?).")
                continue
            if doc["registered"] and not doc["gstin_ok"]:
                _except(
                    doc=doc, 
                    reason=f"Buyer GSTIN '{doc['buyer_gstin']}' is not a valid GSTIN — cannot be placed in B2B; correct it, or clear it if the buyer is unregistered."
                )
                continue
            if doc["inv_no"]:
                key = (
                    doc["kind"], 
                    doc["inv_no"].lower(), 
                    doc["date_str"], round(doc["grand"], 2), 
                    doc["buyer_gstin"] or doc["buyer_name"].lower()
                )
                if key in seen:
                    _except(doc, f"Exact duplicate of document '{seen[key]}' — counted once.")
                    continue
                seen[key] = doc["ref"]
            if not doc["nil"] and doc["pos"] is None:
                _except(doc, "Place of supply is missing and cannot be inferred — required to report the supply.")
                continue
            docs.append(doc)
            
        b2b: List[dict] = []
        b2cl: List[dict] = []
        cdnr: List[dict] = []
        cdnur: List[dict] = []
        nil_docs: List[dict] = []
        b2cs_groups: Dict[tuple, dict] = defaultdict(lambda: {
            "taxable": Decimal("0"), 
            "cgst"   : Decimal("0"), 
            "sgst"   : Decimal("0"),
            "igst"   : Decimal("0"), 
            "cess"   : Decimal("0"), 
            "count"  : 0,
        })
        
        for d in docs:
            if d["nil"]:
                nil_docs.append(d)
                continue
            
            if d["registered"]:
                if d["kind"] == "invoice":
                    b2b.append(self._b2b_row(d))
                else:
                    cdnr.append(self._note_row(d))
                continue
            
            large = (
                d["supply"] == "inter" and
                d["grand"] > b2cl_limit_on(d["date"])
            )
            if d["kind"] == "invoice":
                if large:
                    b2cl.append(self._b2cl_row(d))
                    continue
            elif large:
                row = self._note_row(d)
                row["doc_type"] = "B2CL"
                cdnur.append(row)
                if not d["orig_inv"]:
                    warnings.append(
                        f"{d['ref']}: unregistered-buyer {'credit' if d['kind'] == 'credit' else 'debit'} note "
                        f"> ₹1 lakh (inter-state) reported in CDNUR as B2CL without a linked original invoice — confirm."
                    )
                continue
            
            sply = "INTER" if d["supply"] == "inter" else "INTRA"
            g = b2cs_groups[(sply, d["pos"], d["rate"])]
            sign = Decimal(d["sign"])
            g["taxable"] += _d(d["taxable"]) * sign
            g["cgst"] += _d(d["cgst"]) * sign
            g["sgst"] += _d(d["sgst"]) * sign
            g["igst"] += _d(d["igst"]) * sign
            g["cess"] += _d(d["cess"]) * sign
            g["count"] += 1
            
        b2cs = [{
            "supply_type"    : sply, 
            "place_of_supply": pos_display(pos), 
            "pos_code"       : pos, 
            "gst_rate"       : rate,
            "taxable_value"  : _r2(g["taxable"]), 
            "cgst"           : _r2(g["cgst"]), 
            "sgst"           : _r2(g["sgst"]),
            "igst"           : _r2(g["igst"]), 
            "cess"           : _r2(g["cess"]), 
            "invoice_count"  : g["count"],
        } for (sply, pos, rate), g in sorted(
            b2cs_groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]), kv[0][2])
        )]
        
        nil_rated = self._nil_table(nil_docs)
        hsn, hsn_b2b, hsn_b2c = self._hsn_tables(docs, warnings)
        documents_issued = self._documents_issued(considered, warnings)
        
        for label, rows, key in (
            ("B2B", b2b, "invoice_number"), 
            ("B2C Large", b2cl, "invoice_number"), 
            ("CDNR", cdnr, "note_number"), 
            ("CDNUR", cdnur, "note_number")
        ):
            blank = sum(1 for r in rows if not r[key])
            if blank:
                warnings.append(f"{blank} {label} row(s) have no document number — the portal requires one.")
        
        tables = {
            "b2b"             : b2b, 
            "b2c_large"       : b2cl, 
            "b2c_small"       : b2cs,
            "cdn_registered"  : cdnr, 
            "cdn_unregistered": cdnur, 
            "nil_rated"       : nil_rated,
        }
        totals = self.compute_totals(tables)
        
        dup   = [e for e in exceptions if "duplicate" in e["reason"]]
        other = [e for e in exceptions if "duplicate" not in e["reason"]]
        
        exc_taxable = sum((_d(e["taxable_value"]) for e in exceptions), Decimal("0"))
        exc_tax     = sum((_d(e["tax"]) for e in exceptions), Decimal("0"))
        
        reported_taxable = _d(totals["total_taxable"]) + _d(totals["nil_total"])
        reported_tax     = _d(totals["total_tax"])
        
        diff_taxable = source_taxable - reported_taxable - exc_taxable
        diff_tax = source_tax - reported_tax - exc_tax
        
        reconciliation = {
            "documents_considered"   : len(considered),
            "documents_reported"     : len(docs),
            "documents_in_exceptions": len(exceptions),
            "source_taxable"         : _r2(source_taxable), 
            "source_tax"             : _r2(source_tax),
            "reported_taxable"       : _r2(reported_taxable), 
            "reported_tax"           : _r2(reported_tax),
            "exception_taxable"      : _r2(sum((_d(e["taxable_value"]) for e in other), Decimal("0"))),
            "exception_tax"          : _r2(sum((_d(e["tax"]) for e in other), Decimal("0"))),
            "duplicate_taxable"      : _r2(sum((_d(e["taxable_value"]) for e in dup), Decimal("0"))),
            "duplicate_tax"          : _r2(sum((_d(e["tax"]) for e in dup), Decimal("0"))),
            "difference_taxable"     : _r2(diff_taxable), 
            "difference_tax"         : _r2(diff_tax),
            "balanced"               : abs(diff_taxable) < Decimal("0.05") and abs(diff_tax) < Decimal("0.05"),
        }
        
        if not reconciliation["balanced"]:
            warnings.append(
                f"GSTR-1 reconciliation does not balance (taxable diff ₹{reconciliation['difference_taxable']:,.2f}, "
                f"tax diff ₹{reconciliation['difference_tax']:,.2f}) — do not file; please report this."
            )
        if other:
            warnings.append(
                f"{len(other)} document(s) could not be placed in any table and are listed under "
                f"'exceptions' (taxable ₹{reconciliation['exception_taxable']:,.2f}). Resolve them before filing."
            )
        if dup:
            warnings.append(f"{len(dup)} exact duplicate document(s) were excluded and are listed under 'exceptions'.")

        return {
            "b2b"             : b2b, 
            "b2c_large"       : b2cl, 
            "b2c_small"       : b2cs,
            "cdn_registered"  : cdnr, 
            "cdn_unregistered": cdnur,
            "nil_rated"       : nil_rated,
            "hsn_summary"     : hsn, 
            "hsn_b2b"         : hsn_b2b, 
            "hsn_b2c"         : hsn_b2c,
            "documents_issued": documents_issued,
            "exceptions"      : exceptions,
            "reconciliation"  : reconciliation,
            "period_label"    : period_label,
            "supplier_state"  : own_state,
            "totals"          : totals,
            "warnings"        : warnings,
        }
        
        
