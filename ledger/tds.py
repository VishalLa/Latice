from __future__ import annotations

import logging
import re
from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Dict, List, Optional, Tuple, NamedTuple

from schema import (
    Account,
    AccountGroup,
    COA,
    DrCr,
    EntryLine,
    JournalEntry,
    DeducteeType,
    Form26Q,
    Form26QLine,
    TDSEntry,
    TDSRegister,
    TDSSection,
    TDS_SECTIONS,
    TDSResult,
    section_on
)
from .utils.helper import (
    _canonical_taxable_amount,
    _safe,
    _parse_date,
    _d,
)
from .utils.identity import (
    deductee_type_from_pan,
    is_valid_gstin,
    is_valid_pan,
    pan_from_gstin
)

logger = logging.getLogger(__name__)
_TAXED_SUFFIX = "~T"
_PLACEHOLDER_PAN = ("", "PANNOTAVBL")

def _round_rupee(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

def _money(amount: Decimal) -> float:
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def _fy_label(d: date) -> str:
    year = d.year if d.month >= 4 else d.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


class DeducteeIdentity(NamedTuple):
    name:          str
    pan:           Optional[str]        
    pan_source:    Optional[str]         
    deductee_type: DeducteeType
    gstin:         Optional[str]          
    key:           str                 
    warnings:      Tuple[str, ...] = ()
    

class _Decision(NamedTuple):
    applies:       bool
    taxable_base:  Decimal   
    crossed_now:   bool        
    catch_up:      bool   
    
    
def _normalise_name(name: str) -> str:
    text = (name or "").lower()
    text = re.sub(r"\bm\s*/\s*s\b", " ", text)       
    text = re.sub(r"\bmessrs\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    
    tokens = []
    for tok in text.split():
        tokens.append({
            "pvt": "private", 
            "ltd": "limited", 
            "co": "company"
        }.get(tok, tok))
    return " ".join(tokens)


def _decide(
    section:        TDSSection,
    running_before: Decimal,
    taxed_before:   Decimal,
    base:           Decimal,
) -> _Decision:
    single_limit = _d(section.threshold_single)
    agg_limit    = _d(section.threshold_aggregate)
    running_after = running_before + base

    if section.excess_over_threshold_only:
        above = max(running_after - agg_limit, Decimal("0"))
        taxable = max(above - taxed_before, Decimal("0"))
        return _Decision(
            applies = taxable > 0, 
            taxable_base = taxable, 
            crossed_now = running_before <= agg_limit < running_after, 
            catch_up = False
        )

    single_hit = single_limit > 0 and base > single_limit
    agg_hit    = agg_limit > 0 and running_after > agg_limit
    unlimited  = single_limit == 0 and agg_limit == 0

    if not (single_hit or agg_hit or unlimited):
        return _Decision(
            applies = False, 
            taxable_base = base, 
            crossed_now = False, 
            catch_up = False
        )

    crossed_now = agg_hit and running_before <= agg_limit
    if agg_hit and section.catch_up_on_aggregate:
        # Deduct on everything not yet taxed, including this payment.
        taxable = running_after - taxed_before
        return _Decision(
            applies = True, 
            taxable_base = taxable, 
            crossed_now = crossed_now, 
            catch_up = taxable > base
        )

    return _Decision(
        applies = True, 
        taxable_base = base, 
        crossed_now = crossed_now, 
        catch_up = False
    )


class TDSEngine:
    """
    Stateful TDS engine for one financial year.

    Parameters
    ----------
    financial_year
        "2025-26" format.  Used in Form 26Q header and deposit due-date
        computation.
    deductor_tan
        Tax Deduction Account Number of the business.  Printed on Form 26Q.
    deductor_name
        Legal name of the deducting entity.
    """


    # Section 206AA — minimum rate when PAN is unavailable
    _SECTION_206AA_RATE = 20.0

    # Keywords → TDS section (scanned left-to-right; first match wins)
    # Keys are lowercase substrings; values are TDS_SECTIONS keys.
    _KEYWORD_SECTION_MAP: List[Tuple[str, str]] = [
        # Salary — must come before "wages" keyword match for contractors
        ("salary",              "192"),
        ("salaries",            "192"),
        # Rent — specific types first, generic last
        ("plant rent",          "194I_a"),
        ("machinery rent",      "194I_a"),
        ("equipment rent",      "194I_a"),
        ("office rent",         "194I_b"),
        ("building rent",       "194I_b"),
        ("godown rent",         "194I_b"),
        ("shop rent",           "194I_b"),
        ("house rent",          "194I_b"),
        ("rent",                "194I_b"),      # generic rent → land/building
        # Professional services
        ("professional fee",    "194J_b"),
        ("professional fees",   "194J_b"),
        ("advocate",            "194J_b"),
        ("lawyer",              "194J_b"),
        ("solicitor",           "194J_b"),
        ("chartered accountant","194J_b"),
        (" ca fee",             "194J_b"),
        ("company secretary",   "194J_b"),
        (" cs fee",             "194J_b"),
        ("doctor",              "194J_b"),
        ("medical consultation","194J_b"),
        ("non-compete",         "194J_b"),
        # Technical services
        ("technical service",   "194J_a"),
        ("it service",          "194J_a"),
        ("software service",    "194J_a"),
        ("software support",    "194J_a"),
        ("call centre",         "194J_a"),
        ("call center",         "194J_a"),
        ("data processing",     "194J_a"),
        ("royalty",             "194J_a"),
        # Contractors
        ("contractor",          "194C"),
        ("sub-contractor",      "194C"),
        ("subcontractor",       "194C"),
        ("labour supply",       "194C"),
        ("manpower",            "194C"),
        ("erection",            "194C"),
        ("installation",        "194C"),
        ("civil work",          "194C"),
        ("construction",        "194C"),
        ("fabrication",         "194C"),
        ("hauling",             "194C"),
        ("carriage",            "194C"),
        ("transport contract",  "194C"),
        # Commission / brokerage
        ("commission",          "194H"),
        ("brokerage",           "194H"),
        ("agent fee",           "194H"),
        ("agent fees",          "194H"),
        ("insurance commission","194D"),
        # Interest
        ("bank interest",       "194A_bank"),
        ("fd interest",         "194A_bank"),
        ("deposit interest",    "194A_bank"),
        ("interest",            "194A"),
        
        ("partner remuneration",  "194T"),
        ("partners remuneration", "194T"),
        ("partner salary",        "194T"),
        ("partners salary",       "194T"),
        ("partner commission",    "194T"),
        ("partner bonus",         "194T"),
        ("interest to partner",   "194T"),
        ("interest on partner",   "194T"),
        ("partner interest",      "194T"),
    ]

    # NSDL deductee type codes for Form 26Q
    _DEDUCTEE_TYPE_CODES: Dict[DeducteeType, str] = {
        DeducteeType.COMPANY_OTHERS : "01",
        DeducteeType.INDIVIDUAL_HUF : "11",
        DeducteeType.UNKNOWN        : "01",   # treat as company — conservative
    }

    def __init__(
        self,
        financial_year: Optional[str] = None,
        deductor_tan:   Optional[str] = None,
        deductor_name:  Optional[str] = None,
        trust_unverified_gstin: bool = False,
    ) -> None:
        self.financial_year = financial_year or _fy_label(date.today())
        self.deductor_tan   = deductor_tan
        self.deductor_name  = deductor_name
        self.trust_unverified_gstin = trust_unverified_gstin

        self._entries: List[TDSEntry] = []

        # Aggregate tracker: (deductee_name, section_code) → cumulative gross paid
        self._aggregates: Dict[Tuple[str, str], float] = {}
        
        
    @staticmethod
    def deductee_key(name: str, pan: Optional[str] = None) -> str:
        if pan and is_valid_pan(pan):
            return f"PAN:{pan.strip().upper()}"
        return f"NAME:{_normalise_name(name)}"
    
    @staticmethod
    def legacy_deductee_key(name: str) -> str:
        return (name or "").lower().strip()
    
    
    def resolve_identity(
        self,
        bill:           Optional[dict] = None,
        *,
        name:           Optional[str] = None,
        deductee_pan:   Optional[str] = None,
        deductee_type:  DeducteeType  = DeducteeType.UNKNOWN,
        deductee_gstin: Optional[str] = None
    ) -> DeducteeIdentity:
        bill = bill or {}
        warnings: List[str] = []
        vendor = name or bill.get("vendor_name") or "Unknown Vendor"
        raw_pan = (deductee_pan or bill.get("deductee_pan") or bill.get("vendor_pan") or bill.get("pan") or "").strip().upper()
        gstin = (deductee_gstin or bill.get("deductee_gstin") or bill.get("vendor_gstin") or "").strip().upper()
        pan: Optional[str] = None
        source: Optional[str] = None
        used_gstin: Optional[str] = None
        
        if raw_pan and raw_pan not in _PLACEHOLDER_PAN:
            if is_valid_pan(raw_pan):
                pan, source = raw_pan, "supplied"
            else:
                warnings.append(f"PAN '{raw_pan}' for '{vendor}' is not a valid PAN format.")
                
        if gstin:
            derived = pan_from_gstin(
                gstin = gstin, 
                require_checksum = not self.trust_unverified_gstin
            )
            if derived is None:
                if is_valid_gstin(
                    gstin=gstin, 
                    check_checksum=False
                ):
                    warnings.append(
                        f"GSTIN '{gstin}' for '{vendor}' fails its checksum (likely an OCR "
                        f"misread) — PAN not derived from it."
                    )
                else:
                    warnings.append(f"GSTIN '{gstin}' for '{vendor}' is not a valid GSTIN.")
            elif pan is None:
                pan, source, used_gstin = derived, "gstin", gstin
            elif pan != derived:
                warnings.append(
                    f"PAN {pan} for '{vendor}' does not match the PAN inside GSTIN {gstin} "
                    f"({derived}); using the supplied PAN."
                )
            else:
                used_gstin = gstin
        
        dtype = deductee_type
        if pan:
            from_pan = deductee_type_from_pan(pan)
            if dtype not in (DeducteeType.UNKNOWN, from_pan):
                warnings.append(
                    f"Deductee type '{dtype.value}' for '{vendor}' conflicts with PAN {pan}; "
                    f"using '{from_pan.value}' from the PAN."
                )
            dtype = from_pan
            
        return DeducteeIdentity(
            name=vendor,
            pan=pan,
            pan_source=source,
            deductee_type=dtype,
            gstin=used_gstin,
            key=self.deductee_key(vendor, pan),
            warnings=tuple(warnings)
        )


    def detect_section(
        self, 
        description: str
    ) -> Optional[str]:
        """
        Auto-detect TDS section from a free-text description.

        Scans the keyword table in _KEYWORD_SECTION_MAP.
        Returns the section code string (e.g. "194J_b") or None.
        """
        text = re.sub(r"[^a-z0-9]+", " ", (description or "").lower()).strip()
        if not text:
            return None
        
        best: Optional[Tuple[int, int, str]] = None
        for order, (keyword, section_code) in enumerate(self._KEYWORD_SECTION_MAP):
            kw = re.sub(r"[^a-z0-9]+", " ", keyword.lower()).strip()
            pattern = r"(?<![a-z0-9])" + re.escape(kw) + r"(?:e?s)?(?![a-z0-9])"
            if re.search(pattern, text):
                candidate = (len(kw), -order, section_code)
                if best is None or candidate > best:
                    best = candidate

        return best[2] if best else None


    @staticmethod
    def applicable_sections_for_amount(
        gross_amount:   float,
        section_code:   str,
        deductee_name:  str,
        aggregates:     Dict[Tuple[str, str], float],
    ) -> bool:
        """
        Check whether thresholds are met for a given payment.

        Exposed as a static helper so callers can pre-check before committing.
        """
        section = TDS_SECTIONS.get(section_code)
        if not section:
            return False

        key = TDSEngine.deductee_key(deductee_name)
        running = _d(aggregates.get((key, section_code), 0.0))
        taxed = _d(aggregates.get((key, section_code + _TAXED_SUFFIX), 0.0))
        return _decide(
            section=section, 
            running_before=running, 
            taxed_before=taxed, 
            base=_d(gross_amount)
        ).applies


    def _commit_aggregate(
        self,
        key:          str,
        section_code: str,
        base:         Decimal,
        taxed_base:   Decimal
    ) -> None:
        agg_key = (key, section_code)
        taxed_key = (key, section_code + _TAXED_SUFFIX)
        self._aggregates[agg_key] = _money(
            _d(self._aggregates.get(agg_key, 0.0)) + base
        )
        
        if taxed_base > 0:
            self._aggregates[taxed_key] = _money(
                _d(self._aggregates.get(taxed_key, 0.0)) + taxed_base
            )

    def _compute_tds_base(
        self,
        section:  TDSSection,
        grand:    float,
        taxable:  float,
        cgst:     float,
        sgst:     float,
        igst:     float,
    ) -> float:
        """
        Compute the amount on which TDS is applied.

        Per CBDT Circular 23/2017: if GST is shown separately on the invoice
        (section.tds_on_gst == False), TDS base = taxable_amount.
        Otherwise (section.tds_on_gst == True), TDS base = gross including GST.
        """
        if section.tds_on_gst:
            return _money(_d(grand))

        gst_total = _d(cgst) + _d(sgst) + _d(igst)
        if _d(taxable) > 0:
            return _money(_d(taxable))
        
        if gst_total > 0 and _d(grand) > gst_total:
            return _money(_d(grand) - gst_total)
        
        return _money(_d(grand))


    def _compute_rate(
        self,
        section:       TDSSection,
        deductee_type: DeducteeType,
        pan:           Optional[str],
    ) -> Tuple[float, bool]:
        """
        Return (rate_percent, enhanced_206aa).

        Picks rate_individual_huf or rate_others based on deductee_type.
        Applies Section 206AA (20 % minimum) when PAN is absent.
        """
        if deductee_type == DeducteeType.INDIVIDUAL_HUF:
            base_rate = section.rate_individual_huf
        else:
            base_rate = section.rate_others

        if not is_valid_pan(pan):
            floor = section.rate_no_pan if section.rate_no_pan is not None else self._SECTION_206AA_RATE
            if base_rate < floor:
                return floor, True
        return base_rate, False

    
    @staticmethod
    def _inject_tds_into_entry(
        original:      JournalEntry,
        tds_amount:    float,
        net_payment:   float,
        vendor:        str,
        section_code:  str,
        inv_no:        str,
    ) -> JournalEntry:
        """
        Return a new JournalEntry where the vendor / cash credit line is
        split: net_payment → vendor/cash, tds_amount → TDS Payable A/c.

        Strategy
        --------
        1. Find the largest credit line (the vendor / cash / bank credit).
        2. Reduce its amount to net_payment.
        3. Insert a new credit line for TDS Payable.
        4. Re-validate the entry (debits == credits).
        """

        def _rebuild_entry(
            original: JournalEntry, 
            new_lines: List[EntryLine]
        ) -> JournalEntry:
            """Return a new JournalEntry with updated lines, preserving all metadata."""
            return JournalEntry(
                date           = original.date,
                voucher_type   = original.voucher_type,
                narration      = original.narration,
                lines          = new_lines,
                source_file    = original.source_file,
                invoice_number = original.invoice_number,
                vendor_name    = original.vendor_name,
                direction      = original.direction,
            )

        # Identify the credit line to split — the one with the largest amount
        credit_lines = [l for l in original.lines if l.dr_cr == DrCr.CREDIT]
        if not credit_lines:
            logger.warning(
                "_inject_tds_into_entry: no credit lines found in entry %s — "
                "TDS Payable line appended without reducing any credit.",
                original.entry_id,
            )
            # Append TDS Payable without touching existing lines
            new_lines = list(original.lines) + [
                EntryLine(
                    COA.TDS_PAYABLE,
                    DrCr.CREDIT,
                    tds_amount,
                    f"TDS Payable — Sec {section_code} — {vendor} — Inv {inv_no}",
                )
            ]
            return _rebuild_entry(original, new_lines)

        # The primary credit is typically the vendor creditor or cash/bank
        # Sort: prefer non-GST, non-discount lines; take the largest
        primary = max(
            credit_lines,
            key=lambda l: (
                l.account not in (
                    COA.OUTPUT_CGST, 
                    COA.OUTPUT_SGST, 
                    COA.OUTPUT_IGST,
                    COA.OUTPUT_CESS, 
                    COA.DISCOUNT_RECV,
                ),
                l.amount,
            ),
        )

        new_lines = []
        for line in original.lines:
            if line is primary:
                # Replace with reduced amount
                if net_payment > 0:
                    new_lines.append(EntryLine(
                        line.account,
                        DrCr.CREDIT,
                        net_payment,
                        f"{line.narration} (net after TDS)",
                    ))
                # Add TDS Payable credit
                new_lines.append(EntryLine(
                    COA.TDS_PAYABLE,
                    DrCr.CREDIT,
                    tds_amount,
                    f"TDS Payable u/s {section_code} on payment to {vendor} — Inv {inv_no}",
                ))
            else:
                new_lines.append(line)

        return _rebuild_entry(original, new_lines)
    
    
    @staticmethod
    def _no_tds(
        journal_entry: Optional[JournalEntry], 
        warnings: List[str]
    ) -> TDSResult:
        return TDSResult(
            journal_entry = journal_entry,
            tds_entry     = None,
            tds_applied   = False,
            warnings      = warnings
        )
        
    
    def _apply(
        self,
        *,
        section_code:  str,
        identity:      DeducteeIdentity,
        gross:         float,
        base:          float,
        entry_date:    date,
        journal_entry: Optional[JournalEntry],
        inv_no:        str,
        warnings:      List[str]
    ) -> TDSResult:
        section = section_on(section_code, entry_date)
        if section is None:
            if TDS_SECTIONS.get(section_code) is None:
                warnings.append(f"Unknown TDS section '{section_code}' — TDS skipped.")
            else:
                warnings.append(
                    f"Section {section_code} was not in force on "
                    f"{entry_date.strftime('%d-%m-%Y')} — TDS skipped."
                )
            return self._no_tds(journal_entry, warnings)
        
        warnings.extend(identity.warnings)
        if _fy_label(entry_date) != self.financial_year:
            warnings.append(
                f"Bill dated {entry_date.strftime('%d-%m-%Y')} belongs to FY "
                f"{_fy_label(entry_date)} but this engine is for FY {self.financial_year}; "
                f"threshold totals may be wrong."
            )
            
        vendor = identity.name
        key = identity.key
        base_d = _d(base)
        gross_d = _d(gross)
        
        running_before = _d(self._aggregates.get((key, section_code), 0.0))
        taxed_before = _d(self._aggregates.get((key, section_code + _TAXED_SUFFIX), 0.0))
        decision = _decide(
            section=section,
            running_before=running_before,
            taxed_before=taxed_before,
            base=base_d
        )
        
        if decision.crossed_now and decision.applies:
            untaxed_earlier = running_before - taxed_before
            if decision.catch_up:
                warnings.append(
                    f"Section {section_code}: aggregate threshold "
                    f"₹{section.threshold_aggregate:,.0f} crossed for '{vendor}'. TDS is "
                    f"computed on the cumulative ₹{decision.taxable_base:,.2f}, including "
                    f"earlier payments."
                )
            elif section.excess_over_threshold_only:
                warnings.append(
                    f"Section {section_code}: ₹{section.threshold_aggregate:,.0f} crossed for "
                    f"'{vendor}'; TDS applies only to the amount above the limit."
                )
            elif untaxed_earlier > 0:
                warnings.append(
                    f"Section {section_code}: aggregate threshold "
                    f"₹{section.threshold_aggregate:,.0f} crossed for '{vendor}'. TDS applies "
                    f"from this payment onward; earlier payments (₹{untaxed_earlier:,.2f}) were "
                    f"not taxed. Confirm the retrospective treatment with your CA."
                )
                
        if not decision.applies:
            self._commit_aggregate(
                key=key,
                section_code=section_code,
                base=base_d,
                taxed_base=Decimal("0")
            )
            return self._no_tds(
                journal_entry=journal_entry,
                warnings=warnings
            )
            
        rate, enhanced_206aa = self._compute_rate(
            section=section,
            deductee_type=identity.deductee_type,
            pan=identity.pan
        )
        if enhanced_206aa:
            warnings.append(
                f"Section 206AA: no valid PAN for '{vendor}'. TDS rate raised to {rate}%."
            )
            
        tds_computed = _round_rupee(decision.taxable_base * _d(rate) / Decimal("100"))
        tds = tds_computed
        gross_cap = gross_d.quantize(Decimal("1"), rounding=ROUND_DOWN)
        if tds > gross_cap:
            tds = gross_cap
            warnings.append(
                f"TDS ₹{tds_computed:,.0f} exceeds this payment (₹{gross_d:,.2f}); capped at "
                f"the payment amount. The shortfall must be recovered from later payments."
            )
        
        taxed_base = decision.taxable_base
        if tds_computed > 0 and tds != tds_computed:
            taxed_base = decision.taxable_base * tds / tds_computed
            
        net_payment = _money(gross_d - tds)
        
        tds_entry = TDSEntry(
            section_code         = section_code,
            deductee_name        = vendor,
            gross_amount         = float(gross_d),
            tds_base             = _money(decision.taxable_base),
            tds_rate             = rate,
            tds_amount           = float(tds),
            net_payment          = net_payment,
            date                 = entry_date,
            deductee_pan         = identity.pan,
            deductee_type        = identity.deductee_type,
            deductee_gstin       = identity.gstin,
            source_journal_id    = journal_entry.entry_id if journal_entry else None,
            invoice_number       = inv_no,
            rate_enhanced_206aa  = enhanced_206aa,
        )
        self._entries.append(tds_entry)
        self._commit_aggregate(
            key=key, 
            section_code=section_code, 
            base=base_d, 
            taxed_base=taxed_base
        )
        logger.info(
            "TDS entry created: %s | %s | base ₹%s @ %s%% = ₹%s",
            tds_entry.entry_id, section_code, decision.taxable_base, rate, tds,
        )
        
        modified_entry = journal_entry
        if journal_entry is not None:
            modified_entry = self._inject_tds_into_entry(
                original=journal_entry, 
                tds_amount=float(tds), 
                net_payment=net_payment, 
                vendor=vendor, 
                section_code=section_code, 
                inv_no=inv_no
            )

        return TDSResult(
            journal_entry = modified_entry,
            tds_entry     = tds_entry,
            tds_applied   = True,
            warnings      = warnings,
        )


    def process_bill(
        self,
        bill:              dict,
        journal_entry:     Optional[JournalEntry] = None,
        deductee_pan:      Optional[str] = None,
        deductee_type:     DeducteeType  = DeducteeType.UNKNOWN,
        deductee_gstin:    Optional[str] = None,
        tds_section:       Optional[str] = None,   # override auto-detection
    ) -> TDSResult:
        """
        Evaluate a bill dict for TDS applicability and (if applicable) modify
        its journal entry to split the credit between vendor and TDS Payable.

        Parameters
        ----------
        bill
            Raw bill dict as produced by the scanner / data_extractor.
        journal_entry
            Pre-built JournalEntry for this bill (from journal.to_journal_entry).
            If None the engine cannot modify the entry — only TDS detection
            and register update are performed.
        deductee_pan
            PAN of the party being paid.  Pass None if unavailable.
        deductee_type
            Individual/HUF or Company/Others — affects rate for 194C.
        deductee_gstin
            Optional GSTIN for documentation.
        tds_section
            Explicit section code (e.g. "194J_b").  If provided, bypasses
            keyword auto-detection.

        Returns
        -------
        TDSResult
        """
        warnings:  List[str] = []
        vendor     = bill.get("vendor_name") or "Unknown Vendor"
        inv_no     = bill.get("invoice_number") or ""
        entry_date = _parse_date(bill.get("invoice_date")) or date.today()
        grand      = _safe(bill.get("grand_total"))
        taxable    = _safe(_canonical_taxable_amount(bill))
        cgst       = _safe(bill.get("cgst_amount"))
        sgst       = _safe(bill.get("sgst_amount"))
        igst       = _safe(bill.get("igst_amount"))

        # Build a description string for keyword matching
        description = " ".join(filter(None, [
            str(bill.get("account_name", "")),
            str(bill.get("narration", "")),
            str(bill.get("expense_type", "")),
            vendor,
        ]))

        # Determine section
        section_code = tds_section or self.detect_section(description)
        if not section_code:
            # No TDS applicable
            return self._no_tds(
                journal_entry=journal_entry, 
                warnings=[]
            )
            
        # Section 192 — salary; slab-based, cannot auto-calculate
        if section_code == "192":
            warnings.append(
                f"Section 192 (Salary) detected for '{vendor}'. "
                "TDS on salaries is slab-based and must be computed manually. "
                "No TDS entry was created — record it via a manual journal entry."
            )
            return self._no_tds(
                journal_entry=journal_entry, 
                warnings=warnings
            )
        
        section = TDS_SECTIONS.get(section_code)
        if not section:
            warnings.append(f"Unknown TDS section '{section_code}' — TDS skipped.")
            return self._no_tds(
                journal_entry=journal_entry,
                warnings=warnings
            )


        identity = self.resolve_identity(
            bill=bill,
            deductee_pan=deductee_pan,
            deductee_type=deductee_type,
            deductee_gstin=deductee_gstin
        )
        # Compute TDS base
        tds_base = self._compute_tds_base(
            section=section, 
            grand=grand, 
            taxable=taxable, 
            cgst=cgst, 
            sgst=sgst, 
            igst=igst
        )

        return self._apply(
            section_code=section_code, 
            identity=identity, 
            gross=grand, 
            base=tds_base,
            entry_date=entry_date, 
            journal_entry=journal_entry, 
            inv_no=inv_no,
            warnings=warnings,
        )

    def process_manual_entry(
        self,
        entry_dict:     dict,
        journal_entry:  JournalEntry,
        deductee_name:  str,
        section_code:   str,
        gross_amount:   float,
        deductee_pan:   Optional[str] = None,
        deductee_type:  DeducteeType  = DeducteeType.UNKNOWN,
        deductee_gstin: Optional[str] = None,
        tds_base:       Optional[float] = None,
    ) -> TDSResult:
        """
        Process a manually entered journal entry for TDS.

        Used when the user has already written an entry in opening_balances.json
        or a manual_entries block that explicitly records a TDS-attracting payment.
        All TDS parameters are supplied explicitly — no auto-detection.

        Parameters
        ----------
        entry_dict
            The raw dict from opening_balances.json / manual_entries.
        journal_entry
            The already-built JournalEntry for this payment.
        deductee_name
            Name of the party from whom TDS is deducted.
        section_code
            Mandatory — must be a key in TDS_SECTIONS.
        gross_amount
            Full invoice / payment amount including GST.
        tds_base
            Amount on which TDS is computed.  If None, falls back to
            gross_amount (conservative).
        """
        warnings: List[str] = []
        entry_date = journal_entry.date

        if section_code == "192":
            warnings.append(
                "Section 192 (Salary) — slab-based TDS cannot be auto-calculated. "
                "No TDS entry was created."
            )
            return self._no_tds(
                journal_entry=journal_entry,
                warnings=warnings
            )

        if TDS_SECTIONS.get(section_code) is None:
            warnings.append(f"Unknown TDS section '{section_code}' — TDS skipped.")
            return self._no_tds(
                journal_entry=journal_entry, 
                warnings=warnings
            )

        identity = self.resolve_identity(
            entry_dict, 
            name=deductee_name, 
            deductee_pan=deductee_pan,
            deductee_type=deductee_type, 
            deductee_gstin=deductee_gstin,
        )
        effective_base = tds_base if tds_base is not None else gross_amount
        inv_no = entry_dict.get("invoice_number") or entry_dict.get("narration") or ""

        return self._apply(
            section_code=section_code, 
            identity=identity, 
            gross=gross_amount,
            base=effective_base, 
            entry_date=entry_date, 
            journal_entry=journal_entry,
            inv_no=inv_no, 
            warnings=warnings,
        )
    
    def tds_deposit_entry(
        self,
        tds_entries:   List[TDSEntry],
        deposit_date:  date,
        challan_bsr:   str,
        challan_serial: str,
        payment_mode:  str = "BANK",
    ) -> JournalEntry:
        """
        Generate the journal entry for depositing TDS with the government.

        One challan can cover multiple TDS entries (common in practice).
        The entry debits TDS Payable and credits Bank.

            TDS Payable A/c     Dr.   [total tds_amount]
              To Bank A/c           Cr.   [total tds_amount]

        Parameters
        ----------
        tds_entries
            List of TDSEntry objects being settled in this challan.
        deposit_date
            Date of the challan / online payment.
        challan_bsr
            7-digit BSR code of the bank branch.
        challan_serial
            Challan serial number from the bank.
        payment_mode
            "BANK" (default) or "CASH".

        Returns
        -------
        JournalEntry ready to be posted to the General Ledger.
        """
        total = round(sum(e.tds_amount for e in tds_entries), 2)
        if total <= 0:
            raise ValueError("TDS deposit entry: total TDS amount must be positive.")

        section_codes = ", ".join(sorted({e.section_code for e in tds_entries}))
        payment_acc   = COA.BANK if payment_mode.upper() != "CASH" else COA.CASH

        entry = JournalEntry(
            date         = deposit_date,
            voucher_type = "Payment Voucher",
            narration    = (
                f"TDS deposited — Challan BSR {challan_bsr} / "
                f"Serial {challan_serial} — Sections: {section_codes}"
            ),
            lines        = [
                EntryLine(
                    COA.TDS_PAYABLE,
                    DrCr.DEBIT,
                    total,
                    f"TDS Payable settled via challan {challan_bsr}/{challan_serial}",
                ),
                EntryLine(
                    payment_acc,
                    DrCr.CREDIT,
                    total,
                    f"TDS deposited to govt — {section_codes}",
                ),
            ],
        )
        return entry


    def mark_deposited(
        self,
        entry_id:       str,
        deposit_date:   date,
        challan_bsr:    str,
        challan_serial: str,
        challan_date:   Optional[date] = None,
    ) -> bool:
        """
        Mark an existing TDSEntry as deposited after the challan is filed.

        Parameters
        ----------
        entry_id
            TDSEntry.entry_id to update.
        deposit_date
            Date of the challan deposit.
        challan_bsr
            7-digit BSR code.
        challan_serial
            Challan serial number from the bank receipt.
        challan_date
            Date printed on the challan (usually same as deposit_date).

        Returns
        -------
        True if the entry was found and updated; False if not found.
        """
        for tds_e in self._entries:
            if tds_e.entry_id == entry_id:
                tds_e.deposit_date      = deposit_date
                tds_e.challan_bsr_code  = challan_bsr
                tds_e.challan_serial    = challan_serial
                tds_e.challan_date      = challan_date or deposit_date
                logger.info("TDS entry %s marked as deposited on %s.", entry_id, deposit_date)
                return True

        logger.warning("mark_deposited: entry_id '%s' not found in register.", entry_id)
        return False

    
    def get_register(
        self,
        period_start: Optional[date] = None,
        period_end:   Optional[date] = None,
    ) -> TDSRegister:
        """
        Return the TDS register, optionally filtered to a date range.

        Parameters
        ----------
        period_start / period_end
            If both are provided only entries whose date falls within
            [period_start, period_end] (inclusive) are included.
        """
        entries = self._entries
        if period_start and period_end:
            entries = [
                e for e in entries
                if period_start <= e.date <= period_end
            ]
        start = period_start or (min(e.date for e in entries) if entries else date.today())
        end   = period_end   or (max(e.date for e in entries) if entries else date.today())

        return TDSRegister(
            entries      = list(entries),
            period_start = start,
            period_end   = end,
        )

    
    def build_form_26q(
        self,
        quarter:      str,
        period_start: date,
        period_end:   date,
    ) -> Form26Q:
        """
        Build a Form 26Q summary for a quarter.

        Excludes Section 192 (salary — goes to Form 24Q).
        All amounts in INR.

        Parameters
        ----------
        quarter
            "Q1" | "Q2" | "Q3" | "Q4"
        period_start / period_end
            Quarter date range.

        Returns
        -------
        Form26Q ready to be serialised via .to_dict().
        """
        register = self.get_register(period_start, period_end)

        lines: List[Form26QLine] = []
        for e in register.entries:
            if e.section_code == "192":
                continue     # salary → Form 24Q, not 26Q

            lines.append(Form26QLine(
                deductee_pan        = e.deductee_pan or "PANNOTAVBL",
                deductee_name       = e.deductee_name,
                deductee_type_code  = self._DEDUCTEE_TYPE_CODES[e.deductee_type],
                section_code        = e.nsdl_section_code,
                payment_date        = e.date.strftime("%d-%m-%Y"),
                gross_amount        = e.gross_amount,
                tds_base            = e.tds_base,
                tds_rate            = e.tds_rate,
                tds_deducted        = e.tds_amount,
                tds_deposited       = e.tds_amount if e.is_deposited else 0.0,
                rate_enhanced_206aa = e.rate_enhanced_206aa,
                challan_bsr_code    = e.challan_bsr_code,
                challan_serial      = e.challan_serial,
                challan_date        = (
                    e.challan_date.strftime("%d-%m-%Y")
                    if e.challan_date else None
                ),
            ))

        return Form26Q(
            quarter        = quarter,
            financial_year = self.financial_year,
            period_start   = period_start,
            period_end     = period_end,
            lines          = lines,
        )


    @staticmethod
    def _tds_due_date(
        deduction_date: date, 
        section: Optional[TDSSection]
    ) -> date:
        """
        Compute TDS deposit due date.

        Section 200 rules:
        • Deducted Apr–Feb : 7th of the following month
        • Deducted March   : 30 April of the same year
        """
        due_day = section.due_day_month if section else 7

        if deduction_date.month == 3 and due_day == 30:
            # March deductions for rent sections — due 30 April
            return date(deduction_date.year, 4, 30)
        elif deduction_date.month == 3:
            # Standard March — due 30 April
            return date(deduction_date.year, 4, 30)
        else:
            # Any other month — 7th of next month
            next_month = deduction_date.month + 1
            next_year  = deduction_date.year

            if next_month > 12:
                next_month = 1
                next_year += 1

            last_day = monthrange(next_year, next_month)[1]
            return date(next_year, next_month, min(7, last_day))


    def pending_deposits(self, as_on: Optional[date] = None) -> List[dict]:
        """
        Return all TDS entries where deposit is overdue.

        Parameters
        ----------
        as_on
            Reference date for due-date computation (defaults to today).

        Returns
        -------
        List of dicts with keys: entry_id, section_code, deductee_name,
        tds_amount, deduction_date, due_date, days_overdue.
        """
        ref = as_on or date.today()
        result = []
        for e in self._entries:
            if e.is_deposited:
                continue

            due = self._tds_due_date(
                deduction_date=e.date, 
                section=TDS_SECTIONS.get(e.section_code)
            )
            days_overdue = (ref - due).days
            result.append({
                "entry_id":       e.entry_id,
                "section_code":   e.section_code,
                "deductee_name":  e.deductee_name,
                "invoice_number": e.invoice_number or "",
                "tds_amount":     e.tds_amount,
                "deduction_date": e.date.strftime("%d-%m-%Y"),
                "due_date":       due.strftime("%d-%m-%Y"),
                "days_overdue":   max(days_overdue, 0),
                "is_overdue":     days_overdue > 0,
            })

        result.sort(key=lambda x: x["days_overdue"], reverse=True)
        return result


    @staticmethod
    def tds_receivable_entry(
        gross_amount:  float,
        tds_deducted:  float,
        payer_name:    str,
        section_code:  str,
        invoice_date:  date,
        invoice_number: str = "",
    ) -> JournalEntry:
        """
        Record TDS deducted BY the customer on our sales invoice.

        When our customer deducts TDS before paying us, we receive less cash
        but retain the right to claim TDS credit when filing our IT return.
        Entry:
            Cash / Bank A/c         Dr.   [net_received]
            TDS Receivable A/c      Dr.   [tds_amount]
            To Sales A/c / Debtor     Cr.   [gross_amount]

        This entry is generated on the SALES side — the company is the deductee.

        Parameters
        ----------
        gross_amount
            Full invoice value (what was originally booked as debtor balance).
        tds_deducted
            Amount withheld by the payer.
        payer_name
            Name of the customer / debtor who deducted TDS.
        section_code
            Section under which TDS was deducted (for narration).
        invoice_date
            Date of settlement / receipt.
        """
        net_received = round(gross_amount - tds_deducted, 2)
        narration    = (
            f"TDS deducted by {payer_name} u/s {section_code} "
            f"on Inv {invoice_number} — Net received ₹{net_received:,.2f}"
        )
        return JournalEntry(
            date         = invoice_date,
            voucher_type = "Receipt Voucher",
            narration    = narration,
            lines        = [
                EntryLine(COA.BANK, DrCr.DEBIT, net_received, f"Net receipt from {payer_name} after TDS"),
                EntryLine(COA.TDS_RECEIVABLE, DrCr.DEBIT, tds_deducted, f"TDS Receivable u/s {section_code} — {payer_name}"),
                EntryLine(COA.debtor_for(payer_name), DrCr.CREDIT, gross_amount, f"Settlement of debtor balance — {payer_name}"),
            ],
            invoice_number = invoice_number,
            vendor_name    = payer_name,
            direction      = "output",
        )


    @staticmethod
    def tds_certificate_entry(
        tds_receivable_amount: float,
        certificate_date:      date,
        form_16a_number:       str = "",
    ) -> JournalEntry:
        """
        Adjust TDS Receivable once Form 16A is received and the credit is
        confirmed in Form 26AS / AIS.

        Entry:
            Advance Tax / Self-Assessment A/c   Dr.   [tds_receivable_amount]
            To TDS Receivable A/c                 Cr.   [tds_receivable_amount]

        Note: "Advance Tax A/c" is mapped to Current Assets here; some firms
        use a dedicated Advance Tax account.
        """
        advance_tax = Account("Advance Tax / TDS Credit A/c", AccountGroup.CURRENT_ASSETS)
        narration   = (
            f"TDS credit confirmed via Form 16A / 26AS "
            f"{'— Cert ' + form_16a_number if form_16a_number else ''}"
        )
        return JournalEntry(
            date         = certificate_date,
            voucher_type = "Journal Voucher",
            narration    = narration,
            lines        = [
                EntryLine(advance_tax, DrCr.DEBIT,  tds_receivable_amount, "TDS credit transferred to Advance Tax A/c"),
                EntryLine(COA.TDS_RECEIVABLE, DrCr.CREDIT, tds_receivable_amount, "TDS Receivable — credit confirmed in 26AS"),
            ],
        )

