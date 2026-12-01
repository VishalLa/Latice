from __future__ import annotations

import re
from collections import defaultdict
from typing import Optional

from dateutil import parser as _dateparser

from ..utils.helper import _r2
from ..utils.identity import is_valid_gstin

_DATE_RE = re.compile(r"^\d{2}-\d{2}-\d{4}$")

def _num(x: float):
    v = _r2(x)
    return int(v) if float(v).is_integer() else v

def _rate(x: float) -> int:
    return int(x) if float(x).is_integer() else round(float(x), 2)


def format_fp(period: str) -> str:
    """Normalize a filing period to GSTN's MMYYYY representation."""
    p = (period or "").strip()
    if re.fullmatch(r"\d{6}", p):
        month = int(p[:2])
        if 1 <= month <= 12:
            return p
        
    m = re.fullmatch(r"(\d{1,2})[-/ ](\d{4})", p)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(1)):02d}{m.group(2)}"
    
    try:
        d = _dateparser.parse(f"1 {p}", dayfirst=True)
        return d.strftime("%m%Y")
    except (ValueError, OverflowError, TypeError):
        raise ValueError(f"Cannot read filing period {period!r}; use e.g. '062025' or 'Jun-2025'.")


def _itm(
    num: int, 
    rate: float, 
    txval: float, 
    iamt=0.0, 
    camt=0.0, 
    samt=0.0, 
    csamt=0.0, 
    *, 
    intra_fields=True
) -> dict:
    det = {
        "rt": _rate(rate), 
        "txval": _num(txval), 
        "iamt": _num(iamt)
    }
    if intra_fields:
        det["camt"] = _num(camt)
        det["samt"] = _num(samt)
    det["csamt"] = _num(csamt)
    return {
        "num": num, 
        "itm_det": det
    }
    

