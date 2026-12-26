from __future__ import annotations

from datetime import datetime
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

C_HEADER_BG  = "1E3A5F"
C_HEADER_FG  = "FFFFFF"
C_SUBHEADER  = "2E6DA4"
C_ROW_ALT    = "EBF3FB"
C_TOTAL_BG   = "FFF2CC"
C_GRAND_BG   = "1E3A5F"
C_GRAND_FG   = "FFFFFF"
C_SECTION_BG = "D9E1F2"
C_BORDER     = "BFBFBF"
C_GREEN_BG   = "E2EFDA"
C_AMBER_BG   = "FFF2CC"
C_RED_BG     = "FFCCCC"
C_WARN_BG    = "FCE4D6"

INR = "\u20b9#,##0.00"

def _side(style="thin", color=C_BORDER):
    return Side(style=style, color=color)

def _border(style="thin"):
    s = _side(style)
    return Border(left=s, right=s, top=s, bottom=s)

def _thick_bottom():
    t = _side("thin")
    m = _side("medium", "000000")
    return Border(left=t, right=t, top=t, bottom=m)

def _cell(ws, row, col, value=None, *, bold=False, size=9, bg=None,
          fg="000000", align="left", num_fmt=None, italic=False,
          border=None, wrap=False):
    c = ws.cell(row=row, column=col, value=value)
    c.font      = Font(name="Arial", bold=bold, size=size, color=fg, italic=italic)
    c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
    if bg:
        c.fill = PatternFill("solid", fgColor=bg)
    if num_fmt:
        c.number_format = num_fmt
    if border:
        c.border = border
    return c

def _set_widths(ws, widths: list[float]) -> None:
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

def _title_block(ws, row: int, title: str, n_cols: int,
                 subtitle: str = "", table_ref: str = "") -> int:
    ws.row_dimensions[row].height = 30
    ws.merge_cells(f"A{row}:{get_column_letter(n_cols)}{row}")
    label = f"{table_ref}  {title}" if table_ref else title
    _cell(ws, row, 1, label.strip(), bold=True, size=13,
          bg=C_HEADER_BG, fg=C_HEADER_FG, align="center")
    row += 1
    if subtitle:
        ws.row_dimensions[row].height = 17
        ws.merge_cells(f"A{row}:{get_column_letter(n_cols)}{row}")
        _cell(ws, row, 1, subtitle, size=9, bg=C_SUBHEADER,
              fg=C_HEADER_FG, align="center", italic=True)
        row += 1
    return row + 1  # blank gap

def _col_headers(ws, row: int, headers: list[str]) -> int:
    ws.row_dimensions[row].height = 22
    for c, h in enumerate(headers, 1):
        _cell(ws, row, c, h, bold=True, size=9,
              bg=C_SUBHEADER, fg=C_HEADER_FG, align="center", border=_border())
    return row + 1

def _total_row(ws, row: int, label: str, n_cols: int,
               values: dict[int, float]) -> int:
    ws.row_dimensions[row].height = 22
    merge_end_col = min(values.keys()) - 1 if values else n_cols
    ws.merge_cells(f"A{row}:{get_column_letter(merge_end_col)}{row}")
    _cell(ws, row, 1, label, bold=True, size=10,
          bg=C_GRAND_BG, fg=C_GRAND_FG, align="right", border=_thick_bottom())
    for col, val in values.items():
        _cell(ws, row, col, val, bold=True, size=10,
              bg=C_GRAND_BG, fg=C_GRAND_FG, align="right",
              num_fmt=INR, border=_thick_bottom())
    return row + 1

