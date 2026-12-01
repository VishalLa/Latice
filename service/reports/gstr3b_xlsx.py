from __future__ import annotations

from typing import Any, Optional

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HEADS = ("igst", "cgst", "sgst", "cess")
INR = '#,##0.00;[Red]-#,##0.00'

_NAVY = "1F3864"
_FILL = {
    "head": PatternFill("solid", fgColor=_NAVY),
    "section": PatternFill("solid", fgColor="D9E2F3"),
    "total": PatternFill("solid", fgColor="FFF2CC"),
    "matched": PatternFill("solid", fgColor="E2EFDA"),
    "mismatch": PatternFill("solid", fgColor="FFF2CC"),
    "probable": PatternFill("solid", fgColor="FCE4D6"),
    "not_in_2b": PatternFill("solid", fgColor="F8CBAD"),
    "not_in_books": PatternFill("solid", fgColor="DDEBF7"),
    "warn": PatternFill("solid", fgColor="FFE699"),
    "already_claimed": PatternFill("solid", fgColor="D9D9D9"),
    "previously_disallowed": PatternFill("solid", fgColor="D9D9D9"),
}
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

_STATUS_LABEL = {
    "matched": "Matched", "mismatch": "Amount mismatch", "probable": "Probable match — confirm",
    "not_in_2b": "In books, NOT in 2B", "not_in_books": "In 2B, NOT in books",
    "already_claimed": "Already claimed earlier", "previously_disallowed": "Previously disallowed",
}

def _put(ws, row: int, col: int, value: Any, *, bold=False, fill=None, fmt: Optional[str] = None,
         align: Optional[str] = None, wrap=False, color: Optional[str] = None, border=True):
    c = ws.cell(row=row, column=col, value=value)
    c.font = Font(name="Calibri", size=10, bold=bold, color=color)
    if fill is not None:
        c.fill = fill
    if fmt:
        c.number_format = fmt
    c.alignment = Alignment(horizontal=align, vertical="top" if wrap else "center", wrap_text=wrap)
    if border:
        c.border = _BORDER
    return c

def _header(ws, row: int, labels: list[str]) -> int:
    for i, text in enumerate(labels, 1):
        _put(ws, row, i, text, bold=True, fill=_FILL["head"], color="FFFFFF", align="center", wrap=True)
    ws.row_dimensions[row].height = 30
    return row + 1

def _title(ws, text: str, sub: str, width: int) -> int:
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=width)
    _put(ws, 1, 1, text, bold=True, color=_NAVY, border=False)
    ws["A1"].font = Font(name="Calibri", size=14, bold=True, color=_NAVY)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=width)
    _put(ws, 2, 1, sub, color="595959", border=False)
    return 4

def _widths(ws, widths: list[float]) -> None:
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

def _heads_row(ws, row: int, label: str, amounts: dict, *, taxable: Optional[float] = None,
               bold=False, fill=None, note: str = "") -> int:
    _put(ws, row, 1, label, bold=bold, fill=fill, wrap=True)
    _put(ws, row, 2, taxable, fmt=INR, align="right", bold=bold, fill=fill)
    for i, h in enumerate(HEADS):
        _put(ws, row, 3 + i, amounts.get(h, 0.0), fmt=INR, align="right", bold=bold, fill=fill)
    _put(ws, row, 7, note, fill=fill, wrap=True, color="595959")
    return row + 1

def _section(ws, row: int, text: str, width: int = 7) -> int:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=width)
    _put(ws, row, 1, text, bold=True, fill=_FILL["section"])
    return row + 1

