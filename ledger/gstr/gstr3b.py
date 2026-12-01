"""Build GSTR-3B liability, ITC, payment, and review workings.

The builder combines GSTR-1 outward liability with purchase-book/GSTR-2B
reconciliation, opening credit, prior ITC ledger decisions, and payment data.
Its output is a set of draft workings; filing and ledger commitment are handled
by the service layer.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Optional

from ..utils.gst_states import normalize_pos
from ..utils.helper import (
    HEADS,
    _d,
    _fmt_date,
    _parse_date,
    _r2,
    _is_output,
    add_heads as _add,
    head_values as _heads,
    subtract_heads as _sub,
    total_heads as _total,
    zero_heads as zero,
)
from .gstr2b import GSTR2BReconciler
from .itc_ledger import reclaim_candidates, rule37_scan

RULE_86B_LIMIT = 5_000_000.0

_RCM_HINTS: list[tuple[str, str, str]] = [
    ("goods transport", "Goods transport agency (GTA)", "5% (or 18% if the GTA charges ITC-eligible rate)"),
    ("gta", "Goods transport agency (GTA)", "5% (or 18%)"),
    ("freight", "Goods transport agency (GTA)", "5% (or 18%)"),
    ("lorry", "Goods transport agency (GTA)", "5% (or 18%)"),
    ("advocate", "Legal services by an advocate", "18%"),
    ("legal service", "Legal services by an advocate", "18%"),
    ("legal fee", "Legal services by an advocate", "18%"),
    ("sponsorship", "Sponsorship services", "18%"),
    ("director fee", "Services by a director (non-salary)", "18%"),
    ("director sitting", "Services by a director (non-salary)", "18%"),
]

def _row_decision(
    row: dict, 
    action: str, 
    amounts: dict, 
    reason: str = "", 
    source: str = "2b"
) -> dict:
    when = _parse_date(row["date"])
    return {
        "action"    : action, 
        "key"       : row["key"], 
        "kind"      : row["kind"], 
        "gstin"     : row["gstin"], 
        "vendor"    : row["vendor"],
        "number"    : row["number"], 
        "invoice_date" : when.isoformat() if when else None,
        "invoice_value": row.get("value", 0.0), 
        "amounts"   : {h: float(amounts.get(h, 0) or 0) for h in HEADS},
        "reason"    : reason, 
        "bill_id"   : row.get("_bill_id"), 
        "source"    : source,
    }

def _hint_text(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip() + " "

def set_off(liability: dict[str, float], credit: dict[str, float]) -> dict:
    """Apply available GST credits to liabilities using statutory set-off order."""
    L = {h: _d(liability.get(h, 0)) for h in HEADS}
    C = {h: _d(credit.get(h, 0)) for h in HEADS}
    flows: list[dict] = []

    def use(src: str, dst: str) -> None:
        amount = min(C[src], L[dst])
        if amount > 0:
            C[src] -= amount
            L[dst] -= amount
            flows.append({
                "credit": src, 
                "against": dst, 
                "amount": _r2(amount)
            })

    use("igst", "igst")
    use("cgst", "cgst")
    use("sgst", "sgst")
    use("igst", "cgst")
    use("igst", "sgst")
    use("cgst", "igst")
    use("sgst", "igst")
    use("cess", "cess")

    return {
        "flows": flows,
        "cash_payable": {h: _r2(L[h]) for h in HEADS},
        "closing_credit": {h: _r2(C[h]) for h in HEADS},
    }

class GSTR3BBuilder:
    """Calculate GSTR-3B tables and explain the decisions behind each amount.

    ``gstr1`` supplies outward-supply liability. ``books`` and optional
    ``recon`` supply inward purchase and GSTR-2B data. Options control
    uncertain ITC, opening credit, reversals, Rule 86B, and automatic reclaim.
    ``build`` returns tables, decisions, payment calculations, and warnings.
    """

    def __init__(
        self,
        *,
        gstr1       : dict,
        books       : list[dict],
        recon       : Optional[dict] = None,
        own_state   : Optional[str] = None,
        period_start: Optional[date] = None,
        period_end  : Optional[date] = None,
        opening_credit : Optional[dict] = None,
        accept_probable: bool = False,
        include_unbooked_2b: bool = False,
        rule_86b    : Optional[bool] = None,
        reclaim     : Optional[dict] = None,
        ledger_states   : Optional[dict] = None,
        payments_by_bill: Optional[dict] = None,
        auto_reclaim: bool = False,
    ) -> None:
        """Store source data and filing options for one reporting period."""
        self.gstr1 = gstr1
        self.gstr2b_reconciler = GSTR2BReconciler()
        self.books = books
        self.recon = recon
        
        self.own_state = own_state or gstr1.get("supplier_state")
        
        self.period_start = period_start
        self.period_end = period_end
        
        self.opening = {h: float((opening_credit or {}).get(h, 0) or 0) for h in HEADS}
        
        self.accept_probable = accept_probable
        self.include_unbooked = include_unbooked_2b
        self.rule_86b = rule_86b
        
        self.reclaim = {h: float((reclaim or {}).get(h, 0) or 0) for h in HEADS}
        self.ledger_states = ledger_states or {}
        self.payments_by_bill = payments_by_bill or {}
        
        self.auto_reclaim = auto_reclaim
        self._rcm_decisions: list[dict] = []


    def _table_3_1(self, warnings: list[str]) -> dict:
        t = self.gstr1.get("totals", {})
        nil = self.gstr1.get("nil_rated", {}) or {}
        a = {
            "taxable": _r2(t.get("total_taxable", 0)), 
            "igst": _r2(t.get("total_igst", 0)),
            "cgst": _r2(t.get("total_cgst", 0)), 
            "sgst": _r2(t.get("total_sgst", 0)), 
            "cess": _r2(t.get("total_cess", 0))
        }
        if any(a[h] < 0 for h in HEADS):
            warnings.append(
                "Net output tax is negative for at least one head (credit notes exceed supplies); "
                "treated as nil for payment — adjust against the next period."
            )
        exc = len(self.gstr1.get("exceptions") or [])
        
        if exc:
            warnings.append(f"GSTR-1 has {exc} document(s) in exceptions; outward liability may be understated until resolved.")
            
        if (self.gstr1.get("reconciliation") or {}).get("balanced") is False:
            warnings.append("The GSTR-1 reconciliation does not balance — do not rely on these figures.")
            
        return {
            "a_taxable": a,
            "b_zero_rated": {
                "taxable": 0.0, 
                **zero()
            },
            "c_nil_exempt": {
                "taxable": _r2(_d(nil.get("total_nil", 0)) + _d(nil.get("total_exempt", 0)))
            },
            "e_non_gst": {
                "taxable": _r2(nil.get("total_non_gst", 0))
            },
        }


    def _table_3_2(self) -> dict:
        by_pos: dict[str, dict] = {}

        def add(
            pos: Optional[str], 
            taxable: float, 
            igst: float, 
            label: str
        ) -> None:
            key = pos or "??"
            row = by_pos.setdefault(key, {
                "pos_code": pos, 
                "place_of_supply": label or "Unknown", 
                "taxable": 0.0, 
                "igst"   : 0.0
            })
            row["taxable"] = _r2(row["taxable"] + taxable)
            row["igst"] = _r2(row["igst"] + igst)

        for r in self.gstr1.get("b2c_large") or []:
            add(
                pos=r.get("pos_code"), 
                taxable=r.get("taxable_value", 0), 
                igst=r.get("igst", 0), 
                label=r.get("place_of_supply")
            )
            
        for r in self.gstr1.get("b2c_small") or []:
            if r.get("supply_type") == "INTER":
                add(
                    pos=r.get("pos_code"), 
                    taxable=r.get("taxable_value", 0), 
                    igst=r.get("igst", 0), 
                    label=r.get("place_of_supply")
                )
                
        for r in self.gstr1.get("cdn_unregistered") or []:
            sign = -1 if str(r.get("note_type")).upper() == "C" else 1
            add(
                pos=r.get("pos_code"), 
                taxable=sign * r.get("taxable_value", 0), 
                igst=sign * r.get("igst", 0), 
                label=r.get("place_of_supply")
            )
        return {
            "unregistered": sorted(by_pos.values(), key=lambda x: str(x["pos_code"])),
            "composition": [], 
            "uin_holders": [],
            "note": "Supplies to composition taxpayers and UIN holders cannot be told apart from other registered buyers; enter them manually.",
        }


    def _book_docs(self) -> list[dict]:
        return [
            self.gstr2b_reconciler._book_doc(i, b) 
            for i, b in enumerate(b for b in self.books if not _is_output(b))
        ]


    def _in_period(self, doc: dict) -> bool:
        if self.period_start is None or self.period_end is None or doc["date"] is None:
            return True
        return self.period_start <= doc["date"] <= self.period_end


    def _supply_is_inter(self, pos_text: Any, gstin: str) -> tuple[bool, bool]:
        code = normalize_pos(pos_text) if pos_text else None
        if not code and gstin and len(gstin) >= 2:
            code = gstin[:2]
        if code and self.own_state:
            return code != self.own_state, True
        return False, False


    def _rcm(
        self, 
        docs: list[dict], 
        warnings: list[str]
    ) -> tuple[dict, list[dict], list[dict]]:
        liability = zero()
        taxable = 0.0
        unrated: list[dict] = []
        in_2b_rcm_idx: set[int] = set()
        self._rcm_decisions = []

        if self.recon:
            for row in self.recon["rows"]:
                if row["reverse_charge"] and row["gstr2b"]:
                    sign = row["_sign"]
                    liability = _add(liability, _heads(row["gstr2b"], sign))
                    taxable += sign * row["gstr2b"]["taxable"]
                    self._rcm_decisions.append(_row_decision(
                        row=row, 
                        action="claim", 
                        amounts=_heads(row["gstr2b"]), 
                        reason="Reverse charge — ITC after cash payment", 
                        source="rcm"
                    ))
                    if row.get("_book_idx") is not None:
                        in_2b_rcm_idx.add(row["_book_idx"])

        for d in docs:
            if not d["rcm"] or d["idx"] in in_2b_rcm_idx:
                continue
            
            sign = -1 if d["kind"] == "credit" else 1
            base = d["taxable"] or d["value"]
            rate = d["bill"].get("rcm_rate")
            
            if d["tax"] > 0:
                heads = {h: d[h] for h in HEADS}
                
            elif rate not in (None, ""):
                inter, certain = self._supply_is_inter(d["bill"].get("place_of_supply"), d["gstin"])
                if not certain:
                    warnings.append(f"{d['ref']}: reverse charge supply type (inter/intra-state) unknown; assumed intra-state.")
                    
                tax = _r2(base * float(rate) / 100)
                heads = {"igst": tax, "cgst": 0.0, "sgst": 0.0, "cess": 0.0} if inter \
                   else {"igst": 0.0, "cgst": _r2(tax / 2), "sgst": _r2(tax - _r2(tax / 2)), "cess": 0.0}
            else:
                unrated.append({
                    "number": d["number"], 
                    "vendor": d["name"], 
                    "date"  : _fmt_date(d["date"]),
                    "taxable": base, 
                    "reason": "Flagged as reverse charge but no rate (rcm_rate) or tax given."
                })
                continue
            liability = _add(liability, {h: heads[h] * sign for h in HEADS})
            taxable += sign * base
            self._rcm_decisions.append({
                "action"    : "claim", 
                "key"       : d["key"], 
                "kind"      : d["kind"], 
                "gstin"     : d["gstin"], 
                "vendor"    : d["name"],
                "number"    : d["number"], 
                "invoice_date" : d["date"].isoformat() if d["date"] else None,
                "invoice_value": d["value"], 
                "amounts"   : {h: float(heads[h]) for h in HEADS},
                "reason"    : "Reverse charge — ITC after cash payment", 
                "bill_id"   : d["bill_id"], 
                "source"    : "rcm"
            })

        suspected: list[dict] = []
        for d in docs:
            if d["gstin"] or d["rcm"]:
                continue
            
            text = _hint_text(d["desc"])
            for keyword, category, rate_hint in _RCM_HINTS:
                if re.search(r" " + re.escape(keyword) + r"(?:e?s)?(?= )", text):
                    suspected.append({
                        "number"    : d["number"], 
                        "vendor"    : d["name"], 
                        "date"      : _fmt_date(d["date"]),
                        "taxable"   : d["taxable"] or d["value"], 
                        "category"  : category,
                        "likely_rate": rate_hint,
                        "note"      : "Unregistered supplier, no GST charged: reverse charge may apply — confirm and flag the bill."
                    })
                    break
        return {"taxable": _r2(taxable), **liability}, unrated, suspected


    def _table_4(
        self, 
        docs: list[dict], 
        rcm: dict, 
        warnings: list[str]
    ) -> tuple[dict, dict]:
        review: dict[str, Any] = {
            "itc_at_risk_not_in_2b": [], 
            "probable_matches"     : [], 
            "unbooked_in_2b"       : [], 
            "blocked_credit"       : [],
            "possibly_blocked"     : [], 
            "rule_37": {
                "due_now"        : [], 
                "overdue_earlier": [], 
                "payment_unknown": []
            },
            "claim_deadlines"      : [], 
            "already_claimed"      : [], 
            "reclaim_candidates"   : [],
        }
        decisions: list[dict] = []
        reversal_blocked = zero()
        reversal_other = zero()
        reversal_detail: list[dict] = []
        a5 = zero()
        ineligible_2b = zero()
        basis = "gstr2b"

        def slim(row: dict, amounts: dict, extra: str = "") -> dict:
            return {
                "number": row["number"], 
                "vendor": row["vendor"], 
                "gstin" : row["gstin"], 
                "date"  : row["date"],
                "kind"  : row["kind"], 
                "amounts": amounts, 
                "note"  : extra or (row["notes"][0] if row["notes"] else "")
            }

        if self.recon:
            for row in self.recon["rows"]:
                sign = row["_sign"]
                st = row["status"]
                if row["gstr2b"] and not row["reverse_charge"]:
                    if row["itc_available"]:
                        a5 = _add(a5, _heads(row["gstr2b"], sign))
                    else:
                        ineligible_2b = _add(ineligible_2b, _heads(row["gstr2b"], sign))
                    
                avail = row["gstr2b"] and row["itc_available"] and not row["reverse_charge"]
                cat = row["eligibility"]["category"]

                if st in ("already_claimed", "previously_disallowed"):
                    if avail:
                        amt = _heads(row["gstr2b"], sign)
                        why = f"Already claimed in {row['ledger']}" if st == "already_claimed" else f"Previously disallowed: {row['ledger']}"
                        reversal_other = _add(reversal_other, amt)
                        reversal_detail.append({
                            "table"  : "4(B)(2)", 
                            "reason" : why + " — not claimed again",
                            "number" : row["number"], 
                            "vendor" : row["vendor"], 
                            "amounts": amt
                        })
                        review["already_claimed"].append(slim(row, amt, why))
                    continue

                if cat == "blocked" and row["books"]:
                    review["blocked_credit"].append(slim(row, _heads(row["books"], sign), row["eligibility"]["clause"]))
                    decisions.append(_row_decision(
                        row=row, 
                        action="disallow", 
                        amounts=zero(), 
                        reason="Blocked credit — " + row["eligibility"]["clause"], 
                        source="books"
                    ))
                    if avail:
                        amt = _heads(row["gstr2b"], sign)
                        reversal_blocked = _add(reversal_blocked, amt)
                        reversal_detail.append({
                            "table"  : "4(B)(1)", 
                            "reason" : "Blocked credit — " + row["eligibility"]["clause"],
                            "number" : row["number"], 
                            "vendor" : row["vendor"], 
                            "amounts": amt})
                    continue
                if cat == "review" and row["books"]:
                    review["possibly_blocked"].append(slim(row, _heads(row["books"], sign), row["eligibility"]["clause"]))

                if not avail:
                    if st == "not_in_2b":
                        review["itc_at_risk_not_in_2b"].append(slim(row, _heads(row["potential"], sign)))
                    if row["gstr2b"] and row["itc_available"] is False and not row["reverse_charge"] and st in ("matched", "mismatch"):
                        decisions.append(_row_decision(
                            row=row, 
                            action="disallow", 
                            amounts=zero(),
                            reason="GSTR-2B: ITC not available" + (f" (reason {row['reason']})" if row["reason"] else "")
                        ))
                    continue

                full = _heads(row["gstr2b"], sign)
                if st == "mismatch":
                    claim = _heads(row["claimable"], sign)
                    excess = _sub(full, claim)
                    if _total(excess):
                        reversal_other = _add(reversal_other, excess)
                        reversal_detail.append({
                            "table": "4(B)(2)", 
                            "reason": "Books amount lower than GSTR-2B (claim the lower)",
                            "number": row["number"], 
                            "vendor": row["vendor"], 
                            "amounts": excess
                        })
                elif st == "probable":
                    review["probable_matches"].append(slim(row, _heads(row["potential"], sign)))
                    if not self.accept_probable:
                        reversal_other = _add(reversal_other, full)
                        reversal_detail.append({
                            "table": "4(B)(2)", 
                            "reason": "Probable match not yet confirmed",
                            "number": row["number"], 
                            "vendor": row["vendor"], 
                            "amounts": full
                        })
                elif st == "not_in_books":
                    review["unbooked_in_2b"].append(slim(row, full))
                    if not self.include_unbooked:
                        reversal_other = _add(reversal_other, full)
                        reversal_detail.append({
                            "table": "4(B)(2)", 
                            "reason": "In GSTR-2B but not in your books — not claimed",
                            "number": row["number"], 
                            "vendor": row["vendor"], 
                            "amounts": full
                        })

                if st in ("matched", "mismatch"):
                    decisions.append(_row_decision(
                        row=row, 
                        action="claim", 
                        amounts=row["claimable"]
                    ))
                elif st == "probable":
                    decisions.append(_row_decision(
                        row=row, 
                        action="claim" if self.accept_probable else "withhold", 
                        amounts=row["potential"],
                        reason="Probable match accepted by the filer" if self.accept_probable else ""
                    ))
                elif st == "not_in_books":
                    decisions.append(_row_decision(
                        row=row, 
                        action="claim" if self.include_unbooked else "withhold", 
                        amounts=row["potential"],
                        reason="2B-only invoice claimed by the filer" if self.include_unbooked else ""
                    ))

                pay = row.get("payment")
                claimed = (
                    (st in ("matched", "mismatch")) or
                    (st == "probable" and self.accept_probable) or
                    (st == "not_in_books" and self.include_unbooked)
                )
                if pay and claimed and row["kind"] == "invoice":
                    day_181 = _parse_date(pay["day_181"])
                    in_period = (
                        day_181 is not None and
                        self.period_end is not None and
                        (self.period_start is None or day_181 >= self.period_start) and
                        day_181 <= self.period_end
                    )
                    earlier = (
                        day_181 is not None and
                        self.period_start is not None and
                        day_181 < self.period_start
                    )
                    base_amt = _heads(row["claimable"], sign)
                    
                    if pay["state"] == "unknown" and pay["overdue"]:
                        review["rule_37"]["payment_unknown"].append(
                            slim(
                                row, base_amt, f"Invoice is past 180 days (181st day {pay['day_181']}); confirm it was paid to the supplier.")
                            )
                    elif pay["state"] == "part_paid" and pay["overdue"]:
                        frac = pay["unpaid_fraction"]
                        amt = {h: _r2(base_amt[h] * frac) for h in HEADS}
                        if earlier:
                            review["rule_37"]["overdue_earlier"].append(slim(
                                row, amt, f"181st day was {pay['day_181']}, before this period: should have been reversed then (interest applies)."
                            ))
                        elif in_period or self.period_end is None:
                            review["rule_37"]["due_now"].append(slim(row, amt, "Unpaid beyond 180 days — reverse proportionately."))
                            reversal_other = _add(reversal_other, amt)
                            reversal_detail.append({
                                "table": "4(B)(2)", 
                                "reason": f"Rule 37: unpaid {frac:.0%} beyond 180 days",
                                "number": row["number"], 
                                "vendor": row["vendor"], 
                                "amounts": amt
                            })
                            decisions.append(_row_decision(
                                row=row, 
                                action="reverse", 
                                amounts=amt, 
                                reason=f"Rule 37: unpaid {frac:.0%} beyond 180 days"
                            ))

            for row in self.recon["rows"]:
                if (
                    row["status"] in ("not_in_2b", "not_in_books") and
                    row["days_to_deadline"] is not None and
                    row["days_to_deadline"] <= 90 and
                    row["itc_available"] is not False
                ):
                    review["claim_deadlines"].append({
                        "number"    : row["number"], 
                        "vendor"    : row["vendor"], 
                        "deadline"  : row["claim_deadline"],
                        "days_left" : row["days_to_deadline"], 
                        "amounts"   : _heads(row["potential"], row["_sign"]),
                        "status"    : row["status"]
                    })
        else:
            basis = "books_unverified"
            warnings.append(
                "No GSTR-2B supplied: ITC is shown from the books and is UNVERIFIED. Section 16(2)(aa) allows "
                "ITC only on invoices in GSTR-2B — upload it before claiming."
            )
            for d in docs:
                if d["gstin"] and d["tax"] > 0 and not d["rcm"]:
                    sign = -1 if d["kind"] == "credit" else 1
                    amt = {h: d[h] * sign for h in HEADS}
                    a5 = _add(a5, amt)
                    cat = self.gstr2b_reconciler.classify_eligibility(d["desc"])
                    if cat["category"] == "blocked":
                        
                        reversal_blocked = _add(reversal_blocked, amt)
                        reversal_detail.append({
                            "table": "4(B)(1)", 
                            "reason": "Blocked credit — " + cat["clause"],
                            "number": d["number"], 
                            "vendor": d["name"], 
                            "amounts": amt
                        })

        auto_reclaim_amt = zero()
        if self.ledger_states and self.period_end is not None:
            scan = rule37_scan(
                states=self.ledger_states, 
                payments_by_bill=self.payments_by_bill, 
                period_start=self.period_start, 
                period_end=self.period_end
            )
            for it in scan["due"]:
                amt = it["amounts"]
                reversal_other = _add(reversal_other, amt)
                reason = f"Rule 37 (claimed in {it['claimed_in']}): unpaid {it['unpaid_fraction']:.0%} beyond 180 days" + (" — LATE, interest applies" if it["late"] else "")
                reversal_detail.append({
                    "table"  : "4(B)(2)", 
                    "reason" : reason, 
                    "number" : it["number"],
                    "vendor" : it["vendor"], 
                    "amounts": amt
                })
                review["rule_37"]["due_now"].append({
                    "number"  : it["number"], 
                    "vendor"  : it["vendor"], 
                    "gstin"   : it["gstin"], 
                    "date"    : it["date"],
                    "kind"    : "invoice", 
                    "amounts" : amt, 
                    "note"    : it["note"]
                })
                decisions.append({
                    "action"       : "reverse", 
                    "key"          : it["key"], 
                    "kind"         : "invoice", 
                    "gstin"        : it["gstin"], 
                    "vendor"       : it["  vendor"],
                    "number"       : it["number"], 
                    "invoice_date" : it["invoice_date"], 
                    "invoice_value": it["invoice_value"],
                    "amounts"      : amt, 
                    "reason"       : reason, 
                    "bill_id"      : it["bill_id"], 
                    "source"       : "ledger"
                })
            for it in scan["payment_unknown"]:
                review["rule_37"]["payment_unknown"].append({
                    "number": it["number"], 
                    "vendor": it["vendor"], 
                    "gstin" : it["gstin"], 
                    "date"  : it["date"],
                    "kind"  : "invoice", 
                    "amounts": it["amounts"], 
                    "note"  : it["note"]
                })
        if self.ledger_states:
            for it in reclaim_candidates(
                states=self.ledger_states, 
                payments_by_bill=self.payments_by_bill
            ):
                review["reclaim_candidates"].append({
                    "number": it["number"], 
                    "vendor": it["vendor"], 
                    "gstin" : it["gstin"], 
                    "date"  : it["date"],
                    "kind"  : "invoice", 
                    "amounts": it["amounts"], 
                    "note"  : it["note"]
                })
                if self.auto_reclaim:
                    auto_reclaim_amt = _add(auto_reclaim_amt, it["amounts"])
                    decisions.append({
                        "action"    : "reclaim", 
                        "key"       : it["key"], 
                        "kind"      : "invoice", 
                        "gstin"     : it["gstin"], 
                        "vendor"    : it["vendor"],
                        "number"    : it["number"], 
                        "invoice_date" : None, 
                        "invoice_value": 0.0, 
                        "amounts"   : it["amounts"],
                        "reason"    : "Rule 37 reclaim after payment", 
                        "bill_id"   : it["bill_id"], 
                        "source"    : "ledger"
                    })
        reclaimed_total = _add(self.reclaim, auto_reclaim_amt)
        if _total(reclaimed_total):
            a5 = _add(a5, reclaimed_total)
            
        a3 = {h: rcm.get(h, 0.0) for h in HEADS}
        a_total = _add(a3, a5)
        b_total = _add(reversal_blocked, reversal_other)
        c = _sub(a_total, b_total)
        
        table = {
            "basis": basis,
            "A": {
                "1_import_goods": zero(), 
                "2_import_services": zero(), 
                "3_reverse_charge": a3,
                "4_isd": zero(), 
                "5_all_other": a5, 
                "total": a_total
            },
            "B": {
                "1_rules_38_42_43_and_17_5": reversal_blocked, 
                "2_others": reversal_other, 
                "total": b_total
            },
            "C_net_itc": c,
            "D": {
                "1_reclaimed": reclaimed_total, 
                "2_ineligible_itc": ineligible_2b
            },
            "reversal_detail": reversal_detail,
            "decisions": decisions,
        }
        return table, review

    def _table_5(self, docs: list[dict]) -> dict:
        out = {
            "exempt_nil": {
                "inter": 0.0, 
                "intra": 0.0
            }, 
            "non_gst": {
                "inter": 0.0, 
                "intra": 0.0
            }}
        for d in docs:
            if d["rcm"] or d["tax"] > 0 or d["value"] <= 0:
                continue
            sign = -1 if d["kind"] == "credit" else 1
            cat = "non_gst" if str(d["bill"].get("nil_category", "")).lower() == "non_gst" else "exempt_nil"
            inter, _ = self._supply_is_inter(d["bill"].get("place_of_supply"), d["gstin"])
            out[cat]["inter" if inter else "intra"] = _r2(out[cat]["inter" if inter else "intra"] + sign * (d["taxable"] or d["value"]))
            
        return out

    def _payment(
        self, 
        t31: dict, 
        rcm: dict, 
        table4: dict, 
        warnings: list[str]
    ) -> dict:
        liab = {h: max(t31["a_taxable"][h], 0.0) for h in HEADS}
        rcm_liab = {h: max(rcm.get(h, 0.0), 0.0) for h in HEADS}
        credit = _add(self.opening, table4["C_net_itc"], {h: -table4["A"]["3_reverse_charge"][h] for h in HEADS})
        credit = {h: max(credit[h], 0.0) for h in HEADS}
        result = set_off(liab, credit)
        cash = result["cash_payable"]

        taxable = t31["a_taxable"]["taxable"]
        applies = self.rule_86b if self.rule_86b is not None else taxable > RULE_86B_LIMIT
        info: dict[str, Any] = {
            "applies": bool(applies), 
            "monthly_taxable_supplies": taxable
        }
        if applies:
            out_tax = _r2(sum(liab[h] for h in ("igst", "cgst", "sgst")))
            min_cash = _r2(out_tax * 0.01)
            paid_cash = _r2(sum(cash[h] for h in ("igst", "cgst", "sgst")))
            info.update({
                "min_cash": min_cash, 
                "cash_from_set_off": paid_cash,
                "extra_cash_needed": _r2(max(min_cash - paid_cash, 0.0)),
                "note": "Rule 86B: ITC may not discharge more than 99% of output tax when monthly taxable supplies exceed ₹50 lakh, "
                        "unless an exemption applies (e.g. income tax paid above ₹1 lakh in each of the last two years). Confirm your status."
            })
            if info["extra_cash_needed"] > 0:
                warnings.append(
                    f"Rule 86B: at least ₹{min_cash:,.2f} must be paid in cash; ₹{info['extra_cash_needed']:,.2f} "
                    f"more than the set-off leaves."
                )
        return {
            "liability"       : liab, 
            "rcm_liability"   : rcm_liab, 
            "credit_available": credit,
            "set_off"         : result["flows"], 
            "cash_payable"    : cash, 
            "rcm_cash"        : rcm_liab,
            "total_cash"      : _r2(_total(cash) + _total(rcm_liab) + info.get("extra_cash_needed", 0.0)),
            "closing_credit"  : result["closing_credit"], 
            "rule_86b"        : info,
        }

    def build(self) -> dict:
        """Calculate and return the complete GSTR-3B workings dictionary."""
        warnings: list[str] = []
        all_docs   = self._book_docs()
        docs       = [d for d in all_docs if self._in_period(d)]
        t31        = self._table_3_1(warnings)
        rcm, rcm_unrated, rcm_suspected = self._rcm(docs, warnings)
        t31["d_reverse_charge"] = rcm
        t32        = self._table_3_2()
        t4, review = self._table_4(docs, rcm, warnings)
        t5         = self._table_5(docs)
        payment = self._payment(t31, rcm, t4, warnings)
        review["rcm_unrated"] = rcm_unrated
        review["rcm_suspected"] = rcm_suspected
        
        if rcm_suspected:
            warnings.append(f"{len(rcm_suspected)} purchase(s) from unregistered suppliers may be liable to reverse charge — see review.")
            
        if self.recon:
            warnings.extend(self.recon.get("warnings", []))
            
        if self.accept_probable and review["probable_matches"]:
            warnings.append("Probable matches were claimed as requested — make sure each was confirmed.")
            

        output_tax = _add({h: t31["a_taxable"][h] for h in HEADS}, rcm)
        decisions = list(t4.get("decisions", [])) + list(self._rcm_decisions)
        
        return {
            "decisions": decisions,
            "table_3_1": t31, 
            "table_3_2": t32, 
            "table_4"  : t4, 
            "table_5"  : t5, 
            "payment"  : payment,
            "review"   : review,
            "summary": {
                "output_tax"        : _total({h: t31["a_taxable"][h] for h in HEADS}),
                "reverse_charge_tax": _total(rcm),
                "total_liability"   : _total(output_tax),
                "itc_claimed_net"   : _total(t4["C_net_itc"]),
                "itc_withheld"      : _total(t4["B"]["total"]),
                "itc_at_risk_not_in_2b": _total((self.recon or {}).get("totals", {}).get("at_risk_not_in_2b", zero())),
                "cash_payable"      : payment["total_cash"],
                "closing_credit"    : _total(payment["closing_credit"]),
                "itc_basis"         : t4["basis"],
            },
            "warnings": warnings,
        }