def _write_cover(wb: openpyxl.Workbook, gstr1: dict) -> None:
    ws = wb.create_sheet("Cover")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [38, 30, 22])

    period  = gstr1.get("period_label") or "—"
    totals  = gstr1.get("totals", {})
    nil     = gstr1.get("nil_rated", {})
    stamp   = datetime.now().strftime("%d %B %Y, %I:%M %p")
    n_warn  = len(gstr1.get("warnings", []))

    r = _title_block(ws, 1, "GSTR-1  —  OUTWARD SUPPLIES RETURN", 3,
                     subtitle=f"Filing Period: {period}  |  Generated: {stamp}")

    recon   = gstr1.get("reconciliation", {}) or {}
    n_exc   = len(gstr1.get("exceptions", []) or [])
    if recon:
        recon_text = "BALANCED" if recon.get("balanced") else "NOT BALANCED — do not file"
        recon_bg   = C_GREEN_BG if recon.get("balanced") else C_RED_BG
    else:
        recon_text, recon_bg = "n/a (legacy data — regenerate GSTR-1)", C_AMBER_BG

    sections = [
        ("FILING PERIOD",                  period,                          None),
        (None, None, None),
        ("OUTWARD SUPPLIES AT A GLANCE",   None,                            None),
        ("B2B Invoice Count",              totals.get("b2b_invoice_count", 0), C_GREEN_BG),
        ("B2B Taxable Value (₹)",          float(totals.get("b2b_taxable", 0)), C_GREEN_BG),
        ("B2B CGST (₹)",                   float(totals.get("b2b_cgst",    0)), C_GREEN_BG),
        ("B2B SGST (₹)",                   float(totals.get("b2b_sgst",    0)), C_GREEN_BG),
        ("B2B IGST (₹)",                   float(totals.get("b2b_igst",    0)), C_GREEN_BG),
        ("B2B Cess (₹)",                   float(totals.get("b2b_cess",    0)), C_GREEN_BG),
        (None, None, None),
        ("B2C Large (Table 5) Taxable (₹)", float(totals.get("b2c_large_taxable", 0)), C_SECTION_BG),
        ("B2C Large IGST (₹)",             float(totals.get("b2c_large_igst",    0)), C_SECTION_BG),
        ("B2C Small (Table 7) Taxable (₹)", float(totals.get("b2c_small_taxable", 0)), C_SECTION_BG),
        ("B2C Small Tax (₹)",              float(totals.get("b2c_small_tax",     0)), C_SECTION_BG),
        (None, None, None),
        ("Credit/Debit Notes, net Taxable (₹)", float(totals.get("cdnr_taxable", 0)) + float(totals.get("cdnur_taxable", 0)), C_AMBER_BG),
        ("Credit/Debit Notes, net Tax (₹)",     float(totals.get("cdnr_tax", 0)) + float(totals.get("cdnur_tax", 0)),         C_AMBER_BG),
        (None, None, None),
        ("Nil-rated Supplies (₹)",         float(nil.get("total_nil",     0)),        C_AMBER_BG),
        ("Exempt Supplies (₹)",            float(nil.get("total_exempt",  0)),        C_AMBER_BG),
        ("Non-GST Supplies (₹)",           float(nil.get("total_non_gst", 0)),        C_AMBER_BG),
        (None, None, None),
        ("TOTAL TAXABLE VALUE, NET (₹)",   float(totals.get("total_taxable",     0)), C_TOTAL_BG),
        ("TOTAL TAX LIABILITY, NET (₹)",   float(totals.get("total_tax",         0)), C_TOTAL_BG),
        (None, None, None),
        ("Reconciliation to invoices",     recon_text,                          recon_bg),
        ("Documents in Exceptions",        n_exc,                               C_RED_BG if n_exc else C_GREEN_BG),
        ("Data Quality Warnings",          n_warn,                              C_WARN_BG if n_warn else C_GREEN_BG),
    ]

    for label, value, bg in sections:
        ws.row_dimensions[r].height = 20
        if label is None:
            r += 1
            continue
        if value is None:
            ws.merge_cells(f"A{r}:C{r}")
            _cell(ws, r, 1, label, bold=True, size=10,
                  bg=C_HEADER_BG, fg=C_HEADER_FG, border=_border())
        else:
            _cell(ws, r, 1, f"  {label}", size=10, bg=bg, border=_border())
            if isinstance(value, float):
                _cell(ws, r, 2, value, bold=True, size=11, bg=bg,
                      align="right", num_fmt=INR, border=_border())
            else:
                _cell(ws, r, 2, value, bold=True, size=11, bg=bg,
                      align="center", border=_border())
            _cell(ws, r, 3, "", bg=bg, border=_border())
        r += 1

    warnings = gstr1.get("warnings", [])
    if warnings:
        r += 1
        ws.row_dimensions[r].height = 22
        ws.merge_cells(f"A{r}:C{r}")
        _cell(ws, r, 1, "DATA QUALITY WARNINGS", bold=True, size=10,
              bg=C_HEADER_BG, fg=C_HEADER_FG, border=_border())
        r += 1
        for i, w in enumerate(warnings, 1):
            ws.row_dimensions[r].height = 40
            _cell(ws, r, 1, i, align="center", size=8,
                  bg=C_WARN_BG, border=_border())
            ws.merge_cells(f"B{r}:C{r}")
            _cell(ws, r, 2, w, size=9, wrap=True,
                  bg=C_WARN_BG, border=_border())
            r += 1