def _sheet_workings(wb, g: dict, period: str) -> None:
    ws = wb.create_sheet("3B Workings")
    ws.sheet_view.showGridLines = False
    _widths(ws, [46, 17, 15, 15, 15, 12, 60])
    r = _title(ws, "GSTR-3B WORKINGS", f"Period: {period}  |  Review aid only — not a return. "
                                      f"ITC basis: {g['summary']['itc_basis']}", 7)

    s = g["summary"]
    r = _section(ws, r, "AT A GLANCE")
    for label, key in (("Output tax (3.1(a))", "output_tax"), ("Reverse-charge tax (3.1(d))", "reverse_charge_tax"),
                       ("Net ITC to claim (4(C))", "itc_claimed_net"), ("ITC withheld (4(B))", "itc_withheld"),
                       ("ITC at risk — in books, not in 2B", "itc_at_risk_not_in_2b"),
                       ("CASH PAYABLE", "cash_payable"), ("Closing credit carried forward", "closing_credit")):
        bold = key == "cash_payable"
        _put(ws, r, 1, label, bold=bold, fill=_FILL["total"] if bold else None)
        _put(ws, r, 2, s[key], fmt=INR, align="right", bold=bold, fill=_FILL["total"] if bold else None)
        r += 1
    r += 1

    r = _header(ws, r, ["", "Taxable value", "IGST", "CGST", "SGST", "Cess", "Note"])
    t31 = g["table_3_1"]
    r = _section(ws, r, "3.1  OUTWARD AND REVERSE-CHARGE SUPPLIES")
    a = t31["a_taxable"]
    r = _heads_row(ws, r, "(a) Taxable outward supplies (from GSTR-1, net of credit notes)", a, taxable=a["taxable"])
    r = _heads_row(ws, r, "(b) Zero-rated supplies", t31["b_zero_rated"], taxable=0.0, note="Not derived from invoices")
    r = _heads_row(ws, r, "(c) Nil-rated / exempt", {}, taxable=t31["c_nil_exempt"]["taxable"])
    rcm = t31["d_reverse_charge"]
    r = _heads_row(ws, r, "(d) Inward supplies liable to reverse charge", rcm, taxable=rcm["taxable"])
    r = _heads_row(ws, r, "(e) Non-GST outward supplies", {}, taxable=t31["e_non_gst"]["taxable"])

    r = _section(ws, r, "3.2  INTER-STATE SUPPLIES TO UNREGISTERED PERSONS")
    for row in g["table_3_2"]["unregistered"]:
        r = _heads_row(ws, r, f"{row['place_of_supply']}", {"igst": row["igst"]}, taxable=row["taxable"])
    if not g["table_3_2"]["unregistered"]:
        r = _heads_row(ws, r, "None", {}, taxable=0.0)

    t4 = g["table_4"]
    r = _section(ws, r, "4  INPUT TAX CREDIT")
    A, B, D = t4["A"], t4["B"], t4["D"]
    r = _heads_row(ws, r, "4(A)(3) Inward supplies liable to reverse charge", A["3_reverse_charge"])
    r = _heads_row(ws, r, "4(A)(5) All other ITC (as GSTR-2B shows)", A["5_all_other"])
    r = _heads_row(ws, r, "4(A) Total", A["total"], bold=True, fill=_FILL["total"])
    r = _heads_row(ws, r, "4(B)(1) Reversal — Rules 38/42/43 and section 17(5)", B["1_rules_38_42_43_and_17_5"])
    r = _heads_row(ws, r, "4(B)(2) Reversal — others", B["2_others"])
    r = _heads_row(ws, r, "4(B) Total", B["total"], bold=True, fill=_FILL["total"])
    r = _heads_row(ws, r, "4(C) NET ITC AVAILABLE", t4["C_net_itc"], bold=True, fill=_FILL["total"])
    r = _heads_row(ws, r, "4(D)(1) ITC reclaimed (information)", D["1_reclaimed"])
    r = _heads_row(ws, r, "4(D)(2) Ineligible ITC per GSTR-2B", D["2_ineligible_itc"])
    for d in t4["reversal_detail"]:
        _put(ws, r, 1, f"   {d['table']}  {d['number']} — {d['vendor']}", color="595959")
        _put(ws, r, 7, d["reason"], color="595959", wrap=True)
        for i, h in enumerate(HEADS):
            _put(ws, r, 3 + i, d["amounts"].get(h, 0.0), fmt=INR, align="right", color="595959")
        _put(ws, r, 2, None)
        r += 1

    t5 = g["table_5"]
    r = _section(ws, r, "5  INWARD SUPPLIES — EXEMPT / NIL / NON-GST")
    for label, key in (("Composition / exempt / nil rated", "exempt_nil"), ("Non-GST", "non_gst")):
        _put(ws, r, 1, label)
        _put(ws, r, 2, None)
        _put(ws, r, 3, t5[key]["inter"], fmt=INR, align="right")
        _put(ws, r, 4, t5[key]["intra"], fmt=INR, align="right")
        _put(ws, r, 7, "Column C = inter-state, column D = intra-state", color="595959")
        r += 1

    pay = g["payment"]
    r = _section(ws, r, "6  PAYMENT AND SET-OFF")
    r = _header(ws, r, ["", "", "IGST", "CGST", "SGST", "Cess", "Note"])
    r = _heads_row(ws, r, "Output liability", pay["liability"])
    r = _heads_row(ws, r, "Credit available (opening + net ITC, excl. reverse-charge ITC)", pay["credit_available"])
    r = _heads_row(ws, r, "Cash payable — outward", pay["cash_payable"], bold=True)
    r = _heads_row(ws, r, "Cash payable — reverse charge (cannot be paid from ITC)", pay["rcm_cash"], bold=True)
    r = _heads_row(ws, r, "Closing credit", pay["closing_credit"])
    r86 = pay["rule_86b"]
    if r86["applies"]:
        r = _heads_row(ws, r, "Rule 86B: extra cash needed", {}, note=r86.get("note", ""), taxable=r86["extra_cash_needed"])

    if g["warnings"]:
        r += 1
        r = _section(ws, r, "WARNINGS")
        for w in g["warnings"]:
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
            _put(ws, r, 1, w, fill=_FILL["warn"], wrap=True)
            ws.row_dimensions[r].height = 30
            r += 1
    ws.freeze_panes = "A4"

