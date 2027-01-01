from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple, Set

from schema import RecognizedPattern

from ..base import Matcher
from ..utils.helper import _STOPWORDS, _INDIAN_PREFIX_RE, _amounts_equal, _to_date

from .memory_backend import InMemoryBackend, MemoryBackend
from .journal_account_memory import narration_signature


_VPA_RE = re.compile(r"@[a-z0-9.\-]+", re.I)
_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE  = re.compile(r"[^a-z0-9 ]+")
_UPI_ID_RE = re.compile(r"\b[a-z0-9._-]+@[a-z0-9.-]+\b", re.I)

_SIGNATURE_NOISE = set(_STOPWORDS) | {
    "pvt", "private", "limited", "india", "indian", "ltd", "llp",
    "pay", "paid", "payu", "paytm", "phonepe", "gpay", "bhim", "ybl", "ibl",
    "okicici", "okhdfcbank", "oksbi", "okaxis", "axl", "apl",
    "bank", "branch", "clg", "chq", "cheque", "cash",
    "by", "to", "from", "via", "for", "of", "and",
}

_MIN_TOKEN_LEN = 2
_MIN_CORE_LEN = 3


def _signature_tokens(text: Optional[str]) -> List[str]:
    if not text:
        return []
    
    t = str(text).lower()
    t = _VPA_RE.sub(" ", t)
    t = _INDIAN_PREFIX_RE.sub(" ", t)
    t = _NON_ALNUM_RE.sub(" ", t)
    t = _WHITESPACE_RE.sub(" ", t).strip()
    
    tokens: Set[str] = set()
    for tok in t.split():
        if any(ch.isdigit() for ch in tok):
            continue
        if len(tok) < _MIN_TOKEN_LEN or tok in _SIGNATURE_NOISE:
            continue
        tokens.add(tok)
    return sorted(tokens)


def _normalize_signature(text: Optional[str]) -> str:
    tokens = _signature_tokens(text)
    if not any(len(tok) >= _MIN_CORE_LEN for tok in tokens):
        return ""
    return " ".join(tokens)


def _pattern_key(ledger_sig: str, bank_sig: str) -> str:
    return f"{ledger_sig}::{bank_sig}"


def _has_core(tokens: Set[str]) -> bool:
    return any(len(t) >= _MIN_CORE_LEN for t in tokens)