def _write_b2b(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("B2B (Table 4)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [18, 26, 16, 12, 14, 22, 10, 8, 14, 14, 14, 14, 12, 14])

    r = _title_block(ws, 1,
                     "B2B TAXABLE OUTWARD SUPPLIES",
                     14,
                     subtitle=f"GSTR-1 Table 4  |  Period: {period}  |  Invoice-wise detail for GSTIN-registered buyers",
                     table_ref="Table 4")

    hdrs = [
        "#", "Receiver GSTIN", "Receiver Name",
        "Invoice No.", "Invoice Date", "Place of Supply",
        "Supply Type", "GST Rate %",
        "Taxable Value (₹)", "CGST (₹)", "SGST (₹)", "IGST (₹)",
        "Cess (₹)", "Note Type",
    ]
    r = _col_headers(ws, r, hdrs)
    ws.freeze_panes = f"A{r}"

    tot_taxable = tot_cgst = tot_sgst = tot_igst = tot_cess = 0.0

    for i, row in enumerate(rows, 1):
        alt = C_ROW_ALT if i % 2 == 0 else None
        note_bg = C_AMBER_BG if row["row_type"] != "Regular" else alt
        ws.row_dimensions[r].height = 18

        _cell(ws, r,  1, i, align="center", size=8, bg=alt, border=_border())
        _cell(ws, r,  2, row["receiver_gstin"], bg=alt,  border=_border())
        _cell(ws, r,  3, row["receiver_name"],  bg=alt,  border=_border())
        _cell(ws, r,  4, row["invoice_number"], bg=alt,  border=_border())
        _cell(ws, r,  5, str(row["invoice_date"] or ""), align="center", bg=alt, border=_border())
        _cell(ws, r,  6, row["place_of_supply"], bg=alt, border=_border())
        _cell(ws, r,  7, row["supply_type"].upper(), align="center", bg=alt, border=_border())
        _cell(ws, r,  8, row["gst_rate"], align="center",
              num_fmt="0.0\"%\"", bg=alt, border=_border())
        _cell(ws, r,  9, row["taxable_value"], align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 10, row["cgst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 11, row["sgst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 12, row["igst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 13, row["cess"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 14, row["row_type"], align="center",
              bg=note_bg, border=_border())

        tot_taxable += row["taxable_value"]
        tot_cgst    += row["cgst"]
        tot_sgst    += row["sgst"]
        tot_igst    += row["igst"]
        tot_cess    += row["cess"]
        r += 1

    _total_row(ws, r, "TOTAL", 14, {
        9: round(tot_taxable, 2),
        10: round(tot_cgst,   2),
        11: round(tot_sgst,   2),
        12: round(tot_igst,   2),
        13: round(tot_cess,   2),
    })

def _write_b2c_large(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("B2C Large (Table 5)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 20, 13, 24, 16, 10, 16, 14, 12])

    r = _title_block(ws, 1,
                     "B2C LARGE — INTER-STATE SUPPLIES TO UNREGISTERED BUYERS",
                     9,
                     subtitle=f"GSTR-1 Table 5  |  Period: {period}  |  Invoice-wise; inter-state invoice value above ₹1 lakh (₹2.5 lakh before 1 Aug 2024)",
                     table_ref="Table 5")

    hdrs = ["#", "Invoice No.", "Invoice Date", "Place of Supply", "Invoice Value (₹)",
            "GST Rate %", "Taxable Value (₹)", "IGST (₹)", "Cess (₹)"]
    r = _col_headers(ws, r, hdrs)
    ws.freeze_panes = f"A{r}"

    tot_taxable = tot_igst = tot_cess = 0.0
    for i, row in enumerate(rows, 1):
        alt = C_ROW_ALT if i % 2 == 0 else None
        ws.row_dimensions[r].height = 18
        _cell(ws, r, 1, i, align="center", size=8, bg=alt, border=_border())
        _cell(ws, r, 2, row.get("invoice_number") or "(consolidated)", bg=alt, border=_border())
        _cell(ws, r, 3, str(row.get("invoice_date") or ""), align="center", bg=alt, border=_border())
        _cell(ws, r, 4, row.get("place_of_supply"), bg=alt, border=_border())
        _cell(ws, r, 5, row.get("invoice_value") or None, align="right", num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 6, row.get("gst_rate"), align="center", num_fmt="0.0\"%\"", bg=alt, border=_border())
        _cell(ws, r, 7, row.get("taxable_value", 0), align="right", num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 8, row.get("igst") or None, align="right", num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 9, row.get("cess") or None, align="right", num_fmt=INR, bg=alt, border=_border())
        tot_taxable += row.get("taxable_value", 0) or 0
        tot_igst    += row.get("igst", 0) or 0
        tot_cess    += row.get("cess", 0) or 0
        r += 1

    _total_row(ws, r, "TOTAL", 9, {
        7: round(tot_taxable, 2),
        8: round(tot_igst,    2),
        9: round(tot_cess,    2),
    })

def _write_b2c_small(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("B2C Small (Table 7)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 12, 26, 10, 16, 14, 14, 14, 12, 10])

    r = _title_block(ws, 1,
                     "B2C SMALL — CONSOLIDATED SUPPLIES TO UNREGISTERED BUYERS",
                     10,
                     subtitle=f"GSTR-1 Table 7  |  Period: {period}  |  Net of credit notes; by supply type, place of supply and rate",
                     table_ref="Table 7")

    hdrs = ["#", "Supply Type", "Place of Supply", "GST Rate %", "Taxable Value (₹)",
            "CGST (₹)", "SGST (₹)", "IGST (₹)", "Cess (₹)", "Invoices"]
    r = _col_headers(ws, r, hdrs)
    ws.freeze_panes = f"A{r}"

    tot = {"taxable_value": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0}
    for i, row in enumerate(rows, 1):
        alt = C_ROW_ALT if i % 2 == 0 else None
        ws.row_dimensions[r].height = 18
        _cell(ws, r, 1, i, align="center", size=8, bg=alt, border=_border())
        _cell(ws, r, 2, row.get("supply_type"), align="center", bg=alt, border=_border())
        _cell(ws, r, 3, row.get("place_of_supply"), bg=alt, border=_border())
        _cell(ws, r, 4, row.get("gst_rate"), align="center", num_fmt="0.0\"%\"", bg=alt, border=_border())
        for col, key in ((5, "taxable_value"), (6, "cgst"), (7, "sgst"), (8, "igst"), (9, "cess")):
            val = row.get(key, 0) or 0
            _cell(ws, r, col, val or None, align="right", num_fmt=INR, bg=alt, border=_border())
            tot[key] += val
        _cell(ws, r, 10, row.get("invoice_count"), align="center", bg=alt, border=_border())
        r += 1

    _total_row(ws, r, "TOTAL", 10, {5: round(tot["taxable_value"], 2), 6: round(tot["cgst"], 2),
                                    7: round(tot["sgst"], 2), 8: round(tot["igst"], 2), 9: round(tot["cess"], 2)})

def _write_nil_exempt(wb: openpyxl.Workbook, nil: dict, period: str) -> None:
    ws = wb.create_sheet("Nil & Exempt (Table 8)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [38, 18, 18, 18, 18])

    r = _title_block(ws, 1,
                     "NIL-RATED, EXEMPT & NON-GST OUTWARD SUPPLIES",
                     5,
                     subtitle=f"GSTR-1 Table 8  |  Period: {period}",
                     table_ref="Table 8")

    r = _col_headers(ws, r, ["Supply", "Nil-rated (₹)", "Exempt (₹)", "Non-GST (₹)", "Total (₹)"])

    by_supply = nil.get("by_supply")
    if by_supply:
        lines = [
            ("Inter-state to registered persons",     "INTRB2B"),
            ("Inter-state to unregistered persons",   "INTRB2C"),
            ("Intra-state to registered persons",     "INTRAB2B"),
            ("Intra-state to unregistered persons",   "INTRAB2C"),
        ]
        data = [(label, by_supply.get(k, {}).get("nil_amt", 0), by_supply.get(k, {}).get("expt_amt", 0),
                 by_supply.get(k, {}).get("ngsup_amt", 0)) for label, k in lines]
    else:   # data stored before the inter/intra split existed
        data = [
            ("To registered persons (B2B)",   nil.get("nil_rated_b2b", 0), nil.get("exempt_b2b", 0), nil.get("non_gst_b2b", 0)),
            ("To unregistered persons (B2C)", nil.get("nil_rated_b2c", 0), nil.get("exempt_b2c", 0), nil.get("non_gst_b2c", 0)),
        ]

    col_tot = [0.0, 0.0, 0.0]
    for i, (label, nil_amt, exp_amt, ng_amt) in enumerate(data, 1):
        alt = C_ROW_ALT if i % 2 == 0 else None
        ws.row_dimensions[r].height = 22
        total = (nil_amt or 0) + (exp_amt or 0) + (ng_amt or 0)
        _cell(ws, r, 1, label, bold=True, bg=alt, border=_border())
        for col, v in ((2, nil_amt), (3, exp_amt), (4, ng_amt)):
            _cell(ws, r, col, v or None, align="right", num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 5, total or None, align="right", num_fmt=INR, bg=C_TOTAL_BG, border=_border())
        col_tot[0] += nil_amt or 0
        col_tot[1] += exp_amt or 0
        col_tot[2] += ng_amt or 0
        r += 1

    _total_row(ws, r, "TOTAL", 5, {2: round(col_tot[0], 2), 3: round(col_tot[1], 2),
                                   4: round(col_tot[2], 2), 5: round(sum(col_tot), 2)})
    r += 2

    notes = [
        "Nil-Rated : Supplies attracting 0% GST (e.g. fresh vegetables, grains, books).",
        "Exempt    : Supplies exempted under the GST Act (e.g. healthcare, education services).",
        "Non-GST   : Supplies outside GST purview (e.g. petrol, alcohol, electricity).",
    ]
    for note in notes:
        ws.row_dimensions[r].height = 16
        ws.merge_cells(f"A{r}:E{r}")
        _cell(ws, r, 1, note, size=8, italic=True, fg="595959")
        r += 1

def _write_cdn(wb: openpyxl.Workbook, cdnr: list[dict], cdnur: list[dict], period: str) -> None:
    ws = wb.create_sheet("CDN (Table 9B)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 14, 18, 22, 10, 16, 12, 16, 22, 8, 15, 13, 13, 13, 11])

    r = _title_block(ws, 1,
                     "CREDIT / DEBIT NOTES",
                     15,
                     subtitle=f"GSTR-1 Table 9B  |  Period: {period}  |  Credit notes are shown negative so the totals are net",
                     table_ref="Table 9B")

    hdrs = ["#", "Recipient Type", "Recipient GSTIN", "Recipient", "Note Type", "Note No.", "Note Date",
            "Original Invoice", "Place of Supply", "Rate %", "Taxable (₹)", "CGST (₹)", "SGST (₹)",
            "IGST (₹)", "Cess (₹)"]
    r = _col_headers(ws, r, hdrs)
    ws.freeze_panes = f"A{r}"

    tot = {"taxable_value": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0}
    n = 0
    for kind, rows in (("Registered", cdnr), ("Unregistered", cdnur)):
        for row in rows:
            n += 1
            sign = -1 if str(row.get("note_type", "")).upper() == "C" else 1
            alt = C_ROW_ALT if n % 2 == 0 else None
            ws.row_dimensions[r].height = 18
            _cell(ws, r, 1, n, align="center", size=8, bg=alt, border=_border())
            _cell(ws, r, 2, kind, bg=alt, border=_border())
            _cell(ws, r, 3, row.get("receiver_gstin") or "", bg=alt, border=_border())
            _cell(ws, r, 4, row.get("receiver_name") or "", bg=alt, border=_border())
            _cell(ws, r, 5, "Credit" if sign < 0 else "Debit", align="center", bg=C_AMBER_BG, border=_border())
            _cell(ws, r, 6, row.get("note_number"), bg=alt, border=_border())
            _cell(ws, r, 7, str(row.get("note_date") or ""), align="center", bg=alt, border=_border())
            _cell(ws, r, 8, row.get("original_invoice_number") or "", bg=alt, border=_border())
            _cell(ws, r, 9, row.get("place_of_supply"), bg=alt, border=_border())
            _cell(ws, r, 10, row.get("gst_rate"), align="center", num_fmt="0.0", bg=alt, border=_border())
            for col, key in ((11, "taxable_value"), (12, "cgst"), (13, "sgst"), (14, "igst"), (15, "cess")):
                val = sign * (row.get(key, 0) or 0)
                _cell(ws, r, col, val or None, align="right", num_fmt=INR, bg=alt, border=_border())
                tot[key] += val
            r += 1

    _total_row(ws, r, "NET TOTAL", 15, {11: round(tot["taxable_value"], 2), 12: round(tot["cgst"], 2),
                                        13: round(tot["sgst"], 2), 14: round(tot["igst"], 2),
                                        15: round(tot["cess"], 2)})

def _write_hsn_summary(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("HSN Summary (Table 12)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 12, 30, 8, 10, 14, 16, 14, 14, 14, 14, 12])

    r = _title_block(ws, 1,
                     "HSN/SAC-WISE SUMMARY OF OUTWARD SUPPLIES",
                     12,
                     subtitle=f"GSTR-1 Table 12  |  Period: {period}  |  Grouped by HSN code, UOM, and GST rate",
                     table_ref="Table 12")

    hdrs = [
        "#", "HSN / SAC", "Description", "UOM", "GST Rate %",
        "Total Qty", "Total Value (₹)", "Taxable Value (₹)",
        "CGST (₹)", "SGST (₹)", "IGST (₹)", "Cess (₹)",
    ]
    r = _col_headers(ws, r, hdrs)
    ws.freeze_panes = f"A{r}"

    tot_val = tot_tax = tot_cgst = tot_sgst = tot_igst = tot_cess = 0.0

    for i, row in enumerate(rows, 1):
        alt    = C_ROW_ALT if i % 2 == 0 else None
        is_unk = row["hsn_sac"] == "UNKNOWN"
        hsn_bg = C_RED_BG if is_unk else alt
        ws.row_dimensions[r].height = 18

        _cell(ws, r,  1, i, align="center", size=8, bg=alt,  border=_border())
        _cell(ws, r,  2, row["hsn_sac"],    bg=hsn_bg, border=_border(),
              bold=is_unk, fg="CC0000" if is_unk else "000000")
        _cell(ws, r,  3, row["description"], bg=alt, border=_border())
        _cell(ws, r,  4, row["uom"], align="center", bg=alt, border=_border())
        _cell(ws, r,  5, row["gst_rate"], align="center",
              num_fmt="0.0\"%\"", bg=alt, border=_border())
        _cell(ws, r,  6, row["total_quantity"] or None, align="right",
              num_fmt="#,##0.000", bg=alt, border=_border())
        _cell(ws, r,  7, row["total_value"]   or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r,  8, row["taxable_value"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r,  9, row["cgst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 10, row["sgst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 11, row["igst"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())
        _cell(ws, r, 12, row["cess"] or None, align="right",
              num_fmt=INR, bg=alt, border=_border())

        tot_val  += row["total_value"]
        tot_tax  += row["taxable_value"]
        tot_cgst += row["cgst"]
        tot_sgst += row["sgst"]
        tot_igst += row["igst"]
        tot_cess += row["cess"]
        r += 1

    _total_row(ws, r, "TOTAL", 12, {
        7:  round(tot_val,  2),
        8:  round(tot_tax,  2),
        9:  round(tot_cgst, 2),
        10: round(tot_sgst, 2),
        11: round(tot_igst, 2),
        12: round(tot_cess, 2),
    })

def _write_docs_issued(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("Docs Issued (Table 13)")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 28, 18, 20, 20, 14, 14, 12, 40])

    r = _title_block(ws, 1,
                     "DOCUMENTS ISSUED DURING THE PERIOD",
                     9,
                     subtitle=f"GSTR-1 Table 13  |  Period: {period}  |  Cancelled documents cannot be known from invoices — enter them on the portal",
                     table_ref="Table 13")
    r = _col_headers(ws, r, ["#", "Document Type", "Series", "From", "To", "Span", "Found", "Missing", "Missing numbers"])
    ws.freeze_panes = f"A{r}"

    for i, row in enumerate(rows, 1):
        alt = C_ROW_ALT if i % 2 == 0 else None
        missing = row.get("missing_numbers") or []
        gap_bg = C_AMBER_BG if missing else alt
        ws.row_dimensions[r].height = 18
        _cell(ws, r, 1, i, align="center", size=8, bg=alt, border=_border())
        _cell(ws, r, 2, row.get("doc_type"), bg=alt, border=_border())
        _cell(ws, r, 3, row.get("series"), bg=alt, border=_border())
        _cell(ws, r, 4, row.get("from"), bg=alt, border=_border())
        _cell(ws, r, 5, row.get("to"), bg=alt, border=_border())
        _cell(ws, r, 6, row.get("total_number"), align="center", bg=alt, border=_border())
        _cell(ws, r, 7, row.get("documents_found"), align="center", bg=alt, border=_border())
        _cell(ws, r, 8, len(missing), align="center", bg=gap_bg, border=_border())
        _cell(ws, r, 9, ", ".join(str(m) for m in missing[:15]) + (" …" if len(missing) > 15 else ""),
              bg=gap_bg, border=_border())
        r += 1

def _write_exceptions(wb: openpyxl.Workbook, rows: list[dict], period: str) -> None:
    ws = wb.create_sheet("Exceptions")
    ws.sheet_view.showGridLines = False
    _set_widths(ws, [4, 14, 18, 12, 18, 22, 16, 14, 70])

    r = _title_block(ws, 1,
                     "DOCUMENTS NOT PLACED IN ANY TABLE",
                     9,
                     subtitle=f"Period: {period}  |  Resolve these before filing — they are not in the totals",
                     table_ref="")
    r = _col_headers(ws, r, ["#", "Document", "Invoice No.", "Date", "Buyer GSTIN", "Buyer",
                             "Taxable (₹)", "Tax (₹)", "Reason"])
    ws.freeze_panes = f"A{r}"

    for i, row in enumerate(rows, 1):
        ws.row_dimensions[r].height = 30
        _cell(ws, r, 1, i, align="center", size=8, bg=C_RED_BG, border=_border())
        _cell(ws, r, 2, row.get("document_type"), bg=C_RED_BG, border=_border())
        _cell(ws, r, 3, row.get("invoice_number"), bg=C_RED_BG, border=_border())
        _cell(ws, r, 4, str(row.get("invoice_date") or ""), align="center", bg=C_RED_BG, border=_border())
        _cell(ws, r, 5, row.get("buyer_gstin") or "", bg=C_RED_BG, border=_border())
        _cell(ws, r, 6, row.get("buyer_name") or "", bg=C_RED_BG, border=_border())
        _cell(ws, r, 7, row.get("taxable_value"), align="right", num_fmt=INR, bg=C_RED_BG, border=_border())
        _cell(ws, r, 8, row.get("tax"), align="right", num_fmt=INR, bg=C_RED_BG, border=_border())
        _cell(ws, r, 9, row.get("reason"), wrap=True, bg=C_RED_BG, border=_border())
        r += 1

def write_gstr1_xlsx(
    gstr1:       dict,
    output_path: Path | str,
) -> None:
    path   = Path(output_path)
    wb     = openpyxl.Workbook()
    wb.remove(wb.active)

    period = gstr1.get("period_label") or "—"
    b2b    = gstr1.get("b2b",         [])
    b2c    = gstr1.get("b2c_large",   [])
    b2cs   = gstr1.get("b2c_small",   [])
    cdnr   = gstr1.get("cdn_registered",   [])
    cdnur  = gstr1.get("cdn_unregistered", [])
    nil    = gstr1.get("nil_rated",   {})
    hsn    = gstr1.get("hsn_summary", [])
    docs   = gstr1.get("documents_issued", [])
    exc    = gstr1.get("exceptions", [])

    _write_cover(wb, gstr1)
    _write_b2b(wb, b2b, period)
    _write_b2c_large(wb, b2c, period)
    _write_b2c_small(wb, b2cs, period)
    _write_nil_exempt(wb, nil, period)
    _write_cdn(wb, cdnr, cdnur, period)
    _write_hsn_summary(wb, hsn, period)
    if docs:
        _write_docs_issued(wb, docs, period)
    if exc:
        _write_exceptions(wb, exc, period)

    wb.active = wb["Cover"]
    wb.save(path)

    t = gstr1.get("totals", {})
    print(
        f"  GSTR-1 saved → {path}\n"
        f"    Period: {period}  |  B2B: {len(b2b)} invoices  "
        f"|  HSN rows: {len(hsn)}  |  Warnings: {len(gstr1.get('warnings', []))}\n"
        f"    Total taxable: ₹{t.get('total_taxable', 0):,.2f}  "
        f"|  Total tax: ₹{t.get('total_tax', 0):,.2f}"
    )