def _sheet_recon(wb, recon: dict, period: str) -> None:
    ws = wb.create_sheet("ITC Recon")
    ws.sheet_view.showGridLines = False
    _widths(ws, [24, 18, 22, 16, 12, 10, 13, 13, 13, 13, 13, 13, 13, 20, 60])
    r = _title(ws, "GSTR-2B RECONCILIATION", f"Period: {period}  |  As on {recon.get('as_on', '')}", 15)
    r = _header(ws, r, ["Status", "Match basis", "Supplier", "GSTIN", "Date", "Type", "Invoice no.",
                        "Books: taxable", "Books: tax", "2B: taxable", "2B: tax", "Claimable tax",
                        "Potential tax", "ITC available in 2B", "Notes"])
    ws.freeze_panes = f"A{r}"
    for row in recon["rows"]:
        fill = _FILL.get(row["status"])
        sign = -1 if row["kind"] == "credit" else 1
        books, gb = row["books"], row["gstr2b"]
        _put(ws, r, 1, _STATUS_LABEL[row["status"]], bold=True, fill=fill)
        _put(ws, r, 2, row["match_basis"].replace("_", " "), fill=fill)
        _put(ws, r, 3, row["vendor"], fill=fill, wrap=True)
        _put(ws, r, 4, row["gstin"], fill=fill)
        _put(ws, r, 5, row["date"], fill=fill, align="center")
        _put(ws, r, 6, {"invoice": "Invoice", "credit": "Credit note", "debit": "Debit note"}[row["kind"]], fill=fill)
        _put(ws, r, 7, row["number"], fill=fill)
        _put(ws, r, 8, books["taxable"] * sign if books else None, fmt=INR, align="right", fill=fill)
        _put(ws, r, 9, sum(books[h] for h in HEADS) * sign if books else None, fmt=INR, align="right", fill=fill)
        _put(ws, r, 10, gb["taxable"] * sign if gb else None, fmt=INR, align="right", fill=fill)
        _put(ws, r, 11, sum(gb[h] for h in HEADS) * sign if gb else None, fmt=INR, align="right", fill=fill)
        _put(ws, r, 12, sum(row["claimable"].values()) * sign or None, fmt=INR, align="right", fill=fill)
        _put(ws, r, 13, sum(row["potential"].values()) * sign or None, fmt=INR, align="right", fill=fill)
        avail = row["itc_available"]
        _put(ws, r, 14, None if avail is None else ("Yes" if avail else "No"), fill=fill, align="center")
        cat = row["eligibility"]
        notes = list(row["notes"])
        if cat["category"] != "eligible":
            notes.append(f"{'BLOCKED' if cat['category'] == 'blocked' else 'Review'}: {cat['clause']}")
        _put(ws, r, 15, " | ".join(notes), fill=fill, wrap=True)
        r += 1
    r += 1
    _put(ws, r, 1, "SUMMARY", bold=True, border=False)
    r += 1
    for status, s in recon["summary"].items():
        _put(ws, r, 1, _STATUS_LABEL[status], fill=_FILL.get(status))
        _put(ws, r, 2, s["count"], align="center", fill=_FILL.get(status))
        _put(ws, r, 9, s["books_tax"], fmt=INR, align="right", fill=_FILL.get(status))
        _put(ws, r, 11, s["gstr2b_tax"], fmt=INR, align="right", fill=_FILL.get(status))
        r += 1