def build_gstr1_json(
    gstr1: dict, 
    gstin: str, 
    period: Optional[str] = None
) -> tuple[dict, list[str]]:
    """Build a supported GSTR-1 JSON payload and accompanying preparation notes."""
    gstin = (gstin or "").strip().upper()
    if not is_valid_gstin(gstin, check_checksum=False):
        raise ValueError(f"{gstin!r} is not a valid GSTIN.")
    
    fp = format_fp(period or gstr1.get("period_label") or "")

    notes: list[str] = [
        "Prepared draft: GSTN publishes no official GSTR-1 JSON schema. Validate this file with the GST "
        "Offline Tool or the portal before filing.",
        "Not included: Table 13 (documents issued), exports, advances (Table 11), amendments, e-commerce tables "
        "and the aggregate-turnover fields (gt / cur_gt). Enter or confirm these on the portal.",
    ]
    exc = gstr1.get("exceptions") or []
    if exc:
        notes.append(f"{len(exc)} document(s) in 'exceptions' were excluded from the JSON — resolve them first.")

    def _usable(
        row: dict, 
        label: str, 
        ref_key: str, 
        date_key: str
    ) -> bool:
        ref = row.get(ref_key) or ""
        problems = []
        if not ref:
            problems.append("no document number")
        if not _DATE_RE.match(row.get(date_key) or ""):
            problems.append("no valid date")
        if not row.get("pos_code"):
            problems.append("no place of supply")
        if problems:
            notes.append(f"{label} '{ref or '?'}' excluded: {', '.join(problems)}.")
            return False
        return True

    payload: dict = {
        "gstin": gstin, 
        "fp": fp
    }

    by_ctin: dict[str, list] = defaultdict(list)
    for r in gstr1.get("b2b") or []:
        if not _usable(
            row=r, 
            label="B2B invoice", 
            ref_key="invoice_number", 
            date_key="invoice_date"
        ):
            continue
        by_ctin[r["receiver_gstin"]].append({
            "inum": r["invoice_number"], 
            "idt": r["invoice_date"], 
            "val": _num(r["invoice_value"]),
            "pos": r["pos_code"], 
            "rchrg": r.get("rchrg", "N"), 
            "inv_typ": r.get("inv_type", "R"),
            "itms": [_itm(
                num=1, 
                rate=r["gst_rate"], 
                txval=r["taxable_value"], 
                iamt=r["igst"], 
                camt=r["cgst"], 
                samt=r["sgst"], 
                csamt=r["cess"]
            )],
        })
    if by_ctin:
        payload["b2b"] = [
            {"ctin": c, "inv": inv} 
            for c, inv in sorted(by_ctin.items())
        ]

    by_pos: dict[str, list] = defaultdict(list)
    for r in gstr1.get("b2c_large") or []:
        if not _usable(
            row=r, 
            label="B2C Large invoice", 
            ref_key="invoice_number", 
            date_key="invoice_date"
        ):
            continue
        by_pos[r["pos_code"]].append({
            "inum": r["invoice_number"], 
            "idt": r["invoice_date"], 
            "val": _num(r["invoice_value"]),
            "itms": [_itm(
                num=1, 
                rate=r["gst_rate"], 
                txval=r["taxable_value"], 
                iamt=r["igst"], 
                csamt=r["cess"], 
                intra_fields=False
            )],
        })
    if by_pos:
        payload["b2cl"] = [{
            "pos": p, "inv": inv
        } for p, inv in sorted(by_pos.items())]

    b2cs = []
    for r in gstr1.get("b2c_small") or []:
        if not r.get("pos_code"):
            notes.append(f"B2C Small row ({r.get('supply_type')}, rate {r.get('gst_rate')}%) excluded: no place of supply.")
            continue
        
        b2cs.append({
            "sply_ty": r["supply_type"], 
            "pos"    : r["pos_code"], 
            "typ"    : "OE", 
            "rt"     : _rate(r["gst_rate"]),
            "txval"  : _num(r["taxable_value"]), 
            "iamt"   : _num(r["igst"]), 
            "camt"   : _num(r["cgst"]),
            "samt"   : _num(r["sgst"]), 
            "csamt"  : _num(r["cess"]),
        })
    if b2cs:
        payload["b2cs"] = b2cs

    by_supply = (gstr1.get("nil_rated") or {}).get("by_supply") or {}
    nil_rows = [
        {
            "sply_ty": k, 
            "expt_amt": _num(v["expt_amt"]), 
            "nil_amt": _num(v["nil_amt"]), 
            "ngsup_amt": _num(v["ngsup_amt"])
        } 
        for k, v in by_supply.items() if any(v.values())
        ]
    
    if nil_rows:
        payload["nil"] = {"inv": nil_rows}

    by_ctin_n: dict[str, list] = defaultdict(list)
    for r in gstr1.get("cdn_registered") or []:
        if not _usable(
            row=r, 
            label="Credit/debit note", 
            ref_key="note_number", 
            date_key="note_date"
        ):
            continue
        
        by_ctin_n[r["receiver_gstin"]].append({
            "ntty": r["note_type"], 
            "nt_num": r["note_number"], 
            "nt_dt": r["note_date"],
            "val": _num(r["note_value"]), 
            "pos": r["pos_code"],
            "rchrg": r.get("rchrg", "N"), 
            "inv_typ": r.get("inv_type", "R"),
            "itms": [_itm(
                num=1, 
                rate=r["gst_rate"], 
                txval=r["taxable_value"], 
                iamt=r["igst"], 
                camt=r["cgst"], 
                samt=r["sgst"], 
                csamt=r["cess"]
            )],
        })
    if by_ctin_n:
        payload["cdnr"] = [
            {"ctin": c, "nt": nt} 
            for c, nt in sorted(by_ctin_n.items())
        ]

    cdnur = []
    for r in gstr1.get("cdn_unregistered") or []:
        if not _usable(
            row=r, 
            label="Credit/debit note (unregistered)", 
            ref_key="note_number", 
            date_key="note_date"
        ):
            continue
        
        cdnur.append({
            "typ": r.get("doc_type", "B2CL"), 
            "ntty": r["note_type"], 
            "nt_num": r["note_number"],
            "nt_dt": r["note_date"], 
            "val": _num(r["note_value"]), "pos": r["pos_code"],
            "itms": [_itm(
                num=1, 
                rate=r["gst_rate"], 
                txval=r["taxable_value"], 
                iamt=r["igst"], 
                camt=r["cess"], 
                intra_fields=False
            )],
        })
    if cdnur:
        payload["cdnur"] = cdnur

    def _hsn(rows: list[dict], label: str) -> list[dict]:
        out = []
        for r in rows:
            if r["hsn_sac"] == "UNKNOWN":
                notes.append(f"HSN row ({label}, rate {r['gst_rate']}%, taxable ₹{r['taxable_value']:,.2f}) excluded: unknown HSN/SAC.")
                continue
            out.append({
                "num"   : len(out) + 1, 
                "hsn_sc": r["hsn_sac"], 
                "desc"  : (r.get("description") or "")[:30],
                "uqc"   : r["uqc"], 
                "qty"   : r["total_quantity"], 
                "rt"    : _rate(r["gst_rate"]),
                "txval" : _num(r["taxable_value"]), 
                "iamt"  : _num(r["igst"]), 
                "camt"  : _num(r["cgst"]),
                "samt"  : _num(r["sgst"]), 
                "csamt" : _num(r["cess"]), 
                "val"   : _num(r["total_value"]),
            })
        return out

    hsn_b2b = _hsn(gstr1.get("hsn_b2b") or [], "B2B")
    hsn_b2c = _hsn(gstr1.get("hsn_b2c") or [], "B2C")
    if hsn_b2b or hsn_b2c:
        payload["hsn"] = {
            "hsn_b2b": hsn_b2b, 
            "hsn_b2c": hsn_b2c
        }

    return payload, notes