class MatchMemory:
    def __init__(
        self, 
        backend: Optional[MemoryBackend] = None,
        business_names: Optional[List[str]] = None,
    ) -> None:
        self.backend = backend or InMemoryBackend()
        self.business_names = tuple(name for name in (business_names or []) if name)
        self._patterns: Dict[str, RecognizedPattern] = {}
        self._backend_keys: Dict[str, Set[str]] = {}
        self._deleted_backend_keys: Set[str] = set()
        self._by_ledger: Dict[str, List[RecognizedPattern]] = {}
        self._index_dirty = True
        
        for backend_key, d in self.backend.load().items():
            p = RecognizedPattern.from_dict(d)
            p.ledger_signature = _normalize_signature(p.ledger_signature)
            p.bank_signature = self._normalize_bank_signature(p.bank_signature)
            
            if not p.ledger_signature or not p.bank_signature:
                self._deleted_backend_keys.add(backend_key)
                continue
            key = _pattern_key(p.ledger_signature, p.bank_signature)
            self._backend_keys.setdefault(key, set()).add(backend_key)
            if backend_key != key:
                self._deleted_backend_keys.add(backend_key)
            existing = self._patterns.get(key)
            if existing:
                existing.times_seen += p.times_seen
                existing.transaction_ids = sorted(
                    set(existing.transaction_ids) | set(p.transaction_ids)
                )
            else:
                self._patterns[key] = p

    def _normalize_bank_signature(self, text: Optional[str]) -> str:
        if self.business_names:
            text = narration_signature(text or "", self.business_names)
        return _normalize_signature(text)

    @staticmethod
    def _upi_ids(text: Optional[str]) -> List[str]:
        return sorted({value.lower() for value in _UPI_ID_RE.findall(str(text or ""))})

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    @classmethod
    def is_stale(
        cls, pattern: RecognizedPattern, max_age_days: int = 365
    ) -> bool:
        if pattern.last_matched_at is None:
            return False
        seen_at = pattern.last_matched_at
        if seen_at.tzinfo is not None:
            seen_at = seen_at.astimezone(timezone.utc).replace(tzinfo=None)
        return seen_at < cls._now() - timedelta(days=max_age_days)

    def _touch_pattern(
        self,
        pattern: RecognizedPattern,
        bank_text: Optional[str],
        match_phase: str,
        adjustment_type: Optional[str],
    ) -> None:
        pattern.times_seen += 1
        if match_phase == "approved":
            pattern.confirmed_count += 1
        elif match_phase != "memory":
            pattern.match_phase = match_phase
            pattern.adjustment_type = adjustment_type
        pattern.last_matched_at = self._now()
        pattern.upi_ids = sorted(set(pattern.upi_ids) | set(self._upi_ids(bank_text)))
    
    
    def _ensure_index(self) -> None:
        if not self._index_dirty:
            return
        self._by_ledger = {}
        for p in self._patterns.values():
            self._by_ledger.setdefault(p.ledger_signature, []).append(p)
        self._index_dirty = False


    def lookup(
        self, 
        ledger_text: Optional[str],
        bank_text:   Optional[str]
    ) -> Optional[RecognizedPattern]:
        ledger_sig = _normalize_signature(ledger_text)
        bank_tokens = set(self._normalize_bank_signature(bank_text).split())
        if not ledger_sig or not bank_tokens:
            return None
        
        self._ensure_index()
        best: Optional[RecognizedPattern] = None
        for p in self._by_ledger.get(ledger_sig, []):
            pattern_tokens = set(p.bank_signature.split())
            if pattern_tokens and pattern_tokens <= bank_tokens:
                if (
                    best is None
                    or (p.rejected_count > 0 and best.rejected_count <= 0)
                    or (
                        (p.rejected_count > 0) == (best.rejected_count > 0)
                        and len(pattern_tokens) > len(best.bank_signature.split())
                    )
                ):
                    best = p
        
        return best
    
    
    def is_recognized(
        self,
        ledger_text: Optional[str],
        bank_text: Optional[str]
    ) -> bool:
        return self.lookup(
            ledger_text=ledger_text,
            bank_text=bank_text
        ) is not None


    def record_match(
        self,
        ledger_text:     Optional[str],
        bank_text:       Optional[str],
        match_phase:     str,
        adjustment_type: Optional[str] = None,
        transaction_id: Optional[str] = None,
    ) -> None:
        # An AI suggestion is not evidence until a reviewer confirms it.
        if match_phase == "ai":
            return
        ledger_sig = _normalize_signature(ledger_text)
        bank_tokens = set(self._normalize_bank_signature(bank_text).split())
        if not ledger_sig or not _has_core(bank_tokens):
            return  # nothing stable to key on

        self._ensure_index()
        ledger_patterns = self._by_ledger.get(ledger_sig, [])
        transaction_id = str(transaction_id) if transaction_id else None
        if transaction_id and any(
            transaction_id in p.transaction_ids for p in ledger_patterns
        ):
            return

        rejected_matches = []
        for p in ledger_patterns:
            if p.rejected_count <= 0:
                continue
            pattern_tokens = set(p.bank_signature.split())
            overlap = pattern_tokens & bank_tokens
            if pattern_tokens <= bank_tokens or len(overlap) >= 2:
                rejected_matches.append((p, overlap))

        if rejected_matches and match_phase != "approved":
            # A rejected pair must not gain trust again from exact, fuzzy, or
            # memory matching. Only a later human approval can unlock it.
            return
        if match_phase == "approved":
            for p, _ in rejected_matches:
                p.rejected_count = 0

        if match_phase == "memory":
            # A memory hit is evidence of recurrence, not a new source of
            # pattern metadata. Preserve what was originally learned.
            remembered = [
                p for p in ledger_patterns
                if set(p.bank_signature.split()) <= bank_tokens
            ]
            if remembered:
                p = max(remembered, key=lambda item: len(item.bank_signature.split()))
                self._touch_pattern(p, bank_text, "memory", adjustment_type)
                if transaction_id:
                    p.transaction_ids.append(transaction_id)
            return

        # Exact signatures include valid one-word names. Let those recur, but
        # do not collapse two different multiword names through one shared word.
        for p in ledger_patterns:
            if set(p.bank_signature.split()) == bank_tokens:
                self._touch_pattern(p, bank_text, match_phase, adjustment_type)
                if transaction_id:
                    p.transaction_ids.append(transaction_id)
                return

        # A signature can be narrowed only when at least two words identify the
        # overlap. With just one shared word, retain this as a separate pattern.
        overlaps = [
            (p, set(p.bank_signature.split()) & bank_tokens)
            for p in ledger_patterns
        ]
        overlaps = [(p, common) for p, common in overlaps if len(common) >= 2]
        if overlaps:
            p, common = max(overlaps, key=lambda item: len(item[1]))
            new_sig = " ".join(sorted(common))
            if new_sig != p.bank_signature:
                old_key = _pattern_key(
                    ledger_sig=ledger_sig, bank_sig=p.bank_signature
                )
                self._patterns.pop(old_key, None)
                self._deleted_backend_keys.update(
                    self._backend_keys.pop(old_key, set())
                )
                p.bank_signature = new_sig
                clash = self._patterns.get(
                    _pattern_key(ledger_sig=ledger_sig, bank_sig=new_sig)
                )
                if clash is not None and clash is not p:
                    clash.times_seen += p.times_seen
                    clash.confirmed_count += p.confirmed_count
                    clash.rejected_count += p.rejected_count
                    clash.upi_ids = sorted(set(clash.upi_ids) | set(p.upi_ids))
                    clash.transaction_ids = sorted(
                        set(clash.transaction_ids) | set(p.transaction_ids)
                    )
                    p = clash
                else:
                    new_key = _pattern_key(
                        ledger_sig=ledger_sig, bank_sig=new_sig
                    )
                    self._patterns[new_key] = p
                    self._backend_keys[new_key] = {new_key}
                self._index_dirty = True

            self._touch_pattern(p, bank_text, match_phase, adjustment_type)
            if transaction_id:
                p.transaction_ids.append(transaction_id)
            return
        
        new_p = RecognizedPattern(
            ledger_signature=ledger_sig,
            bank_signature=" ".join(sorted(bank_tokens)),
            match_phase=match_phase,
            adjustment_type=adjustment_type,
            confirmed_count=1 if match_phase == "approved" else 0,
            last_matched_at=self._now(),
            upi_ids=self._upi_ids(bank_text),
            transaction_ids=[transaction_id] if transaction_id else [],
        )
        self._patterns[_pattern_key(
            ledger_sig=new_p.ledger_signature,
            bank_sig=new_p.bank_signature
        )] = new_p
        self._index_dirty = True

    def reject_match(
        self,
        ledger_text: Optional[str],
        bank_text: Optional[str],
    ) -> bool:
        """Require renewed approval for a rejected ledger/narration pair."""
        ledger_sig = _normalize_signature(ledger_text)
        bank_tokens = set(self._normalize_bank_signature(bank_text).split())
        if not ledger_sig or not bank_tokens:
            return False

        self._ensure_index()
        candidates = []
        for pattern in self._by_ledger.get(ledger_sig, []):
            stored = set(pattern.bank_signature.split())
            if stored <= bank_tokens or len(stored & bank_tokens) >= 2:
                candidates.append((pattern, len(stored & bank_tokens)))
        if not candidates:
            return False

        pattern = max(candidates, key=lambda item: item[1])[0]
        pattern.rejected_count += 1
        if pattern.confirmed_count:
            pattern.confirmed_count -= 1
        elif pattern.times_seen:
            pattern.times_seen -= 1

        if pattern.times_seen <= 0 and pattern.confirmed_count <= 0:
            key = _pattern_key(pattern.ledger_signature, pattern.bank_signature)
            self._patterns.pop(key, None)
            self._deleted_backend_keys.update(self._backend_keys.pop(key, set()))
            self._index_dirty = True
        return True
        
        
    def record_matches_from_records(
        self,
        matches:    List[dict],
        gl_by_id:   Dict[str, str],   
        bank_by_id: Dict[str, str],   
        match_phase: str,
    ) -> None:
        for m in matches:
            lid = str(m.get("ledger_id", ""))
            bid = str(m.get("bank_id", ""))
            # Composite ids are intentionally not learned as a single-row pattern.
            # Component-aware memory would require a different pattern schema.
            if " & " in lid or " & " in bid:
                continue
            ledger_text = gl_by_id.get(lid)
            bank_text   = bank_by_id.get(bid)
            if ledger_text is None or bank_text is None:
                continue
            self.record_match(
                ledger_text, bank_text,
                match_phase=match_phase,
                adjustment_type=m.get("adjustment_type"),
                transaction_id=f"{lid}::{bid}" if lid and bid else None,
            )


    def stats(self) -> dict:
        return {
            "total_patterns": len(self._patterns),
            "recurring_patterns": sum(
                1 for p in self._patterns.values() if p.times_seen > 1
            ),
            "confirmed_patterns": sum(
                1 for p in self._patterns.values() if p.confirmed_count > 0
            ),
            "stale_patterns": sum(
                1 for p in self._patterns.values() if self.is_stale(p)
            ),
            "rejections": sum(p.rejected_count for p in self._patterns.values()),
        }


    def save(self) -> None:
        self.backend.save(
            {k: p.to_dict() for k, p in self._patterns.items()},
            delete_keys=self._deleted_backend_keys,
        )
        self._deleted_backend_keys.clear()
        self._backend_keys = {
            key: {key}
            for key in self._patterns
        }


