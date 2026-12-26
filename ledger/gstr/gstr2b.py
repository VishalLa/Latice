"""Parse GSTR-2B data and reconcile supplier documents with purchase books.

Reconciliation output records matched, mismatched, probable, and unmatched
documents; ITC availability and eligibility; prior claim/disallow state; and
claim deadlines. It does not itself post a claim to the persistent ledger.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Any, Optional, Dict, List

from schema.tds_schema import Doc2B, Gstr2b
from ..utils.helper import (
    HEADS,
    _is_output,
    _safe,
    _d,
    _canonical_taxable_amount,
    _fmt_date,
    _parse_date,
    _r2,
    head_values,
    norm_number
)


class GSTR2BReconciler:
    """Parse a GSTR-2B payload and compare it with normalized purchase bills."""
    
    _BLOCKED: list[tuple[str, str]] = [
        ("catering", "17(5)(b)(i) food, beverages, outdoor catering"),
        ("food and beverage", "17(5)(b)(i) food, beverages, outdoor catering"),
        ("food beverage", "17(5)(b)(i) food, beverages, outdoor catering"),
        ("restaurant", "17(5)(b)(i) food, beverages, outdoor catering"),
        ("meals", "17(5)(b)(i) food, beverages, outdoor catering"),
        ("beauty", "17(5)(b)(i) beauty treatment / cosmetic services"),
        ("cosmetic surgery", "17(5)(b)(i) beauty treatment / cosmetic services"),
        ("plastic surgery", "17(5)(b)(i) beauty treatment / cosmetic services"),
        ("salon", "17(5)(b)(i) beauty treatment / cosmetic services"),
        ("club membership", "17(5)(b)(ii) membership of a club, health or fitness centre"),
        ("health club", "17(5)(b)(ii) membership of a club, health or fitness centre"),
        ("gym membership", "17(5)(b)(ii) membership of a club, health or fitness centre"),
        ("fitness", "17(5)(b)(ii) membership of a club, health or fitness centre"),
        ("life insurance", "17(5)(b)(iii) life / health insurance (unless obligatory by law)"),
        ("health insurance", "17(5)(b)(iii) life / health insurance (unless obligatory by law)"),
        ("mediclaim", "17(5)(b)(iii) life / health insurance (unless obligatory by law)"),
        ("gift", "17(5)(h) gifts / free samples"),
        ("free sample", "17(5)(h) gifts / free samples"),
        ("personal use", "17(5)(g) personal consumption"),
        ("personal expense", "17(5)(g) personal consumption"),
    ]
    _REVIEW: list[tuple[str, str]] = [
        ("motor car", "17(5)(a) motor vehicles (conditional)"),
        ("motor vehicle", "17(5)(a) motor vehicles (conditional)"),
        ("car hire", "17(5)(b) rent-a-cab / vehicle hire (conditional)"),
        ("cab hire", "17(5)(b) rent-a-cab / vehicle hire (conditional)"),
        ("rent a cab", "17(5)(b) rent-a-cab / vehicle hire (conditional)"),
        ("works contract", "17(5)(c) works contract for immovable property (conditional)"),
        ("construction", "17(5)(c)/(d) construction of immovable property (conditional)"),
        ("building repair", "17(5)(c)/(d) construction of immovable property (conditional)"),
        ("travel", "17(5)(b)(iii) travel benefits to employees (conditional)"),
    ]

    def __init__(
        self, 
        books: Optional[List[dict]] = None, 
        gstr2b: Optional[Gstr2b] = None
    ) -> None:
        """Set the books and parsed return to use in subsequent reconciliation."""
        self.books = books or []
        self.gstr2b = gstr2b

    def reconcile(
        self, 
        *, 
        tolerance: float = 1.0, 
        as_on: Optional[date] = None,
        claimed: Optional[Dict[str, str]] = None, 
        disallowed: Optional[Dict[str, str]] = None,
    ) -> dict:
        """Reconcile the configured books against the configured GSTR-2B data.

        ``as_on`` controls deadline calculations. ``claimed`` and ``disallowed``
        map invoice keys to prior-period ledger status/reason.
        """
        if self.gstr2b is None:
            raise ValueError("A parsed GSTR-2B return is required for reconciliation.")
        return self._reconcile(
            books=self.books, 
            gstr2b=self.gstr2b, 
            tolerance=tolerance, 
            as_on=as_on,
            claimed=claimed, 
            disallowed=disallowed,
        )

    def _amounts(self, node: dict) -> Dict[str, float]:
        keys = ("txval", "igst", "cgst", "sgst", "cess")
        if any(k in node for k in keys):
            return {k: _safe(node.get(k)) for k in keys}
        
        total = {k: 0.0 for k in keys}
        for item in node.get("items") or node.get("itms") or []:
            det = item.get("itm_det", item)
            for k in keys:
                total[k] += _safe(
                    det.get(k) if k != "cess" else det.get("cess", det.get("csamt"))
                )
                
        return total

    def _flag(self, value: Any) -> Optional[bool]:
        if value is None or value == "":
            return None
        return str(value).strip().upper() in ("Y", "YES", "TRUE", "1")

    def parse_gstr2b(self, payload: dict) -> Gstr2b:
        """Convert supported GSTN-style JSON into the typed GSTR-2B model.

        Unsupported sections are reported in ``skipped`` and warnings rather
        than treated as reconciled documents.
        """
        if not isinstance(payload, dict):
            raise ValueError("GSTR-2B payload must be a JSON object.")
        
        root = payload.get("data", payload)
        if not isinstance(root, dict):
            raise ValueError("Not a GSTR-2B file: 'data' is not an object.")
        
        docdata = root.get("docdata", root)
        if not isinstance(docdata, dict) or not any(k in docdata for k in ("b2b", "cdnr")):
            raise ValueError("Not a GSTR-2B file: expected data.docdata.b2b (or cdnr).")

        out = Gstr2b(
            receiver_gstin=str(root.get("gstin", "")).upper(), 
            period=str(root.get("rtnprd", ""))
        )
        missing_flag = 0

        def _doc(
            kind: str, 
            section: str, 
            ctin: str, 
            name: str, 
            node: dict, 
            number: str, 
            dt: Any
        ) -> None:
            nonlocal missing_flag
            amt = self._amounts(node)
            avail = self._flag(node.get("itcavl", node.get("itc_avl")))
            if avail is None:
                missing_flag += 1
                avail = True
                
            out.docs.append(Doc2B(
                kind        = kind, 
                section     = section, 
                gstin       = ctin.upper(), 
                name        = name, 
                number      = str(number or "").strip(),
                date        = _parse_date(dt), 
                value       = _safe(node.get("val")),
                taxable     = _r2(amt["txval"]), 
                igst        = _r2(amt["igst"]), 
                cgst        = _r2(amt["cgst"]),
                sgst        = _r2(amt["sgst"]), 
                cess        = _r2(amt["cess"]),
                itc_available = avail, 
                reason      = str(node.get("rsn") or ""),
                reverse_charge = bool(self._flag(node.get("rev"))), 
                pos         = node.get("pos"),
                ims_status  = str(node.get("imsStatus") or ""),
            ))

        for blk in docdata.get("b2b") or []:
            for inv in blk.get("inv") or []:
                _doc(
                    kind    = "invoice", 
                    section = "b2b", 
                    ctin    = str(blk.get("ctin", "")), 
                    name    = str(blk.get("trdnm", "")), 
                    node    = inv,
                    number  = inv.get("inum"), 
                    dt      = inv.get("dt", inv.get("idt"))
                )
        for blk in docdata.get("cdnr") or []:
            for nt in blk.get("nt") or []:
                kind = "credit" if str(nt.get("typ", nt.get("ntty", ""))).upper() == "C" else "debit"
                _doc(
                    kind    = kind, 
                    section = "cdnr", 
                    ctin    = str(blk.get("ctin", "")), 
                    name    = str(blk.get("trdnm", "")), 
                    node    = nt,
                    number  = nt.get("ntnum", nt.get("nt_num")), 
                    dt      = nt.get("dt", nt.get("nt_dt"))
                )

        for key, value in docdata.items():
            if key not in ("b2b", "cdnr") and isinstance(value, list) and value:
                out.skipped[key] = len(value)
                
        if out.skipped:
            out.warnings.append(
                "Not reconciled (add manually to Table 4 where relevant): "
                + ", ".join(f"{k} ({n})" for k, n in sorted(out.skipped.items())) + "."
            )
            
        if missing_flag:
            out.warnings.append(f"{missing_flag} document(s) carry no ITC-availability flag; treated as available.")
            
        return out


    def itc_key(
        self, 
        gstin: Optional[str], 
        number: Optional[str], 
        kind: str, 
        vendor_name: str = ""
    ) -> str:
        g = (gstin or "").strip().upper().replace(" ", "")
        who = g or "NA:" + re.sub(r"[^A-Z0-9]", "", (vendor_name or "").upper())
        return f"{who}|{norm_number(number)}|{kind}"

    def claim_deadline(self, invoice_date: Optional[date]) -> Optional[date]:
        if invoice_date is None:
            return None
        
        fy_start = invoice_date.year if invoice_date.month >= 4 else invoice_date.year - 1
        return date(fy_start + 1, 11, 30)
    
    def _words(self, text: str) -> str:
        return " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip() + " "

    def classify_eligibility(self, description: str) -> dict:
        text = self._words(description)
        for table, category in (
            (self._BLOCKED, "blocked"), 
            (self._REVIEW, "review")
        ):
            for keyword, clause in table:
                kw = " " + re.sub(r"[^a-z0-9]+", " ", keyword.lower()).strip()
                if re.search(re.escape(kw) + r"(?:e?s)?(?= )", text):
                    return {
                        "category": category, 
                        "clause": clause, 
                        "keyword": keyword
                    }
        return {
            "category": "eligible", 
            "clause": "", 
            "keyword": ""
        }

    _RCM_TRUE = {"y", "yes", "true", "1", "rcm"}

    def _truthy(self, v: Any) -> bool:
        return str(v).strip().lower() in self._RCM_TRUE if v is not None else False

    def _book_doc(self, idx: int, bill: dict) -> dict:
        ret   = str(bill.get("return_type") or "").lower()
        kind  = "credit" if ret == "credit_note" else "debit" if ret == "debit_note" else "invoice"
        gstin = (bill.get("vendor_gstin") or "").strip().upper().replace(" ", "")
        
        desc  = " ".join(str(x) for x in (
            bill.get("account_name"), 
            bill.get("narration"), 
            bill.get("expense_type"), 
            bill.get("vendor_name"),
            " ".join(str(i.get("description", "")) for i in (bill.get("items") or []) if isinstance(i, dict)),
        ) if x)
        
        cgst, sgst, igst, cess = (
            _r2(abs(_safe(bill.get(k)))) 
            for k in ("cgst_amount", "sgst_amount", "igst_amount", "cess_amount")
        )
        
        taxable = _r2(abs(_safe(_canonical_taxable_amount(bill))))
        value   = _r2(abs(_safe(bill.get("grand_total"))) or (taxable + cgst + sgst + igst + cess))
        
        number  = str(bill.get("invoice_number") or "").strip()
        return {
            "idx"       : idx, 
            "ref"       : number or f"bill #{idx + 1}", 
            "kind"      : kind, 
            "gstin"     : gstin,
            "name"      : str(bill.get("vendor_name") or ""), 
            "number"    : number, 
            "norm"      : norm_number(number),
            "date"      : _parse_date(bill.get("invoice_date")), 
            "taxable"   : taxable, 
            "value"     : value,
            "igst"      : igst, 
            "cgst"      : cgst, 
            "sgst"      : sgst, 
            "cess"      : cess,
            "rcm"       : self._truthy(bill.get("reverse_charge", bill.get("rcm"))), 
            "desc"      : desc, 
            "bill"      : bill,
            "paid_amount": bill.get("paid_amount"), 
            "paid_date" : _parse_date(bill.get("paid_date")),
            "tax"       : _r2(igst + cgst + sgst + cess),
            "bill_id"   : bill.get("_bill_id"),
            "key"       : self.itc_key(
                gstin=gstin, 
                number=number, 
                kind=kind, 
                vendor_name=str(bill.get("vendor_name") or "")
            ),
        }

    def _heads(
        self, obj: Any, 
        sign: int = 1
    ) -> Dict[str, float]:
        return head_values(obj, sign)

    def _sum_heads(
        self, rows: List[Dict[str, float]]
    ) -> Dict[str, float]:
        return {
            h: _r2(sum((_d(r.get(h, 0)) for r in rows), _d(0))) 
            for h in HEADS
        }

    def _min_heads(
        self, a: dict, 
        b: dict
    ) -> Dict[str, float]:
        return {h: _r2(min(a[h], b[h])) for h in HEADS}

    def _reconcile(
        self,
        books: List[dict],
        gstr2b: Gstr2b,
        *,
        tolerance: float = 1.0,
        as_on: Optional[date] = None,
        claimed: Optional[Dict[str, str]] = None,
        disallowed: Optional[Dict[str, str]] = None,
    ) -> dict:
        today = as_on or date.today()
        warnings: List[str] = list(gstr2b.warnings)

        docs       = [self._book_doc(i, b) for i, b in enumerate(b for b in books if not _is_output(b))]
        no_gstin   = [d for d in docs if not d["gstin"]]
        nil_tax    = [d for d in docs if d["gstin"] and d["tax"] == 0]
        matchable  = [d for d in docs if d["gstin"] and d["tax"] > 0 and d["value"] > 0]
        zero_value = [d for d in docs if d["value"] <= 0]

        pool = list(gstr2b.docs)
        used: set[int] = set()
        pairs: List[tuple[dict, Doc2B, str]] = []

        def _take(book: dict, cand: Doc2B, basis: str) -> None:
            used.add(id(cand))
            pairs.append((book, cand, basis))

        def _free(cands: list[Doc2B]) -> list[Doc2B]:
            return [c for c in cands if id(c) not in used]

        def _closeness(book: dict, cand: Doc2B) -> float:
            return abs(book["taxable"] - cand.taxable) + abs(book["tax"] - cand.tax)

        left: List[dict] = []
        for book in matchable:
            cands = [
                c 
                for c in _free(pool) 
                if (
                    c.gstin == book["gstin"] and 
                    norm_number(c.number) == book["norm"] and 
                    c.kind == book["kind"]
                )
            ]
            if book["norm"] and cands:
                _take(
                    book=book, 
                    cand=min(cands, key=lambda c: _closeness(book, c)), 
                    basis="exact"
                )
            else:
                left.append(book)

        def _pass(books_left: List[dict], pick, basis: str) -> List[dict]:
            rest = []
            for book in books_left:
                cand = pick(book)
                if cand is not None:
                    _take(
                        book=book, 
                        cand=cand, 
                        basis=basis
                    )
                else:
                    rest.append(book)
            return rest

        def _same_total(book: dict, cand: Doc2B) -> bool:
            return (
                abs(book["taxable"] - cand.taxable) <= tolerance and 
                abs(book["tax"] - cand.tax) <= tolerance
            )

        def _pick_gstin_differs(book: dict) -> Optional[Doc2B]:
            c = [
                x 
                for x in _free(pool) 
                if (
                    x.gstin != book["gstin"] and
                    x.gstin[2:12] == book["gstin"][2:12] and
                    norm_number(x.number) == book["norm"] and
                    x.kind == book["kind"] and
                    book["norm"])
            ]
            return c[0] if c else None

        def _pick_similar(book: dict) -> Optional[Doc2B]:
            c = [
                x 
                for x in _free(pool) 
                if (
                    x.gstin == book["gstin"] and
                    x.kind == book["kind"] and
                    _same_total(book, x) and
                    book["norm"] and
                    SequenceMatcher(None, book["norm"], norm_number(x.number)).ratio() >= 0.8
                )
            ]
            return (
                max(c, key=lambda x: SequenceMatcher(None, book["norm"], norm_number(x.number)).ratio()) 
                if c else None
            )

        def _pick_amount_date(book: dict) -> Optional[Doc2B]:
            c = [
                x 
                for x in _free(pool) 
                if (
                    x.gstin == book["gstin"] and
                    x.kind == book["kind"] and
                    _same_total(book, x) and
                    book["date"] and
                    x.date and
                    abs((book["date"] - x.date).days) <= 3
                )
            ]
            return c[0] if c else None

        def _pick_number_only(book: dict) -> Optional[Doc2B]:
            c = [
                x 
                for x in _free(pool) 
                if (
                    x.kind == book["kind"] and
                    len(book["norm"]) >= 5 and
                    norm_number(x.number) == book["norm"] and
                    _same_total(book, x)
                )
            ]
            return c[0] if len(c) == 1 else None

        left = _pass(left, _pick_gstin_differs, "gstin_differs")
        left = _pass(left, _pick_similar, "similar_number")
        left = _pass(left, _pick_amount_date, "amount_date")
        left = _pass(left, _pick_number_only, "number_only")

        rows: List[dict] = []

        def _row(
            status: str, 
            book: Optional[dict], 
            cand: Optional[Doc2B], 
            basis: str = ""
        ) -> dict:
            ref_doc = cand or book
            kind = (book or {}).get("kind") or cand.kind
            sign = -1 if kind == "credit" else 1
            category = self.classify_eligibility(book["desc"]) if book else {
                "category": "eligible", 
                "clause": "", 
                "keyword": ""
            }
            d = (book or {}).get("date") or (cand.date if cand else None)
            deadline = self.claim_deadline(d)
            row = {
                "status"        : status, 
                "match_basis"   : basis,
                "kind"          : kind,
                "gstin"         : (book or {}).get("gstin") or cand.gstin,
                "vendor"        : (book or {}).get("name") or (cand.name if cand else ""),
                "number"        : (book or {}).get("number") or (cand.number if cand else ""),
                "date"          : _fmt_date(d), 
                "books"         : None, 
                "gstr2b"        : None, 
                "diff"          : None,
                "itc_available" : cand.itc_available if cand else None,
                "reason"        : cand.reason if cand else "", 
                "reverse_charge": cand.reverse_charge if cand else False,
                "eligibility"   : category,
                "claimable"     : {h: 0.0 for h in HEADS}, 
                "potential"     : {h: 0.0 for h in HEADS},
                "claim_deadline": _fmt_date(deadline),
                "days_to_deadline": (deadline - today).days if deadline else None,
                "notes"         : [],
            }
            row["key"] = book["key"] if book else self.itc_key(
                gstin=cand.gstin, 
                number=cand.number, 
                kind=cand.kind, 
                vendor_name=cand.name
            )
            row["key_2b"] = self.itc_key(cand.gstin, cand.number, cand.kind, cand.name) if cand else None
            row["value"]  = (book or {}).get("value") or (cand.value if cand else 0.0)
            row["_bill_id"] = book["bill_id"] if book else None
            if book:
                row["books"] = {
                    "taxable": book["taxable"], 
                    "value": book["value"], 
                    **{h: book[h] for h in HEADS}
                }
                row["_book_idx"] = book["idx"]
            if cand:
                row["gstr2b"] = {
                    "taxable": cand.taxable, 
                    "value": cand.value, 
                    **{h: getattr(cand, h) for h in HEADS}
                }
            if book and cand:
                row["diff"] = {
                    "taxable": _r2(book["taxable"] - cand.taxable),
                    **{h: _r2(book[h] - getattr(cand, h)) for h in HEADS},
                    "date_days": (book["date"] - cand.date).days if book["date"] and cand.date else None,
                }
            row["_sign"] = sign
            return row

        for book, cand, basis in pairs:
            diffs = [abs(book["taxable"] - cand.taxable)] + [abs(book[h] - getattr(cand, h)) for h in HEADS]
            
            if basis != "exact":
                status = "probable"
            elif max(diffs) > tolerance:
                status = "mismatch"
            else:
                status = "matched"
                
            row = _row(
                status=status, 
                book=book, 
                cand=cand,
                basis=basis
            )
            within = self._min_heads(
                a = {h: book[h] for h in HEADS}, 
                b = {h: getattr(cand, h) for h in HEADS}
            )
            
            if cand.reverse_charge:
                row["notes"].append("Reverse-charge supply: tax is payable by you (Table 3.1(d)); credit follows in 4(A)(3).")
            elif not cand.itc_available:
                row["notes"].append(f"2B marks ITC not available{(' (reason ' + cand.reason + ')') if cand.reason else ''}.")
            elif status in ("matched", "mismatch"):
                row["claimable"] = within
            else:
                row["potential"] = within
                
            if status == "mismatch":
                row["notes"].append("Amounts differ from 2B — the lower figure per head is claimable.")
                
            if status == "probable":
                labels = {
                    "gstin_differs" : "supplier GSTIN differs (same PAN)", 
                    "similar_number": "invoice number differs slightly",
                    "amount_date": "invoice number differs; amounts and date match", 
                    "number_only": "different supplier; number and amounts match"
                }
                row["notes"].append(f"Probable match — {labels.get(basis, basis)}. Confirm before claiming.")
                
            if cand.date and book["date"] and cand.date != book["date"]:
                row["notes"].append(f"Invoice date differs ({_fmt_date(book['date'])} in books vs {_fmt_date(cand.date)} in 2B).")
                
            if cand.ims_status in ("R", "P"):
                row["notes"].append(f"IMS status '{cand.ims_status}' (rejected/pending) on the portal.")
                
            rows.append(row)

        for book in left:
            row = _row(
                status="not_in_2b",
                book=book,
                cand=None
            )
            row["potential"] = {h: book[h] for h in HEADS}
            row["notes"].append("Not in GSTR-2B: ITC cannot be claimed until the supplier reports it (section 16(2)(aa)).")
            
            if row["days_to_deadline"] is not None and row["days_to_deadline"] < 0:
                row["notes"].append("The section 16(4) claim deadline for this invoice has passed.")
                
            rows.append(row)

        for cand in _free(pool):
            row = _row(
                status="not_in_books", 
                book=None, 
                cand=cand
            )
            row["potential"] = {h: getattr(cand, h) for h in HEADS} if cand.itc_available else {h: 0.0 for h in HEADS}
            row["notes"].append("In GSTR-2B but not in your books — book the purchase if genuine, or ignore if it is not yours.")
            rows.append(row)

        for row in rows:
            if (
                row["status"] not 
                in ("matched", "mismatch") or
                row["kind"] != "invoice" or
                row["reverse_charge"]
            ):
                continue
            
            book = next(b for b in matchable if b["idx"] == row["_book_idx"])
            inv_date = book["date"]
            if not inv_date:
                continue
            
            day_181 = inv_date + timedelta(days=181)
            paid = book["paid_amount"]
            
            if paid is not None and _safe(paid) + tolerance >= book["value"]:
                row["payment"] = {
                    "state": "paid", 
                    "day_181": _fmt_date(day_181)
                }
            elif paid is not None:
                row["payment"] = {
                    "state": "part_paid", 
                    "unpaid_fraction": round(1 - _safe(paid) / book["value"], 6), 
                    "day_181": _fmt_date(day_181)
                }
            else:
                row["payment"] = {
                    "state": "unknown", 
                    "day_181": _fmt_date(day_181)
                }
            row["payment"]["overdue"] = day_181 <= today and row["payment"]["state"] != "paid"

        claimed, disallowed = claimed or {}, disallowed or {}
        hidden = {
            "already_claimed": 0, 
            "disallowed": 0
        }
        kept: List[dict] = []
        for row in rows:
            keys = {row["key"], row["key_2b"]} - {None}
            
            was_claimed   = next((claimed[k] for k in keys if k in claimed), None)
            was_ruled_out = next((disallowed[k] for k in keys if k in disallowed), None)
            
            if row["status"] == "not_in_2b" and (was_claimed or was_ruled_out):
                hidden["already_claimed" if was_claimed else "disallowed"] += 1
                continue
            
            if row["status"] in ("matched", "mismatch", "probable", "not_in_books") and (was_claimed or was_ruled_out):
                row["status"] = "already_claimed" if was_claimed else "previously_disallowed"
                row["ledger"] = was_claimed or was_ruled_out
                row["claimable"] = {h: 0.0 for h in HEADS}
                row["potential"] = {h: 0.0 for h in HEADS}
                
                row["notes"].append(
                    f"Already claimed in {was_claimed} — do not claim it again." if was_claimed
                    else f"Previously disallowed: {was_ruled_out}."
                )
                
            kept.append(row)
        rows = kept

        totals = self._totals(rows)
        if no_gstin:
            warnings.append(
                f"{len(no_gstin)} purchase bill(s) have no supplier GSTIN and cannot be in GSTR-2B (unregistered "
                f"suppliers; check reverse charge)."
            )
        if zero_value:
            warnings.append(f"{len(zero_value)} purchase bill(s) have no value (extraction failed?) and were skipped.")

        summary: Dict[str, dict] = {}
        for r in rows:
            s = summary.setdefault(r["status"], {
                "count": 0, 
                "books_tax": 0.0, 
                "gstr2b_tax": 0.0
            })
            s["count"] += 1
            s["books_tax"]  = _r2(s["books_tax"]  + (sum(r["books"][h]  for h in HEADS) if r["books"]  else 0) * r["_sign"])
            s["gstr2b_tax"] = _r2(s["gstr2b_tax"] + (sum(r["gstr2b"][h] for h in HEADS) if r["gstr2b"] else 0) * r["_sign"])

        return {
            "period"        : gstr2b.period, 
            "receiver_gstin": gstr2b.receiver_gstin, 
            "as_on"         : _fmt_date(today),
            "rows"          : rows, 
            "summary"       : summary, 
            "totals"        : totals, 
            "ledger_hidden" : hidden,
            "not_matchable" : {
                "no_gstin" : [self._slim(d) for d in no_gstin], 
                "nil_tax"  : [self._slim(d) for d in nil_tax],
            },
            "documents" : {
                "books" : len(docs), 
                "gstr2b": len(gstr2b.docs), 
                "matchable_books": len(matchable)
            },
            "warnings": warnings,
        }

    def _slim(self, d: dict) -> dict:
        return {
            "number" : d["number"], 
            "vendor" : d["name"], 
            "gstin"  : d["gstin"], 
            "date"   : _fmt_date(d["date"]),
            "taxable": d["taxable"], 
            "value"  : d["value"], 
            "rcm"    : d["rcm"], 
            "description": d["desc"][:120],
            **{h: d[h] for h in HEADS}, 
            "_idx"   : d["idx"]
            }

    def _totals(self, rows: List[dict]) -> dict:
        def signed(key: str, statuses: tuple[str, ...], pred=lambda r: True) -> Dict[str, float]:
            return self._sum_heads([
                self._heads(r[key], r["_sign"]) 
                for r in rows 
                if r["status"] in statuses and pred(r)
            ])

        available = [
            r 
            for r in rows 
            if r["gstr2b"] and r["itc_available"] and not r["reverse_charge"]
        ]
        return {
            "gstr2b_itc_available": self._sum_heads([self._heads(r["gstr2b"], r["_sign"]) for r in available]),
            "claimable"           : signed(key="claimable", statuses=("matched", "mismatch", "probable", "not_in_2b", "not_in_books")),
            "probable_potential"  : signed(key="potential", statuses=("probable",)),
            "unbooked_potential"  : signed(key="potential", statuses=("not_in_books",)),
            "at_risk_not_in_2b"   : signed(key="potential", statuses=("not_in_2b",)),
            "blocked_in_claimable": self._sum_heads([
                self._heads(r["claimable"], r["_sign"]) 
                for r in rows if r["eligibility"]["category"] == "blocked"
            ]),
        }