def validate_gstr1_json(payload: dict) -> list[str]:
    """Return validation errors found in a generated GSTR-1 JSON payload."""
    problems: list[str] = []
    if not is_valid_gstin(payload.get("gstin"), check_checksum=False):
        problems.append("gstin is not a valid GSTIN")
        
    if not re.fullmatch(r"(0[1-9]|1[0-2])\d{4}", str(payload.get("fp", ""))):
        problems.append("fp must be MMYYYY")

    def _chk_pos(pos, where):
        if not re.fullmatch(r"\d{2}", str(pos or "")):
            problems.append(f"{where}: pos must be a 2-digit state code")

    def _chk_date(d, where):
        if not _DATE_RE.match(str(d or "")):
            problems.append(f"{where}: date must be DD-MM-YYYY")

    for blk in payload.get("b2b", []):
        if not is_valid_gstin(blk["ctin"], check_checksum=False):
            problems.append(f"b2b: invalid ctin {blk['ctin']}")
            
        for inv in blk["inv"]:
            _chk_pos(inv["pos"], f"b2b {inv['inum']}")
            _chk_date(inv["idt"], f"b2b {inv['inum']}")
            if any(i["itm_det"]["txval"] < 0 for i in inv["itms"]):
                problems.append(f"b2b {inv['inum']}: negative taxable value")
                
    for blk in payload.get("b2cl", []):
        _chk_pos(blk["pos"], "b2cl")
        for inv in blk["inv"]:
            _chk_date(inv["idt"], f"b2cl {inv['inum']}")
            
    for row in payload.get("b2cs", []):
        _chk_pos(row["pos"], "b2cs")
        if row["sply_ty"] not in ("INTRA", "INTER"):
            problems.append("b2cs: sply_ty must be INTRA or INTER")
            
    for blk in payload.get("cdnr", []):
        for nt in blk["nt"]:
            _chk_pos(nt["pos"], f"cdnr {nt['nt_num']}")
            _chk_date(nt["nt_dt"], f"cdnr {nt['nt_num']}")
            if nt["ntty"] not in ("C", "D"):
                problems.append(f"cdnr {nt['nt_num']}: ntty must be C or D")
                
    return problems