class MemoryMatcher(Matcher):
    """Class interface for matching records against saved memory patterns."""

    def __init__(
        self,
        pending_ledger: list,
        pending_bank: list,
        memory: MatchMemory,
        same_side: bool = True,
        amount_tol: float = 2.0,
        review_queue: Optional[List[dict]] = None,
    ) -> None:
        super().__init__(
            pending_ledger=pending_ledger,
            pending_bank=pending_bank,
            same_side=same_side,
            tolerances={"DEFAULT": amount_tol},
        )
        self.memory = memory
        self.amount_tol = amount_tol
        
        self.memory_matches: List[dict] = []
        self.review_queue = review_queue if review_queue is not None else []


    @staticmethod
    def _safe_amt(rec, attr: str) -> float:
        try:
            v = getattr(rec, attr, 0.0)
            return float(v) if v not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0
    

    def _review_pair(
        self, gl, bank, reason: str, distance: Optional[int] = None
    ) -> None:
        gl_amount = self._safe_amt(gl, "debit_amount") or self._safe_amt(gl, "credit_amount")
        bank_amount = self._safe_amt(bank, "debit_amount") or self._safe_amt(bank, "credit_amount")
        gl_id = getattr(gl, "ledger_id", None)
        bank_id = getattr(bank, "row_index", None)
        self.review_queue.extend([
            {
                "side": "ledger",
                "id": gl_id,
                "amount": gl_amount,
                "narration_or_account": getattr(gl, "account_name", ""),
                "date": getattr(gl, "transaction_date", None),
                "classification": "memory_candidate_requires_review",
                "closest_candidates": [{
                    "side": "bank", 
                    "id": bank_id, 
                    "amount": bank_amount,
                    "date_gap_days": distance,
                }],
                "suggested_action": reason,
            },
            {
                "side": "bank",
                "id": bank_id,
                "amount": bank_amount,
                "narration_or_account": getattr(bank, "narration", ""),
                "date": getattr(bank, "date", None),
                "classification": "memory_candidate_requires_review",
                "closest_candidates": [{
                    "side": "ledger", 
                    "id": gl_id, 
                    "amount": gl_amount,
                    "date_gap_days": distance,
                }],
                "suggested_action": reason,
            },
        ])

        
    def memory_matcher(self) -> Tuple[List[dict], list, list]:
        residual_ledger = self.ledger_pool
        residual_bank = self.bank_pool
        
        gl_by_id = {}
        for record in residual_ledger:
            record_id = str(getattr(record, "ledger_id", ""))
            if record_id in gl_by_id:
                raise ValueError(f"Duplicate ledger ID in memory matching pool: {record_id}")
            gl_by_id[record_id] = record
            
        bank_by_id = {}
        for record in residual_bank:
            record_id = str(getattr(record, "row_index", ""))
            if record_id in bank_by_id:
                raise ValueError(f"Duplicate bank ID in memory matching pool: {record_id}")
            bank_by_id[record_id] = record
            
        used_ledger: set[str] = set()
        used_bank: set[str] = set()


        for ledger_id, gl in gl_by_id.items():
            gl_debit  = self._safe_amt(gl, "debit_amount")
            gl_credit = self._safe_amt(gl, "credit_amount")
            account_name = getattr(gl, "account_name", "")
            candidates = []
            unestablished = []
            for bank_id, bank in bank_by_id.items():
                if bank_id in used_bank:
                    continue
                narration = getattr(bank, "narration", "")
                if not self.memory.is_recognized(account_name, narration):
                    continue

                b_debit  = self._safe_amt(bank, "debit_amount")
                b_credit = self._safe_amt(bank, "credit_amount")

                if self.same_side:
                    amt_ok = (
                        (gl_debit  > 0 and _amounts_equal(gl_debit, b_debit, self.amount_tol)) or
                        (gl_credit > 0 and _amounts_equal(gl_credit, b_credit, self.amount_tol))
                    )
                else:
                    amt_ok = (
                        (gl_debit  > 0 and _amounts_equal(gl_debit, b_credit, self.amount_tol)) or
                        (gl_credit > 0 and _amounts_equal(gl_credit, b_debit, self.amount_tol))
                    )

                if not amt_ok:
                    continue

                pattern = self.memory.lookup(account_name, narration)
                if pattern is None:
                    continue
                gl_date = _to_date(getattr(gl, "transaction_date", None))
                bank_date = _to_date(getattr(bank, "date", None))
                if gl_date is None or bank_date is None:
                    unestablished.append(
                        (bank_id, bank, pattern, None, "Transaction date is missing or invalid; review this memory candidate.")
                    )
                    continue
                date_gap = abs((bank_date - gl_date).days)
                if getattr(pattern, "rejected_count", 0) > 0:
                    unestablished.append(
                        (bank_id, bank, pattern, date_gap,
                         "This pair was rejected before; reviewer approval is required again.")
                    )
                    continue
                is_stale = getattr(self.memory, "is_stale", lambda _pattern: False)
                if is_stale(pattern):
                    unestablished.append(
                        (bank_id, bank, pattern, date_gap, "Pattern was unused for over a year; review before accepting.")
                    )
                    continue
                if (
                    getattr(pattern, "times_seen", 0) < 2
                    and getattr(pattern, "confirmed_count", 0) < 1
                ):
                    unestablished.append(
                        (bank_id, bank, pattern, date_gap, "Pattern has fewer than two sightings and no human approval; review before accepting.")
                    )
                    continue
                if (
                    getattr(pattern, "match_phase", None) == "ai"
                    and getattr(pattern, "confirmed_count", 0) < 1
                ):
                    unestablished.append(
                        (bank_id, bank, pattern, date_gap, "AI pattern has not been confirmed by a reviewer; review this candidate.")
                    )
                    continue
                candidates.append((bank_id, bank, pattern, date_gap))

            if candidates or unestablished:
                if any(candidate[3] is None for candidate in unestablished):
                    # An undated recognized row could be the closest candidate, so
                    # dated rows cannot safely win by default.
                    review_candidates = [
                        (bank_id, bank, gap, "A recognized candidate has no usable date; review the possible match.")
                        for bank_id, bank, _, gap in candidates
                    ] + [
                        (bank_id, bank, gap, reason)
                        for bank_id, bank, _, gap, reason in unestablished
                    ]
                    for bank_id, bank, gap, reason in review_candidates:
                        used_ledger.add(ledger_id)
                        used_bank.add(str(bank_id))
                        self._review_pair(gl, bank, reason, gap)
                    continue

                ranked_candidates = [
                    (bank_id, bank, pattern, gap, True, None)
                    for bank_id, bank, pattern, gap in candidates
                ] + [
                    (bank_id, bank, pattern, gap, False, reason)
                    for bank_id, bank, pattern, gap, reason in unestablished
                ]
                closest_gap = min(candidate[3] for candidate in ranked_candidates)
                closest = [
                    candidate for candidate in ranked_candidates
                    if candidate[3] == closest_gap
                ]
                if len(closest) != 1:
                    for bank_id, bank, _, gap, _, _ in closest:
                        used_ledger.add(ledger_id)
                        used_bank.add(str(bank_id))
                        self._review_pair(gl, bank, "Multiple recognized rows are equally close by date; choose the correct row.", gap)
                    continue

                bank_id, found, pattern, date_gap, established, reason = closest[0]
                if not established:
                    used_ledger.add(ledger_id)
                    used_bank.add(str(bank_id))
                    self._review_pair(gl, found, reason, date_gap)
                    continue

                pattern_signature = getattr(pattern, "bank_signature", "")
                inner_label = getattr(pattern, "adjustment_type", None)
                if inner_label and inner_label.startswith("Recognized Recurring Pattern"):
                    inner_label = None
                self.memory_matches.append({
                    "ledger_id":        getattr(gl, "ledger_id", None),
                    "bank_id":          getattr(found, "row_index", None),
                    "adjustment_type":  (
                        f"Recognized Recurring Pattern"
                        + (f" ({inner_label})" if inner_label else "")
                    ),
                    "confidence_score": "High",
                    "details": (
                        f"Pattern '{pattern_signature}' matched from "
                        f"{getattr(pattern, 'times_seen', 0)} sighting(s), "
                        f"{getattr(pattern, 'confirmed_count', 0)} "
                        f"human confirmation(s), last seen "
                        f"{pattern.last_matched_at.isoformat() if getattr(pattern, 'last_matched_at', None) else 'unknown'}; "
                        f"UPI IDs: {', '.join(getattr(pattern, 'upi_ids', [])) or 'none'}; "
                        f"amount and direction confirmed, with the closest date "
                        f"({date_gap} day(s) apart)."
                    ),
                    "pattern_signature": pattern_signature,
                    "confirmed_count": getattr(pattern, "confirmed_count", 0),
                    "last_matched_at": (
                        pattern.last_matched_at.isoformat()
                        if getattr(pattern, "last_matched_at", None) else None
                    ),
                    "upi_ids": list(getattr(pattern, "upi_ids", [])),
                    "date_gap_days": date_gap,
                    "match_phase": "memory",
                })
                used_ledger.add(ledger_id)
                used_bank.add(str(getattr(found, "row_index", "")))

        return (
            self.memory_matches,
            [record for record_id, record in gl_by_id.items() if record_id not in used_ledger],
            [record for record_id, record in bank_by_id.items() if record_id not in used_bank],
        )

    def match(self, review_queue: Optional[List[dict]] = None) -> Tuple[List[dict], list, list]:
        if review_queue is not None:
            self.review_queue = review_queue
        return self.memory_matcher()