def _sheet_actions(wb, g: dict, period: str) -> None:
    ws = wb.create_sheet("Action Items")
    ws.sheet_view.showGridLines = False
    _widths(ws, [34, 22, 26, 12, 14, 15, 70])
    r = _title(ws, "ACTION ITEMS BEFORE FILING", f"Period: {period}", 7)
    rv = g["review"]
    groups = [
        ("Reverse charge — rate missing", rv["rcm_unrated"], None),
        ("Possible reverse charge (unregistered supplier, no GST charged)", rv["rcm_suspected"], None),
        ("Blocked credit — reversed in 4(B)(1)", rv["blocked_credit"], "amounts"),
        ("Possibly blocked — decide", rv["possibly_blocked"], "amounts"),
        ("Probable matches — confirm", rv["probable_matches"], "amounts"),
        ("In GSTR-2B but not in books", rv["unbooked_in_2b"], "amounts"),
        ("In books but NOT in GSTR-2B — ITC at risk", rv["itc_at_risk_not_in_2b"], "amounts"),
        ("180-day rule — reversal due this period", rv["rule_37"]["due_now"], "amounts"),
        ("180-day rule — should have been reversed earlier", rv["rule_37"]["overdue_earlier"], "amounts"),
        ("180-day rule — payment status unknown", rv["rule_37"]["payment_unknown"], "amounts"),
        ("Claim deadline approaching (section 16(4))", rv["claim_deadlines"], "amounts"),
    ]
    any_items = False
    for title, items, amt_key in groups:
        if not items:
            continue
        any_items = True
        r = _section(ws, r, f"{title}  ({len(items)})")
        r = _header(ws, r, ["Document", "Supplier", "GSTIN / category", "Date", "Tax (₹)", "Deadline / days", "Note"])
        for it in items:
            tax = sum(it[amt_key].values()) if amt_key and it.get(amt_key) else it.get("taxable")
            _put(ws, r, 1, it.get("number"))
            _put(ws, r, 2, it.get("vendor"), wrap=True)
            _put(ws, r, 3, it.get("gstin") or it.get("category") or "", wrap=True)
            _put(ws, r, 4, it.get("date") or "", align="center")
            _put(ws, r, 5, tax, fmt=INR, align="right")
            dl = f"{it['deadline']} ({it['days_left']}d)" if "deadline" in it else ""
            _put(ws, r, 6, dl, align="center")
            _put(ws, r, 7, it.get("note") or it.get("likely_rate") or it.get("reason") or it.get("status") or "", wrap=True)
            r += 1
        r += 1
    if not any_items:
        _put(ws, r, 1, "Nothing needs attention.", bold=True)

def write_gstr3b_xlsx(result: dict, recon: Optional[dict], path: str) -> str:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    period = (recon or {}).get("period") or result.get("period_label") or "—"
    _sheet_workings(wb, result, period)
    if recon:
        _sheet_recon(wb, recon, period)
    _sheet_actions(wb, result, period)
    wb.save(path)
    return path
